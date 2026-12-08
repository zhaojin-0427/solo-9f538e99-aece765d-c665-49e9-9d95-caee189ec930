#!/usr/bin/env python3
"""常驻 Linux 模拟测力仪表（Unix socket 版）。

每台仪表：
  * 监听自己的 Unix domain socket（/var/run/force/<meter_id>.sock）；
  * 最多接受 2 路并发连接，第 3 路立即返回 ERR FULL 并关闭；
  * 连接建立后必须等待 READY_DELAY 秒，期间读命令返回 NOT_READY，
    客户端需重试，满 100ms 后才供数；
  * 行协议：INFO / READ FORCE / READ ZERO / STAT / HOLD <token> /
    RECLAIM <ON|OFF> / PING，每条命令以换行结束，每条响应一行；
  * 支持挂起：HOLD <token> 会把该读请求挂住，直到控制目录里出现
    release-<token> 文件（看板测试脚本放行用）；
  * 回收开关（RECLAIM ON/OFF，由看板 /api/reclaim 下发）：
      - OFF（默认，旧行为）：挂起线程每 20ms 轮询控制文件，且不看
        socket 状态——挂起期间客户端完全退出后通道位仍被占满到
        HOLD_MAX_SECONDS，这正是“两路已满、陪测程序早已退出”的泄漏；
      - ON（回收）：挂起等待改为 inotify + poll 事件驱动（空闲时几乎
        不产生自愿上下文切换），并监视连接的 POLLHUP/POLLERR：
        对端完全断开（如陪测进程退出、socket 被 close）立即回收通道；
        对端只 shutdown(SHUT_WR) 的半开等待（仍在读答复）不判死，
        放行后照常由原表答复。
  * 读数带仪表号前缀，便于看板和日志直接区分新旧机。

该模块只依赖标准库（inotify 经 libc 调用，失败自动回退定时 poll），
容器内直接用 python3 运行。
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import json
import os
import select
import signal
import socket
import threading
import time

READY_DELAY = 0.100          # 建连后 100ms 内不可读
MAX_CHANNELS = 2             # 每台仪表最多两路连接
HOLD_MAX_SECONDS = 120       # 挂起保护上限，避免死等
LEGACY_POLL_INTERVAL = 0.02  # 回收关闭时的控制文件轮询间隔（旧行为）
RECLAIM_POLL_TIMEOUT = 1.0   # 回收开启时 poll 的安全兜底超时（秒）
RECLAIM_FALLBACK_INTERVAL = 0.1  # inotify 不可用时的兜底轮询间隔
RECLAIM_ACQUIRE_WAIT = 0.15  # 回收开启时新连接等空位的最长时间（交接刚回收的通道）

# inotify 事件掩码（libc 常量，Linux 通用）
_IN_CREATE = 0x00000100
_IN_MOVED_TO = 0x00000080
_IN_CLOEXEC = 0x00080000
_IN_NONBLOCK = 0x00000800


class Meter:
    def __init__(self, meter_id: str, socket_path: str,
                 control_dir: str, base_force: float) -> None:
        self.meter_id = meter_id
        self.socket_path = socket_path
        self.control_dir = control_dir
        self.base_force = base_force
        self._slots = threading.Semaphore(MAX_CHANNELS)
        self._lock = threading.Lock()
        self.connections_total = 0     # 累计建连数
        self.connections_active = 0    # 当前连接数
        self.connections_rejected = 0  # 因满两路被拒
        self.reads_total = 0           # 成功读数次数
        self.held_total = 0            # 累计挂起次数
        self.reclaimed_total = 0       # 回收开关开启后判死并回收的挂起通道数
        self._stop = threading.Event()
        self._read_counter = 0
        # 回收开关：默认关闭，保持旧的 20ms 轮询行为；由看板 RECLAIM 命令切换
        self._reclaim_on = threading.Event()
        self._libc = self._load_libc()

    @staticmethod
    def _load_libc():
        try:
            return ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        except (OSError, AttributeError):
            return None

    def set_reclaim(self, enabled: bool) -> None:
        if enabled:
            self._reclaim_on.set()
        else:
            self._reclaim_on.clear()
        print(f"[{self.meter_id}] reclaim switch -> "
              f"{'ON（事件驱动等待 + 死路回收）' if enabled else 'OFF（旧 20ms 轮询）'}",
              flush=True)

    def reclaim_enabled(self) -> bool:
        return self._reclaim_on.is_set()

    # ------------------------------------------------------------------ #
    def _force_value(self) -> float:
        """确定性 + 轻微漂移的力值，两台仪表基线不同，一眼可辨。"""
        with self._lock:
            self._read_counter += 1
            n = self._read_counter
        drift = 0.01 * (n % 7) + 0.005 * (time.time() % 1.0)
        return round(self.base_force + drift, 3)

    def _zero_value(self) -> float:
        # 零点漂移极小
        return round(0.001 * (self._read_counter % 3), 4)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "meter_id": self.meter_id,
                "pid": os.getpid(),
                "socket": self.socket_path,
                "connections_total": self.connections_total,
                "connections_active": self.connections_active,
                "connections_rejected": self.connections_rejected,
                "reads_total": self.reads_total,
                "held_total": self.held_total,
                "reclaimed_total": self.reclaimed_total,
                "reclaim_enabled": self._reclaim_on.is_set(),
                "max_channels": MAX_CHANNELS,
                "ready_delay_ms": int(READY_DELAY * 1000),
            }

    # ------------------------------------------------------------------ #
    def _handle(self, conn: socket.socket) -> None:
        connected_at = time.monotonic()
        f = conn.makefile("rwb", buffering=0)
        try:
            while not self._stop.is_set():
                line = f.readline()
                if not line:  # 对端关闭
                    return
                cmd = line.decode("ascii", "replace").strip()
                if not cmd:
                    continue
                upper = cmd.upper()
                if upper == "INFO":
                    self._send(f, f"OK ID={self.meter_id} "
                                  f"PID={os.getpid()} "
                                  f"RECLAIM={'1' if self._reclaim_on.is_set() else '0'} "
                                  f"READY_DELAY_MS={int(READY_DELAY*1000)} "
                                  f"MAX_CHANNELS={MAX_CHANNELS}")
                elif upper.startswith("READ"):
                    self._handle_read(f, upper, connected_at)
                elif upper == "STAT":
                    self._send(f, "OK STAT " + json.dumps(
                        self.snapshot(), separators=(",", ":")))
                elif upper.startswith("HOLD"):
                    token = cmd[4:].strip() or "default"
                    self._handle_hold(f, conn, token)
                elif upper.startswith("RECLAIM"):
                    arg = upper[len("RECLAIM"):].strip()
                    if arg in ("ON", "1", "TRUE", "ENABLED"):
                        self.set_reclaim(True)
                    elif arg in ("OFF", "0", "FALSE", "DISABLED", ""):
                        self.set_reclaim(False)
                    else:
                        self._send(f, f"ERR BAD_RECLAIM arg={arg}")
                        continue
                    self._send(f, f"OK RECLAIM ENABLED="
                                  f"{1 if self._reclaim_on.is_set() else 0} "
                                  f"PID={os.getpid()}")
                elif upper == "PING":
                    self._send(f, "OK PONG")
                else:
                    self._send(f, "ERR UNKNOWN_CMD")
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            f.close()

    def _handle_read(self, f, upper: str, connected_at: float) -> None:
        waited = time.monotonic() - connected_at
        if waited < READY_DELAY:
            self._send(f, f"NOT_READY WAIT_MS={int((READY_DELAY-waited)*1000)}")
            return
        with self._lock:
            self.reads_total += 1
        if upper in ("READ FORCE", "READ"):
            self._send(f, f"OK METER={self.meter_id} KIND=FORCE "
                          f"VALUE={self._force_value():.3f}")
        elif upper == "READ ZERO":
            self._send(f, f"OK METER={self.meter_id} KIND=ZERO "
                          f"VALUE={self._zero_value():.4f}")
        else:
            self._send(f, "ERR BAD_READ")

    def _handle_hold(self, f, conn: socket.socket, token: str) -> None:
        with self._lock:
            self.held_total += 1
        release_file = os.path.join(self.control_dir, f"release-{token}")
        deadline = time.monotonic() + HOLD_MAX_SECONDS
        # 回收开关决定等待策略：OFF=旧的 20ms 文件轮询（不看 socket）；
        # ON=inotify/poll 事件驱动 + POLLHUP 死路回收。
        if self._reclaim_on.is_set():
            self._handle_hold_reclaim(f, conn, token, release_file, deadline)
        else:
            self._handle_hold_legacy(f, token, release_file, deadline)

    def _reply_release(self, f) -> None:
        self._send(f, f"OK METER={self.meter_id} KIND=FORCE "
                      f"VALUE={self._force_value():.3f} HELD_RELEASED=1")

    def _handle_hold_legacy(self, f, token: str, release_file: str,
                            deadline: float) -> None:
        """旧行为：每 20ms 轮询控制文件。

        注意：该循环完全不读/不看 socket，挂起期间客户端若彻底退出，
        通道位要等到 HOLD_MAX_SECONDS 超时才释放——即“两路已满、陪测
        程序早已退出”的泄漏根源。回收关闭时保留该行为作为对照基线。
        """
        while time.monotonic() < deadline and not self._stop.is_set():
            if os.path.exists(release_file):
                self._reply_release(f)
                return
            time.sleep(LEGACY_POLL_INTERVAL)
        try:
            self._send(f, "ERR HOLD_TIMEOUT")
        except OSError:
            pass

    # ------------------------------------------------------------------ #
    # 回收开启：事件驱动等待 + 死连接回收
    # ------------------------------------------------------------------ #
    def _inotify_open(self):
        """在控制目录上建一个 inotify 监视；失败返回 None（走兜底轮询）。"""
        libc = self._libc
        if libc is None:
            return None
        try:
            # 非阻塞：排空事件后再次 read 会立即 EAGAIN，
            # 绝不能在 drain 循环里阻塞在 inotify fd 上。
            fd = libc.inotify_init1(_IN_CLOEXEC | _IN_NONBLOCK)
            if fd < 0:
                return None
            wd = libc.inotify_add_watch(
                fd, self.control_dir.encode("utf-8"),
                _IN_CREATE | _IN_MOVED_TO)
            if wd < 0:
                os.close(fd)
                return None
            return fd
        except OSError:
            return None

    @staticmethod
    def _drain_inotify(ifd: int) -> None:
        try:
            while True:
                try:
                    chunk = os.read(ifd, 4096)
                except BlockingIOError:
                    break  # 事件已排空（非阻塞 fd 的 EAGAIN）
                if not chunk:
                    break
        except OSError:
            pass

    def _handle_hold_reclaim(self, f, conn: socket.socket, token: str,
                             release_file: str, deadline: float) -> None:
        """等待放行，同时回收彻底断开的挂起通道。

        关键判别（已在本机用 AF_UNIX 实测）：
          * 对端 close()/进程退出（第一笔完全断开）：本端 poll 收到
            POLLHUP|POLLIN|POLLOUT(0x15)，写方向 EPIPE —— 判死并回收；
          * 对端 shutdown(SHUT_WR)（第二笔只关写端、仍读答复）：本端
            poll 只有 POLLIN|POLLOUT(0x5)，无 POLLHUP，写仍成功 ——
            视为半开的正常等待，保留通道，放行后照常答复。
        inotify 让“放行文件出现”立即唤醒，空闲时线程阻塞在 poll 上，
        不再每 20ms 醒一次，大幅降低仪表进程的自愿上下文切换。
        """
        ifd = self._inotify_open()
        poller = select.poll()
        poller.register(conn.fileno(),
                        select.POLLIN | select.POLLHUP | select.POLLERR)
        if ifd is not None:
            poller.register(ifd, select.POLLIN)
        poll_timeout_ms = (int(RECLAIM_POLL_TIMEOUT * 1000) if ifd is not None
                           else int(RECLAIM_FALLBACK_INTERVAL * 1000))
        try:
            while time.monotonic() < deadline and not self._stop.is_set():
                events = poller.poll(poll_timeout_ms)
                rev_map = {fd: rev for fd, rev in events}

                conn_rev = rev_map.get(conn.fileno(), 0)
                if conn_rev & (select.POLLHUP | select.POLLERR):
                    with self._lock:
                        self.reclaimed_total += 1
                    print(f"[{self.meter_id}] HOLD token={token} 对端完全断开"
                          f"（poll revents={conn_rev:#x}），立即回收一路通道",
                          flush=True)
                    return  # _channel 的 finally 会关 conn 并释放信号量

                if ifd is not None and ifd in rev_map:
                    self._drain_inotify(ifd)

                # 放行文件（inotify 事件或超时兜底都会走到这里）
                if os.path.exists(release_file):
                    try:
                        self._reply_release(f)
                    except OSError:
                        # 放行写答复时发现对端已不在：同样计入回收
                        with self._lock:
                            self.reclaimed_total += 1
                        print(f"[{self.meter_id}] HOLD token={token} 放行时"
                              f"对端已消失，回收通道", flush=True)
                    return
        finally:
            if ifd is not None:
                try:
                    os.close(ifd)
                except OSError:
                    pass
        try:
            self._send(f, "ERR HOLD_TIMEOUT")
        except OSError:
            pass

    @staticmethod
    def _send(f, text: str) -> None:
        f.write((text + "\n").encode("ascii"))

    # ------------------------------------------------------------------ #
    def serve(self) -> None:
        os.makedirs(os.path.dirname(self.socket_path), exist_ok=True)
        os.makedirs(self.control_dir, exist_ok=True)
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.socket_path)
        os.chmod(self.socket_path, 0o666)
        srv.listen(MAX_CHANNELS + 4)
        srv.settimeout(0.5)
        print(f"[{self.meter_id}] listening on {self.socket_path}", flush=True)

        def _shutdown(*_):
            self._stop.set()

        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)

        while not self._stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if self._reclaim_on.is_set():
                # 回收开启：若恰好有一路正在被回收（死连接 HUP 处理中），
                # 短暂等空位交接，避免新点读在回收完成前的几毫秒内吃到 ERR FULL。
                got_slot = self._slots.acquire(timeout=RECLAIM_ACQUIRE_WAIT)
            else:
                got_slot = self._slots.acquire(blocking=False)
            if got_slot:
                with self._lock:
                    self.connections_total += 1
                    self.connections_active += 1
                t = threading.Thread(target=self._channel,
                                     args=(conn,), daemon=True)
                t.start()
            else:
                with self._lock:
                    self.connections_rejected += 1
                try:
                    conn.sendall(b"ERR FULL CHANNELS=2\n")
                finally:
                    conn.close()
        srv.close()
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        print(f"[{self.meter_id}] stopped", flush=True)

    def _channel(self, conn: socket.socket) -> None:
        try:
            self._handle(conn)
        finally:
            conn.close()
            with self._lock:
                self.connections_active -= 1
            self._slots.release()


def main() -> None:
    p = argparse.ArgumentParser(description="模拟测力仪表")
    p.add_argument("--id", dest="meter_id", required=True,
                   help="仪表号，例如 M-OLD / M-NEW")
    p.add_argument("--socket", dest="socket_path", required=True)
    p.add_argument("--control-dir", dest="control_dir", required=True)
    p.add_argument("--base-force", type=float, required=True,
                   help="力值基线 N，新旧机设不同值便于辨认")
    args = p.parse_args()
    Meter(args.meter_id, args.socket_path,
          args.control_dir, args.base_force).serve()


if __name__ == "__main__":
    main()
