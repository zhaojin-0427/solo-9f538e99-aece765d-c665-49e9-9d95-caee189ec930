"""仪表 Unix socket 行协议客户端（仅标准库）。

关键规则：
  * 建连后仪表端有 100ms 就绪窗口，窗口内 READ 返回 NOT_READY，
    客户端按提示重试，直到拿到读数；
  * 每次 read_force / read_zero 都新建一条连接，用完即关，
    因此“指向哪个 socket”在连接建立的一刻被固定下来——
    这正是换表后仍读旧机故障的根因所在；
  * 仪表满两路时返回 ERR FULL，客户端抛 MeterFull。
"""
from __future__ import annotations

import socket
import time
from dataclasses import dataclass

READY_DELAY = 0.100


def _parse_kv(resp: str) -> dict:
    """只解析顶层 KEY=VALUE 标记，跳过 STAT 后的 JSON 负载。"""
    out = {}
    for part in resp.split():
        if "=" in part and not part.startswith("{"):
            k, v = part.split("=", 1)
            if k.isupper():
                out[k] = v
    return out


class MeterError(RuntimeError):
    pass


class MeterFull(MeterError):
    pass


@dataclass
class Reading:
    meter_id: str
    kind: str
    value: float
    raw: str
    socket_path: str
    wait_seconds: float      # 为满足 100ms 就绪窗口实际等待的时间
    elapsed_seconds: float   # 本次读请求总耗时（含建连）


@dataclass
class HeldRead:
    """挂起的读数：连接保持打开并占用仪表一路通道，直到放行或关闭。"""
    token: str
    socket_path: str
    conn: socket.socket
    started_at: float

    def wait(self, timeout: float | None = None) -> Reading:
        """阻塞等待仪表放行后的应答行。"""
        if timeout is not None:
            self.conn.settimeout(timeout)
        data = b""
        while not data.endswith(b"\n"):
            chunk = self.conn.recv(256)
            if not chunk:
                raise MeterError("挂起连接被仪表关闭")
            data += chunk
        resp = data.decode("ascii").strip()
        if not resp.startswith("OK"):
            raise MeterError(resp)
        fields = _parse_kv(resp)
        return Reading(
            meter_id=fields.get("METER", "?"),
            kind="FORCE",
            value=float(fields["VALUE"]),
            raw=resp,
            socket_path=self.socket_path,
            wait_seconds=0.0,
            elapsed_seconds=time.monotonic() - self.started_at,
        )

    def close(self) -> None:
        try:
            self.conn.close()
        except OSError:
            pass


class MeterClient:
    def __init__(self, socket_path: str, timeout: float = 5.0) -> None:
        self.socket_path = socket_path
        self.timeout = timeout

    def _connect(self) -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self.socket_path)
        return s

    def _roundtrip(self, conn: socket.socket, cmd: str) -> str:
        conn.sendall((cmd + "\n").encode("ascii"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = conn.recv(256)
            if not chunk:
                raise MeterError("仪表提前关闭连接")
            data += chunk
        return data.decode("ascii").strip()

    def _read_until_ready(self, conn: socket.socket, cmd: str,
                          deadline: float) -> Reading:
        waited_total = 0.0
        while True:
            resp = self._roundtrip(conn, cmd)
            if resp.startswith("NOT_READY"):
                if time.monotonic() >= deadline:
                    raise MeterError(f"仪表始终未就绪: {resp}")
                # 解析 WAIT_MS 退避；没给就退 20ms
                backoff = 0.02
                for part in resp.split():
                    if part.startswith("WAIT_MS="):
                        try:
                            backoff = max(0.005,
                                          int(part.split("=", 1)[1]) / 1000.0)
                        except ValueError:
                            pass
                time.sleep(min(backoff, deadline - time.monotonic()))
                waited_total += backoff
                continue
            if resp.startswith("ERR FULL"):
                raise MeterFull(resp)
            if not resp.startswith("OK"):
                raise MeterError(resp)
            fields = _parse_kv(resp)
            return Reading(
                meter_id=fields.get("METER", "?"),
                kind=fields.get("KIND", "?"),
                value=float(fields["VALUE"]),
                raw=resp,
                socket_path=self.socket_path,
                wait_seconds=waited_total,
                elapsed_seconds=0.0,
            )

    def read(self, kind: str = "FORCE") -> Reading:
        """新建连接、等满 100ms 就绪窗口、读一次、关闭连接。"""
        start = time.monotonic()
        conn = self._connect()
        try:
            # 就绪窗口从建连时刻起算；先睡到窗口边界，再发读命令重试。
            deadline = start + READY_DELAY + self.timeout
            reading = self._read_until_ready(conn, f"READ {kind}", deadline)
            reading.elapsed_seconds = time.monotonic() - start
            return reading
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def info(self) -> str:
        conn = self._connect()
        try:
            return self._roundtrip(conn, "INFO")
        finally:
            conn.close()

    def set_reclaim(self, enabled: bool) -> dict:
        """下发回收开关到仪表（RECLAIM ON/OFF），返回解析后的应答字段。

        开关只改仪表进程内的内存标志，不重启仪表、不换 PID；
        仪表据此切换挂起等待策略（旧轮询 ↔ 事件驱动+死路回收）。
        """
        conn = self._connect()
        try:
            resp = self._roundtrip(conn, f"RECLAIM {'ON' if enabled else 'OFF'}")
        finally:
            conn.close()
        if not resp.startswith("OK RECLAIM"):
            raise MeterError(f"RECLAIM 失败: {resp}")
        return _parse_kv(resp)

    def stat(self) -> dict:
        import json
        conn = self._connect()
        try:
            resp = self._roundtrip(conn, "STAT")
        finally:
            conn.close()
        if resp.startswith("ERR FULL"):
            raise MeterFull(resp)
        if not resp.startswith("OK STAT "):
            raise MeterError(f"STAT 失败: {resp}")
        payload = resp.split("STAT ", 1)[1]
        return json.loads(payload)

    def hold(self, token: str) -> HeldRead:
        """发起挂起读数：建连、发 HOLD、保持连接等放行（占用一路通道）。"""
        conn = self._connect()
        try:
            conn.sendall(f"HOLD {token}\n".encode("ascii"))
        except OSError:
            conn.close()
            raise
        return HeldRead(token=token, socket_path=self.socket_path,
                        conn=conn, started_at=time.monotonic())
