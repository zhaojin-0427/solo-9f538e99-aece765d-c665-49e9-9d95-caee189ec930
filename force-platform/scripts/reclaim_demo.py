#!/usr/bin/env python3
"""断连回收演示 + 仪表线程自愿上下文切换对照（仅标准库）。

沿用项目的 Unix socket 换行行协议，在**同一台仪表**上挂两笔 HOLD：

  * 第一笔 A：发完 HOLD 后**完全断开**（close socket，模拟陪测程序退出）；
  * 第二笔 B：发完 HOLD 后只 ``shutdown(SHUT_WR)`` 关闭写端，
    保留读端继续等放行答复（半开等待，是“仍要收原表力值”的正确姿势）。

脚本通过看板的同一套 HTTP API 完成操作（与网页按钮等价）：
  POST /api/reclaim          切换回收开关（运行期，PID 不变）
  POST /api/point            把共享入口指到被测仪表
  GET  /api/read?kind=FORCE  点读（A 断开后 500ms 内必须取到本台读数）
  POST /api/hold/release     放行 B（标志文件由看板写入共享控制目录）

另外做两轮 5 秒对照：回收 OFF / ON 时两笔都挂着等待，读取
``/proc/<仪表PID>/task/<tid>/status`` 中每个线程的
``voluntary_ctxt_switches``，求增量之和；要求 ON 增量 ≤ OFF 的一半。

用法：
  python3 scripts/reclaim_demo.py --meter M-OLD                # 完整流程
  python3 scripts/reclaim_demo.py --mode bench                  # 只做 5s 对照
  python3 scripts/reclaim_demo.py --mode demo                  # 只做断连演示
  BASE_URL=http://web:8080 SOCKET_DIR=/var/run/force \\
      python3 scripts/reclaim_demo.py --meter M-OLD --proc-root /proc

退出码：全部断言通过为 0，否则为 1。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

DEFAULT_BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8080")
DEFAULT_SOCKET_DIR = os.environ.get("SOCKET_DIR", "/var/run/force")
DEFAULT_PROC_ROOT = os.environ.get("PROC_ROOT", "/proc")

METER_FILES = {"M-OLD": "meter-old.sock", "M-NEW": "meter-new.sock"}
# 两台模拟仪表的基线力值，用于核对“放行后仍是原表力值”
METER_BASE_FORCE = {"M-OLD": 120.0, "M-NEW": 240.0}
FORCE_TOLERANCE = 15.0          # 漂移很小，给 ±15N 容差
READ_DEADLINE_S = 0.500         # 第一笔断开后新点读的硬时限
CTX_WINDOW_S = 5.0               # 上下文切换对照窗口
CTX_RATIO_LIMIT = 0.5            # 开启后增量至多为关闭时的一半


# ---------------------------------------------------------------------- #
# 看板 HTTP API（与 index.html 按钮走同一组端点）
# ---------------------------------------------------------------------- #
def call_api(base: str, method: str, path: str, body: dict | None = None,
             timeout: float = 15.0):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        base.rstrip("/") + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code} {payload[:200]}") from None


def wait_dashboard(base: str, deadline_s: float = 60.0) -> None:
    end = time.monotonic() + deadline_s
    last = None
    while time.monotonic() < end:
        try:
            call_api(base, "GET", "/healthz", timeout=2)
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.5)
    raise RuntimeError(f"看板 {base} 未就绪: {last!r}")


# ---------------------------------------------------------------------- #
# /proc 线程自愿上下文切换计数
# ---------------------------------------------------------------------- #
def thread_voluntary_sum(pid: int, proc_root: str = "/proc"):
    """返回 (所有线程 voluntary_ctxt_switches 之和, {tid: 值})。"""
    total = 0
    per_thread: dict[str, int] = {}
    task_dir = os.path.join(proc_root, str(pid), "task")
    try:
        tids = os.listdir(task_dir)
    except OSError:
        return total, per_thread
    for tid in tids:
        status_path = os.path.join(task_dir, tid, "status")
        try:
            with open(status_path, "r", encoding="ascii") as fh:
                for line in fh:
                    if line.startswith("voluntary_ctxt_switches:"):
                        value = int(line.split(":", 1)[1].strip())
                        per_thread[tid] = value
                        total += value
                        break
        except (OSError, ValueError):
            continue
    return total, per_thread


def find_meter_pid(meter_id: str, proc_root: str, http_pid: int | None,
                   socket_dir: str, explicit: int | None) -> tuple[int | None, str]:
    """按 --meter-pid > /proc cmdline 扫描 > 看板 STAT 上报 > pidfile 顺序找 PID。"""
    if explicit:
        return explicit, "cli"
    # 1) 扫描 /proc/*/cmdline：同时适用于本机同 PID 命名空间与
    #    Compose 中 reclaim-demo 以 pid: service:meter-* 共享仪表命名空间。
    if os.path.isdir(proc_root):
        try:
            pids = [p for p in os.listdir(proc_root) if p.isdigit()]
        except OSError:
            pids = []
        for pid_s in pids:
            try:
                with open(os.path.join(proc_root, pid_s, "cmdline"), "rb") as fh:
                    cmd = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            argv = cmd.split("\x00")
            if any("meter_sim.py" in a for a in argv) and meter_id in argv:
                return int(pid_s), "proc-cmdline"
    # 2) 看板 /api/meters 里仪表 STAT 自报的 PID
    if http_pid:
        return http_pid, "dashboard-stat"
    # 3) local-run.sh 写下的 pidfile：<socket_dir>/../meter-old.pid
    short = meter_id.split("-", 1)[1].lower()
    candidates = [
        os.environ.get("METER_PIDFILE", ""),
        os.path.join(socket_dir, os.pardir, f"meter-{short}.pid"),
        f"/tmp/force-rt/meter-{short}.pid",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            try:
                return int(open(path, encoding="ascii").read().strip()), "pidfile"
            except (OSError, ValueError):
                continue
    return None, "not-found"


# ---------------------------------------------------------------------- #
# 两笔挂起会话（直接走 Unix socket 行协议）
# ---------------------------------------------------------------------- #
class HoldSession:
    def __init__(self, sock_path: str, token: str):
        self.sock_path = sock_path
        self.token = token
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5.0)
        self.sock.connect(sock_path)
        self.sock.sendall(f"HOLD {token}\n".encode("ascii"))
        self.reply: str | None = None
        self.read_error: str | None = None
        self._reader: threading.Thread | None = None  # noqa: F821

    def start_reader(self) -> None:
        """后台读一行放行应答（B 笔在放行前必须挂着读）。"""

        def _read() -> None:
            try:
                self.sock.settimeout(20.0)
                with self.sock.makefile("rb") as fh:
                    line = fh.readline()
                self.reply = line.decode("ascii", "replace").strip() if line else ""
            except Exception as exc:  # noqa: BLE001
                self.read_error = repr(exc)

        self._reader = threading.Thread(target=_read, daemon=True)
        self._reader.start()

    def half_close_write(self) -> None:
        """第二笔：只关写端（发 FIN），读端保留继续等答复。"""
        self.sock.shutdown(socket.SHUT_WR)

    def full_disconnect(self) -> None:
        """第一笔：彻底断开（模拟陪测程序退出、fd 全部关闭）。"""
        try:
            self.sock.close()
        except OSError:
            pass

    def wait_reply(self, timeout: float = 20.0) -> tuple[str | None, str | None]:
        if self._reader is not None:
            self._reader.join(timeout)
        return self.reply, self.read_error

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def parse_kv(resp: str) -> dict:
    out = {}
    for part in resp.split():
        if "=" in part and not part.startswith("{"):
            k, v = part.split("=", 1)
            if k.isupper():
                out[k] = v
    return out


def force_in_range(meter_id: str, value: float) -> bool:
    base = METER_BASE_FORCE[meter_id]
    return abs(value - base) <= FORCE_TOLERANCE


# ---------------------------------------------------------------------- #
# 5 秒上下文切换对照
# ---------------------------------------------------------------------- #
def run_context_bench(base: str, sock_path: str, meter_id: str,
                      meter_pid: int, enabled: bool, window: float,
                      report: dict, proc_root: str = DEFAULT_PROC_ROOT) -> dict:
    label = "on" if enabled else "off"
    print(f"\n--- 5s 上下文切换对照：回收{('开启' if enabled else '关闭')} ---")
    # 切换开关（与网页开关同一端点），并确认仪表侧标志已生效
    st = call_api(base, "POST", "/api/reclaim", {"enabled": enabled}, timeout=10)
    print(f"  /api/reclaim enabled={st['enabled']} 仪表下发="
          f"{ {m: ('OK' if v.get('ok') else v.get('error')) for m, v in st['meters'].items()} }")
    time.sleep(0.4)  # 等下发命令与仪表标志切换完成

    ts = int(time.time() * 1000)
    tokens = [f"bench-{label}-{ts}-{i}" for i in (1, 2)]
    sessions = [HoldSession(sock_path, t) for t in tokens]
    for s in sessions:
        s.start_reader()
    time.sleep(0.3)  # 让两个仪表通道线程进入各自的等待循环

    c0_sum, c0_per = thread_voluntary_sum(meter_pid, proc_root)
    time.sleep(window)
    c1_sum, c1_per = thread_voluntary_sum(meter_pid, proc_root)
    delta_sum = c1_sum - c0_sum
    per_thread = {tid: c1_per.get(tid, 0) - c0_per.get(tid, 0)
                  for tid in sorted(set(c0_per) | set(c1_per))}
    print(f"  仪表 PID={meter_pid} 线程数={len(per_thread)} "
          f"voluntary_ctxt_switches 增量之和={delta_sum}")
    for tid, d in sorted(per_thread.items(), key=lambda kv: -kv[1]):
        print(f"    tid={tid}: +{d}")

    # 经看板放行两笔（写 release 标志），读取各自应答后关闭，释放通道
    for token in tokens:
        call_api(base, "POST", "/api/hold/release", {"token": token}, timeout=15)
    for s in sessions:
        reply, err = s.wait_reply(timeout=10)
        if err or not (reply or "").startswith("OK"):
            print(f"  [warn] bench 会话 {s.token} 放行应答异常: "
                  f"reply={reply!r} err={err!r}")
        s.close()
    time.sleep(0.4)  # 等仪表线程退出、信号量释放

    result = {"mode": label, "enabled": enabled, "window_seconds": window,
              "meter_pid": meter_pid, "thread_count": len(per_thread),
              "ctxt_delta_sum": delta_sum, "per_thread_delta": per_thread}
    report[f"bench_{label}"] = result
    return result


# ---------------------------------------------------------------------- #
# 断连功能演示：A 全断 → 500ms 内新点读成功；B 半开 → 放行收原表力值
# ---------------------------------------------------------------------- #
def run_functional_demo(base: str, sock_path: str, meter_id: str,
                        report: dict) -> dict:
    print("\n--- 断连回收功能演示（回收保持开启） ---")
    # 切 per-request 修复模式并丢弃看板缓存的 legacy 长连接：
    # 否则看板可能在被测仪表上占着一路缓存连接，干扰“两笔占满两路”的通道账。
    call_api(base, "POST", "/api/fix", timeout=10)
    # 确保回收开启、入口指到被测仪表（看板点读将经 entry.sock 落到这台表）
    st = call_api(base, "POST", "/api/reclaim", {"enabled": True}, timeout=10)
    call_api(base, "POST", "/api/point", {"target": meter_id}, timeout=10)
    time.sleep(0.3)
    if not st["enabled"] or not all(v.get("ok") for v in st["meters"].values()):
        raise RuntimeError(f"回收开关未能在两台仪表生效: {st}")

    ts = int(time.time() * 1000)
    token_a = f"demo-{ts}-A"   # 第一笔：完全断开
    token_b = f"demo-{ts}-B"   # 第二笔：只关写端，继续等答复

    session_a = HoldSession(sock_path, token_a)
    session_b = HoldSession(sock_path, token_b)
    session_b.start_reader()
    session_b.half_close_write()
    print(f"  两笔已挂到 {meter_id}（{sock_path}）：")
    print(f"    A token={token_a}：即将完全断开")
    print(f"    B token={token_b}：已 shutdown(SHUT_WR)，继续等答复")
    time.sleep(0.2)  # 确保仪表已处理两条 HOLD 并进入等待

    # 第一笔完全断开，并从此刻起计时，要求 500ms 内有一笔新点读取到本台读数
    t_disc = time.monotonic()
    session_a.full_disconnect()

    attempts = []
    reading = None
    deadline = t_disc + READ_DEADLINE_S
    while time.monotonic() < deadline:
        elapsed_ms = (time.monotonic() - t_disc) * 1000.0
        try:
            r = call_api(base, "GET", "/api/read?kind=FORCE", timeout=3)
            attempts.append({"at_ms": round(elapsed_ms, 1), "ok": True,
                             "meter": r.get("meter_id"),
                             "value": r.get("value"),
                             "connection": r.get("connection")})
            if r.get("meter_id") == meter_id:
                reading = r
                break
            # 读到了但不是本台（入口/串台），继续在时限内重试
        except Exception as exc:  # noqa: BLE001
            attempts.append({"at_ms": round(elapsed_ms, 1), "ok": False,
                             "error": str(exc)[:160]})
            time.sleep(0.02)

    first_success_ms = next((a["at_ms"] for a in attempts if a.get("ok")), None)
    success_ms = round((time.monotonic() - t_disc) * 1000.0, 1) if reading else None
    print(f"  A 断开后点读尝试 {len(attempts)} 次：")
    for a in attempts:
        if a["ok"]:
            line = (f"    t={a['at_ms']:>7}ms OK meter={a.get('meter')} "
                    f"value={a.get('value')} conn={a.get('connection')}")
        else:
            line = f"    t={a['at_ms']:>7}ms ERR {a.get('error', '')}"
        print(line)
    if reading:
        print(f"  ✓ 新点读在 {success_ms}ms 取到 {reading['meter_id']} "
              f"力值 {reading['value']} N（时限 {int(READ_DEADLINE_S*1000)}ms）")
    else:
        print("  ✗ 500ms 内未能从本台表取到读数")

    # 经看板「放行」接口放行第二笔（网页放行按钮调用的同一端点）
    print(f"  经看板 POST /api/hold/release 放行 B token={token_b} …")
    rel = call_api(base, "POST", "/api/hold/release",
                  {"token": token_b}, timeout=15)
    reply_b, err_b = session_b.wait_reply(timeout=20)
    print(f"  看板放行响应 external={rel.get('external')}；"
          f"B 收到应答: {reply_b!r} error={err_b!r}")

    b_fields = parse_kv(reply_b or "")
    b_meter = b_fields.get("METER")
    try:
        b_value = float(b_fields.get("VALUE", "nan"))
    except ValueError:
        b_value = float("nan")
    b_released = "HELD_RELEASED=1" in (reply_b or "")
    session_b.close()

    print(f"  B 答复仪表={b_meter} 力值={b_value} HELD_RELEASED={b_released}")
    ok_read = reading is not None and success_ms is not None and success_ms <= \
        READ_DEADLINE_S * 1000 and reading.get("meter_id") == meter_id
    ok_b = (bool(reply_b) and reply_b.startswith("OK") and b_meter == meter_id
            and force_in_range(meter_id, b_value) and b_released
            and err_b is None)
    print(f"  判定：500ms 点读={'PASS' if ok_read else 'FAIL'}；"
          f"半开 B 放行后仍收原表力值={'PASS' if ok_b else 'FAIL'}")

    result = {
        "reclaim_enabled_at_demo": True,
        "token_a_full_disconnect": token_a,
        "token_b_half_closed": token_b,
        "read_attempts": attempts,
        "read_success_elapsed_ms": success_ms,
        "read_first_attempt_success_ms": first_success_ms,
        "read_deadline_ms": int(READ_DEADLINE_S * 1000),
        "read_ok": ok_read,
        "read_meter": reading.get("meter_id") if reading else None,
        "read_value": reading.get("value") if reading else None,
        "dashboard_release_external": rel.get("external"),
        "b_reply": reply_b,
        "b_read_error": err_b,
        "b_meter": b_meter,
        "b_value": b_value if b_value == b_value else None,
        "b_held_released_flag": b_released,
        "b_ok": ok_b,
    }
    report["functional"] = result
    return result


# ---------------------------------------------------------------------- #
# 主流程
# ---------------------------------------------------------------------- #
def main() -> int:
    p = argparse.ArgumentParser(description="断连回收演示 + 上下文切换对照")
    p.add_argument("--base-url", default=DEFAULT_BASE,
                   help=f"看板地址（默认 {DEFAULT_BASE}）")
    p.add_argument("--socket-dir", default=None,
                   help="仪表 socket 目录（默认取 $SOCKET_DIR，再自动探测 "
                        "/var/run/force 与 /tmp/force-rt/sockets）")
    p.add_argument("--proc-root", default=DEFAULT_PROC_ROOT,
                   help="proc 根（容器共享 PID 命名空间时仍为 /proc）")
    p.add_argument("--meter", choices=sorted(METER_FILES), default="M-OLD",
                   help="挂两笔的目标仪表（默认 M-OLD，基线 120N）")
    p.add_argument("--meter-pid", type=int, default=None,
                   help="仪表进程 PID（默认自动发现）")
    p.add_argument("--window", type=float, default=CTX_WINDOW_S,
                   help=f"每轮上下文切换测量窗口秒数（默认 {CTX_WINDOW_S}）")
    p.add_argument("--mode", choices=["all", "bench", "demo", "bench-one"],
                   default="all", help="all=对照+功能演示；bench=两轮对照；"
                                       "demo=仅断连演示；bench-one=单轮(配合--enabled)")
    p.add_argument("--enabled", action="store_true",
                   help="bench-one 模式下设置回收开启")
    p.add_argument("--report", default=None, help="JSON 报告输出路径")
    args = p.parse_args()

    # socket 目录解析：显式参数 > $SOCKET_DIR > 常见本机/Compose 路径自动探测
    meter_sock_name = METER_FILES[args.meter]
    candidates = [args.socket_dir, os.environ.get("SOCKET_DIR"),
                  DEFAULT_SOCKET_DIR, "/tmp/force-rt/sockets", "/tmp/force-rt"]
    resolved_dir = None
    for cand in candidates:
        if cand and os.path.exists(os.path.join(cand, meter_sock_name)):
            resolved_dir = cand
            break
    if resolved_dir is None:  # 都不存在时保留首选值，交给下面的等待/报错逻辑
        resolved_dir = args.socket_dir or os.environ.get("SOCKET_DIR") \
            or DEFAULT_SOCKET_DIR
    args.socket_dir = resolved_dir

    sock_path = os.path.join(args.socket_dir, METER_FILES[args.meter])
    # 等待仪表 socket 出现（compose 里可能刚启动）
    wait_end = time.monotonic() + 30.0
    while time.monotonic() < wait_end and not os.path.exists(sock_path):
        time.sleep(0.3)
    if not os.path.exists(sock_path):
        print(f"找不到仪表 socket：{sock_path}\n"
              f"请先启动看板与仪表（scripts/local-run.sh up 或 docker compose up）",
              file=sys.stderr)
        return 2

    report: dict = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "base_url": args.base_url,
        "socket_dir": args.socket_dir,
        "meter": args.meter,
        "window_seconds": args.window,
        "checks": [],
    }

    def check(name: str, ok: bool, detail: str = "") -> bool:
        report["checks"].append({"name": name, "pass": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name} {('- ' + detail) if detail else ''}")
        return bool(ok)

    wait_dashboard(args.base_url)
    state0 = call_api(args.base_url, "GET", "/api/state")
    web_pid_start = state0.get("pid")
    report["web_pid_start"] = web_pid_start
    print(f"看板就绪：{args.base_url} web PID={web_pid_start}，"
          f"当前回收开关={state0.get('reclaim')}")

    # 仪表 PID 发现（用于 /proc 线程计数）
    http_meter_pid = None
    try:
        meters = call_api(args.base_url, "GET", "/api/meters", timeout=8)
        http_meter_pid = (meters.get(args.meter) or {}).get("pid")
    except Exception as exc:  # noqa: BLE001
        print(f"  [warn] /api/meters 不可用（可能两路被占）: {exc}")
    meter_pid, pid_source = find_meter_pid(
        args.meter, args.proc_root, http_meter_pid,
        args.socket_dir, args.meter_pid)
    report["meter_pid"] = meter_pid
    report["meter_pid_source"] = pid_source
    print(f"目标仪表 {args.meter} PID={meter_pid}（发现方式：{pid_source}）")
    if meter_pid is None:
        print("无法定位仪表进程 PID，无法统计线程自愿上下文切换", file=sys.stderr)
        if args.mode in ("all", "bench", "bench-one"):
            return 2

    all_ok = True

    if args.mode in ("all", "bench"):
        off = run_context_bench(args.base_url, sock_path, args.meter,
                                meter_pid, False, args.window, report,
                                args.proc_root)
        on = run_context_bench(args.base_url, sock_path, args.meter,
                               meter_pid, True, args.window, report,
                               args.proc_root)
        ratio = (on["ctxt_delta_sum"] / off["ctxt_delta_sum"]) \
            if off["ctxt_delta_sum"] > 0 else float("inf")
        report["ctxt_ratio_on_over_off"] = round(ratio, 4)
        check("CTX-1 回收关闭时两笔等待 5s 有可测切换增量",
              off["ctxt_delta_sum"] > 0, f"delta_off={off['ctxt_delta_sum']}")
        ok_ratio = on["ctxt_delta_sum"] <= CTX_RATIO_LIMIT * off["ctxt_delta_sum"]
        all_ok &= check("CTX-2 回收开启后增量 ≤ 关闭时的一半",
                        ok_ratio,
                        f"off={off['ctxt_delta_sum']} on={on['ctxt_delta_sum']} "
                        f"ratio={ratio:.3f} (限 ≤{CTX_RATIO_LIMIT})")

    if args.mode == "bench-one":
        one = run_context_bench(args.base_url, sock_path, args.meter,
                                 meter_pid, args.enabled, args.window, report)
        report["bench_one"] = one

    if args.mode in ("all", "demo"):
        func = run_functional_demo(args.base_url, sock_path, args.meter, report)
        all_ok &= check("DEMO-1 回收开启且 A 断开后 500ms 内新点读取到本台读数",
                        func["read_ok"],
                        f"elapsed={func['read_success_elapsed_ms']}ms "
                        f"meter={func['read_meter']} value={func['read_value']} "
                        f"attempts={len(func['read_attempts'])}")
        all_ok &= check("DEMO-2 半开 B 放行后仍收到原表力值",
                        func["b_ok"],
                        f"meter={func['b_meter']} value={func['b_value']} "
                        f"reply={func['b_reply']}")

    # PID 不变核对：切换开关前后 web PID；仪表 PID 用 /proc 再确认
    state1 = call_api(args.base_url, "GET", "/api/state")
    web_pid_end = state1.get("pid")
    report["web_pid_end"] = web_pid_end
    pid_web_ok = web_pid_start == web_pid_end
    pid_meter_ok = True
    if meter_pid is not None and os.path.isdir(args.proc_root):
        pid_meter_ok = os.path.isdir(os.path.join(args.proc_root, str(meter_pid)))
    report["pid_stability"] = {"web_unchanged": pid_web_ok,
                               "meter_unchanged": pid_meter_ok,
                               "web_pid": web_pid_end, "meter_pid": meter_pid}
    all_ok &= check("PID-1 切换回收全程看板 PID 不变", pid_web_ok,
                    f"{web_pid_start} -> {web_pid_end}")
    all_ok &= check("PID-2 切换回收全程仪表 PID 不变", pid_meter_ok,
                    f"meter pid={meter_pid}（仍存在于 {args.proc_root}）")

    report["all_pass"] = all_ok and all(c["pass"] for c in report["checks"])
    if args.report:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        print(f"\nJSON 报告已写入 {args.report}")

    print(f"\n==== 回收演示结束："
          f"{'全部断言通过 ✅' if report['all_pass'] else '存在失败 ❌'} ====")
    return 0 if report["all_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
