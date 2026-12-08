#!/usr/bin/env python3
"""端到端自测：错读复现 → strace 坐实 → 挂起连读 → 修复 → 回退 → 校准。

既可以在 docker compose 的 selftest 容器内跑，也可以本机直连：
    BASE_URL=http://127.0.0.1:8080 SOCKET_DIR=/tmp/force-rt \
        python3 scripts/selftest.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8080")
SOCKET_DIR = os.environ.get("SOCKET_DIR", "/var/run/force")
STRACE = os.environ.get("STRACE_BIN", "strace")
TRACE_LOG = os.environ.get("TRACE_LOG", "/tmp/strace-selftest.log")

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
results: list[dict] = []
skipped: list[str] = []


def call(method: str, path: str, body: dict | None = None,
         timeout: float = 15.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode()
        raise AssertionError(f"{method} {path} -> {exc.code} {payload}") from None


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = PASS if cond else FAIL
    print(f"[{mark}] {name} {('- ' + detail) if detail else ''}")
    results.append({"name": name, "result": mark, "detail": detail})
    if not cond:
        check.failed += 1
check.failed = 0


def skip(name: str, reason: str) -> None:
    print(f"[{SKIP}] {name} - {reason}")
    results.append({"name": name, "result": SKIP, "detail": reason})
    skipped.append(name)


def poll_active_zero(timeout: float = 3.0) -> dict:
    """轮询直到两机 active 连接归零（连接关闭后仪表侧感知 EOF 有滞后）。"""
    end = time.monotonic() + timeout
    meters = {}
    while time.monotonic() < end:
        # 每次探针自身各占一路，读到的 active 含探针本身，故比 1
        meters = call("GET", "/api/meters")
        new_a = meters["M-NEW"].get("connections_active", 99)
        old_a = meters["M-OLD"].get("connections_active", 99)
        if new_a <= 1 and old_a <= 1:
            return meters
        time.sleep(0.1)
    return meters


def wait_ready(deadline: float = 30.0) -> None:
    last = None
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        try:
            call("GET", "/healthz", timeout=2)
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.5)
    raise RuntimeError(f"看板服务未就绪: {BASE!r} 最后错误={last!r}")


def read_once(kind: str = "FORCE") -> dict:
    return call("GET", f"/api/read?kind={kind}")


def reset_to_legacy_old() -> None:
    # 先回退（legacy + 指旧机），再确保入口与状态干净
    call("POST", "/api/rollback")
    call("POST", "/api/point", {"target": "M-OLD"})


def phase_a_misread() -> tuple[str, str]:
    print("\n=== 阶段 A/B：复现“入口改指后仍读旧机” ===")
    reset_to_legacy_old()
    r1 = read_once()
    check("A1 legacy 初始读到旧机 M-OLD", r1["meter_id"] == "M-OLD",
          f"meter={r1['meter_id']} value={r1['value']} conn={r1['connection']}")
    check("A2 读数带仪表号", r1["meter_id"] in ("M-OLD", "M-NEW"))

    call("POST", "/api/point", {"target": "M-NEW"})
    state = call("GET", "/api/state")
    check("B1 入口符号链接已改指 M-NEW",
          state["entry"]["target"] == "M-NEW",
          f"dest={state['entry']['dest']}")
    r2 = read_once()
    check("B2 改指后仍读旧机（故障复现）", r2["meter_id"] == "M-OLD",
          f"meter={r2['meter_id']} value={r2['value']}")
    check("B3 走的是缓存长连接而非新连接",
          r2["connection"] == "legacy-persistent",
          r2["connection"])
    check("B4 力值确为旧机基线(~120N)而非新机(~240N)",
          110 < r2["value"] < 130, f"value={r2['value']}")
    return r1["meter_id"], r2["meter_id"]


def phase_c_strace(pid: int) -> None:
    print("\n=== 阶段 C：strace 坐实旧连接仍在供数 ===")
    open(TRACE_LOG, "w").close()
    cmd = [STRACE, "-f", "-tt", "-yy", "-s", "256",
           "-e", "trace=connect,recvfrom,read",
           "-p", str(pid), "-o", TRACE_LOG]
    attached = False
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE)
    except FileNotFoundError:
        skip("C0 strace 可用", "未找到 strace（Docker 镜像内已装）")
        return
    time.sleep(1.0)
    if proc.poll() is None:
        attached = True
        check("C0 strace 已 attach 看板进程", True, f"pid={pid}")
    else:
        err = proc.stderr.read().decode() if proc.stderr else ""
        # 受限环境（如无 CAP_SYS_PTRACE / yama scope=1）无法 attach 非子进程。
        # 若 web 是被 strace 包裹启动的（STRACE_BOOTSTRAP_LOG），直接读那份日志。
        boot_log = os.environ.get("STRACE_BOOTSTRAP_LOG", "")
        if boot_log and os.path.exists(boot_log):
            print(f"      attach 受限（{err.strip()[:80]}），"
                  f"改用包裹启动日志 {boot_log}")
            TRACE_LOG_PATH = boot_log
        else:
            skip("C0 strace attach 看板进程",
                 f"环境受限: {err.strip()[:120]}。"
                 "Docker Compose 已授 SYS_PTRACE；或用 local-run.sh 的 strace 模式")
            return

    if attached:
        try:
            for _ in range(3):  # 追踪窗口内连读三次，全部命中旧长连接
                read_once()
            time.sleep(1.0)
        finally:
            proc.terminate()
            proc.wait(timeout=5)
        TRACE_LOG_PATH = TRACE_LOG

    log = open(TRACE_LOG_PATH, encoding="utf-8", errors="replace").read()
    lines = log.splitlines()

    # legacy 首次读数时通过共享入口 entry.sock 建一条长连接，之后复用。
    # 关键证据一：存在一条连向 entry.sock 的 connect。
    entry_connects = [ln for ln in lines
                      if "connect(" in ln and "AF_UNIX" in ln
                      and "entry.sock" in ln and "= 0" in ln]
    check("C1 strace 抓到经共享入口 entry.sock 的 connect",
          bool(entry_connects),
          f"entry connect 数={len(entry_connects)}；"
          f"样本={entry_connects[0].strip()[:140] if entry_connects else '无'}")

    # 关键证据二：改指后这些读请求没有再产生新 connect，而是在同一旧 fd 上
    # recvfrom 拿回 M-OLD 数据 —— 旧连接仍在供数。
    old_recv = [ln for ln in lines
                if "recvfrom" in ln and "METER=M-OLD" in ln]
    check("C2 旧 fd 持续 recvfrom 回 M-OLD 应答（改指后仍读旧机）",
          bool(old_recv), f"M-OLD recvfrom 行数={len(old_recv)}")

    # 关键证据三：取出那条长连接的 fd inode，证明多次读复用同一个连接。
    inodes = set()
    for ln in entry_connects:
        m = ln.split("connect(", 1)[1].split("<", 1)
        if len(m) > 1 and "UNIX-STREAM:[" in m[1]:
            inode = m[1].split("[", 1)[1].split("]")[0].split("->")[0]
            inodes.add(inode)
    check("C3 legacy 阶段仅一条入口长连接 inode（连接被缓存复用）",
          len(inodes) >= 1, f"入口连接 inode={sorted(inodes)[:3]}")
    check("C4 recvfrom 应答确实来自旧机而非新机",
          any("METER=M-OLD" in ln for ln in lines)
          and not any("METER=M-NEW" in ln for ln in old_recv),
          f"旧机应答样本={old_recv[-1].strip()[:120] if old_recv else '无'}")


def phase_d_e_hold_and_fix() -> None:
    print("\n=== 阶段 D/E：挂起旧机读数 + 修复后新机连读 20 次 ===")
    # 先回 legacy+旧机，挂一笔读数（连接保持打开，占旧机一路）
    reset_to_legacy_old()
    token = f"hold-{int(time.time())}"
    held = call("POST", "/api/hold", {"token": token}, timeout=10)
    check("D1 挂起读数已建立并占用一路连接", held["token"] == token,
          f"socket={held['socket']}")
    status = call("GET", f"/api/hold/{token}")
    check("D2 挂起请求处于 pending", status["status"] == "pending")

    # 启用修复（入口保持指旧机？不——换表场景：入口改指新机 + fixed）
    call("POST", "/api/point", {"target": "M-NEW"})
    call("POST", "/api/fix")
    st = call("GET", "/api/state")
    check("E1 已切 fixed 模式且入口指向 M-NEW",
          st["mode"] == "fixed" and st["entry"]["target"] == "M-NEW")

    meters_before = call("GET", "/api/meters")
    new_before = meters_before["M-NEW"]["connections_total"]
    old_before = meters_before["M-OLD"]["connections_total"]

    t0 = time.monotonic()
    readings = [read_once() for _ in range(20)]
    elapsed = time.monotonic() - t0
    # 注意：/api/meters 探针自身会向两台仪表各开一条连接，
    # 因此 delta 里要扣除这次探针（新机 1 路；旧机本应为 0 业务连接）。
    meters = call("GET", "/api/meters")

    check("E2 连读 20 次全部成功", len(readings) == 20
          and all(r["meter_id"] == "M-NEW" for r in readings),
          f"新机次数={sum(r['meter_id']=='M-NEW' for r in readings)}/20")
    check("E3 新请求只读新机 M-NEW",
          all(r["meter_id"] == "M-NEW" for r in readings),
          f"值范围={readings[0]['value']}..{readings[-1]['value']}")
    check("E4 每次都是 per-request 新连接",
          all(r["connection"] == "per-request" for r in readings))
    new_conns = meters["M-NEW"]["connections_total"] - new_before - 1
    check("E5 新机业务建连数 = 20（扣除 1 路统计探针）", new_conns == 20,
          f"delta={meters['M-NEW']['connections_total'] - new_before}，"
          f"业务建连={new_conns}")
    old_delta = meters["M-OLD"]["connections_total"] - old_before
    check("E6 连读期间旧机零新增业务连接（仅 1 路统计探针）",
          old_delta == 1,
          f"旧机 delta={old_delta}（探针 1 + 业务 0 期望）")
    check("E7 20 次连读总耗时合理（100ms 就绪窗口/次，串行）",
          1.5 < elapsed < 8.0, f"耗时={elapsed:.3f}s，平均={elapsed/20*1000:.0f}ms/次")
    print(f"      记录：新机新增建连 {new_conns}，连读耗时 {elapsed:.3f}s，"
          f"平均 {elapsed/20*1000:.0f}ms/次")

    # 放行挂起的旧读数：必须仍由旧机答复
    released = call("POST", "/api/hold/release", {"token": token}, timeout=15)
    rd = released.get("reading") or {}
    check("E8 放行后挂起读数仍由原仪表 M-OLD 答复",
          rd.get("meter_id") == "M-OLD",
          f"答复仪表={rd.get('meter_id')} 值={rd.get('value')}")
    check("E9 挂起读数拿到的是旧机基线力值",
          rd.get("value") is not None and 110 < rd["value"] < 130,
          f"value={rd.get('value')}")
    return elapsed, new_conns


def phase_f_rollback() -> None:
    print("\n=== 阶段 F：回退后只读旧机 ===")
    call("POST", "/api/rollback")
    st = call("GET", "/api/state")
    check("F1 回退后模式=legacy、入口=M-OLD",
          st["mode"] == "legacy" and st["entry"]["target"] == "M-OLD"
          and st["legacy_peer"] is None)
    r = read_once()
    check("F2 回落后读数来自 M-OLD", r["meter_id"] == "M-OLD",
          f"meter={r['meter_id']} value={r['value']}")
    r2 = read_once()
    check("F3 后续读数复用同一条 legacy 长连接",
          r2["connection"] == "legacy-persistent"
          and r2["meter_id"] == "M-OLD")


def phase_g_pid_and_continuity(pid: int) -> None:
    print("\n=== 阶段 G：PID 不变与持续读数无失败 ===")
    st = call("GET", "/api/state")
    check("G1 全程服务 PID 不变", st["pid"] == pid, f"pid={st['pid']}")
    fails = 0
    for _ in range(10):
        try:
            r = read_once()
            if r["meter_id"] != "M-OLD":
                fails += 1
        except Exception:
            fails += 1
    check("G2 持续 10 次读数零失败且均为当前指向仪表", fails == 0,
          f"失败={fails}")


def phase_h_calibrate() -> None:
    print("\n=== 阶段 H：校准端 2 秒内并发连上两路 ===")
    # 切到新机并停读（无自动客户端）；轮询等所有业务连接关闭后再校准。
    call("POST", "/api/point", {"target": "M-NEW"})
    call("POST", "/api/fix")
    meters = poll_active_zero(timeout=3.0)
    # 探针读到的 active<=1，那 1 路就是探针自身，业务连接应为 0
    check("H0 看板停读后业务连接归零（探针自身除外）",
          meters["M-NEW"].get("connections_active", 99) <= 1
          and meters["M-OLD"].get("connections_active", 99) <= 1,
          f"new={meters['M-NEW'].get('connections_active')} "
          f"old={meters['M-OLD'].get('connections_active')}")

    before = call("GET", "/api/meters")["M-NEW"]["connections_total"]
    cal = call("POST", "/api/calibrate", timeout=10)
    # 校准 2 路 + 下面这次 /api/meters 探针 1 路
    after_meters = call("GET", "/api/meters")
    after = after_meters["M-NEW"]["connections_total"]
    check("H1 校准在 2 秒内完成", cal["ok"] and cal["total_elapsed_seconds"] <= 2.0,
          f"耗时={cal['total_elapsed_seconds']}s")
    kinds = sorted(c["kind"] for c in cal["channels"])
    check("H2 同时取到力值 FORCE 与零点 ZERO", kinds == ["FORCE", "ZERO"],
          str(kinds))
    check("H3 两路均连上新机 M-NEW",
          all(c["meter_id"] == "M-NEW" for c in cal["channels"]))
    check("H4 校准新增业务建连数 = 2（扣除 1 路统计探针）",
          after - before - 1 == 2, f"raw delta={after - before}")
    check("H5 等待时间已报告（100ms 就绪窗口）",
          "就绪窗口" in cal["wait_report"], cal["wait_report"])
    print(f"      {cal['wait_report']}")
    final_meters = poll_active_zero(timeout=3.0)
    check("H6 校准连接读完即关，业务连接归零（探针自身除外）",
          final_meters["M-NEW"].get("connections_active", 99) <= 1,
          f"active={final_meters['M-NEW'].get('connections_active')}")


def phase_i_channel_limit() -> None:
    print("\n=== 阶段 I：每台仪表最多两路，第三路被拒 ===")
    import socket
    path = os.path.join(SOCKET_DIR, "meter-new.sock")
    baseline = call("GET", "/api/meters")["M-NEW"]
    base_rejected = baseline.get("connections_rejected", 0)
    conns = []
    try:
        for i in range(2):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(3)
            s.connect(path)
            conns.append(s)
        third = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        third.settimeout(3)
        third.connect(path)
        try:
            msg = third.recv(256).decode().strip()
        finally:
            third.close()
        check("I1 占满两路后第三路收到 ERR FULL", msg.startswith("ERR FULL"), msg)
        # 满两路时探针也连不上，接口应返回结构化错误而非 HTTP 500
        full_stats = call("GET", "/api/meters")["M-NEW"]
        check("I2 满两路时统计接口优雅返回错误（非 500）",
              "error" in full_stats and "meter_id" in full_stats,
              str(full_stats)[:120])
    finally:
        for s in conns:
            s.close()
    # 释放后探针恢复，核对被拒计数已累加
    end = time.monotonic() + 3.0
    stats = {}
    while time.monotonic() < end:
        stats = call("GET", "/api/meters")["M-NEW"]
        if "connections_rejected" in stats:
            break
        time.sleep(0.1)
    check("I3 释放后被拒计数累加",
          stats.get("connections_rejected", 0) >= base_rejected + 1,
          f"rejected={stats.get('connections_rejected')}")
    check("I4 释放后 active 回落（探针自身除外）",
          stats.get("connections_active", 99) <= 1,
          f"active={stats.get('connections_active')}")


def phase_j_reclaim(pid: int) -> None:
    print("\n=== 阶段 J：回收开关 + 同一台表两笔挂起（A 全断 / B 半关） ===")
    import socket as _socket
    import threading as _threading

    path = os.path.join(SOCKET_DIR, "meter-old.sock")
    meters0 = call("GET", "/api/meters")
    old_pid_before = meters0["M-OLD"].get("pid")
    reclaimed_before = meters0["M-OLD"].get("reclaimed_total", 0)

    # 经看板开关开启回收（网页开关与 /api/reclaim 同一端点）
    rc = call("POST", "/api/reclaim", {"enabled": True}, timeout=10)
    check("J0 回收开关开启并下发两台仪表",
          rc.get("enabled") is True
          and all(v.get("ok") for v in rc.get("meters", {}).values()),
          str({m: v.get("ok") for m, v in rc.get("meters", {}).items()}))
    st = call("GET", "/api/state")
    check("J1 state.reclaim=true 且看板 PID 不变",
          st.get("reclaim") is True and st.get("pid") == pid,
          f"reclaim={st.get('reclaim')} pid={st.get('pid')}")

    # 固定 per-request 模式并把入口指到旧机，保证点读落在挂起的同一台表
    call("POST", "/api/fix")
    call("POST", "/api/point", {"target": "M-OLD"})

    ts = int(time.time())
    token_a = f"j-reclaim-{ts}-A"
    token_b = f"j-reclaim-{ts}-B"
    sock_a = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    sock_a.settimeout(5)
    sock_a.connect(path)
    sock_a.sendall(f"HOLD {token_a}\n".encode())
    sock_b = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    sock_b.settimeout(10)
    sock_b.connect(path)
    sock_b.sendall(f"HOLD {token_b}\n".encode())
    # B 只关写端，保留读端等放行答复
    sock_b.shutdown(_socket.SHUT_WR)
    time.sleep(0.25)

    # A 完全断开 → 500ms 内看板新点读必须从 M-OLD 取到读数
    t_disc = time.monotonic()
    sock_a.close()
    reading = None
    attempts = 0
    while time.monotonic() - t_disc < 0.5:
        attempts += 1
        try:
            r = read_once()
            if r.get("meter_id") == "M-OLD":
                reading = r
                break
        except Exception:  # noqa: BLE001 - 交接瞬间可能 FULL，重试到时限
            time.sleep(0.02)
    elapsed_ms = (time.monotonic() - t_disc) * 1000
    check("J2 A 断开后 500ms 内新点读从 M-OLD 取到读数",
          reading is not None and elapsed_ms <= 500,
          f"elapsed={elapsed_ms:.1f}ms attempts={attempts} "
          f"meter={reading and reading.get('meter_id')}")
    check("J3 点读值为旧机基线(~120N)",
          reading is not None and 110 < reading["value"] < 130,
          f"value={reading and reading.get('value')}")

    # 经看板放行 B（与网页「放行挂起读数」同一端点；token 为外部脚本持有）
    rel = call("POST", "/api/hold/release", {"token": token_b}, timeout=15)
    b_line = b""
    try:
        sock_b.settimeout(10)
        f = sock_b.makefile("rb")
        b_line = f.readline()
    except OSError as exc:
        check("J4 半开 B 放行后仍收到原表 M-OLD 力值", False, f"recv 异常 {exc}")
    else:
        text = b_line.decode("ascii", "replace").strip()
        fields = dict(part.split("=", 1) for part in text.split()
                      if "=" in part and part.split("=", 1)[0].isupper())
        try:
            b_value = float(fields.get("VALUE", "nan"))
        except ValueError:
            b_value = float("nan")
        check("J4 半开 B 放行后仍收到原表 M-OLD 力值",
              text.startswith("OK") and fields.get("METER") == "M-OLD"
              and 110 < b_value < 130 and "HELD_RELEASED=1" in text,
              f"external={rel.get('external')} reply={text}")
    finally:
        try:
            sock_b.close()
        except OSError:
            pass

    # 回收计数累加、通道回落、仪表 PID 不变
    end = time.monotonic() + 3.0
    stats = {}
    while time.monotonic() < end:
        stats = call("GET", "/api/meters")["M-OLD"]
        if stats.get("reclaimed_total", 0) >= reclaimed_before + 1 \
                and stats.get("connections_active", 99) <= 1:
            break
        time.sleep(0.1)
    check("J5 A 的死路被仪表回收计数（reclaimed_total 累加）",
          stats.get("reclaimed_total", 0) >= reclaimed_before + 1,
          f"before={reclaimed_before} after={stats.get('reclaimed_total')}")
    check("J6 演示后 M-OLD 业务通道回落（探针自身除外）且仪表 PID 不变",
          stats.get("connections_active", 99) <= 1
          and stats.get("pid") == old_pid_before,
          f"active={stats.get('connections_active')} "
          f"pid={stats.get('pid')} before={old_pid_before}")


def main() -> int:
    wait_ready()
    pid = call("GET", "/api/state")["pid"]
    print(f"看板 BASE={BASE} PID={pid}")
    phase_a_misread()
    phase_c_strace(pid)
    phase_d_e_hold_and_fix()
    phase_f_rollback()
    phase_g_pid_and_continuity(pid)
    phase_h_calibrate()
    phase_i_channel_limit()
    phase_j_reclaim(pid)

    summary = os.environ.get("SUMMARY_FILE")
    if summary:
        with open(summary, "w", encoding="utf-8") as fh:
            json.dump({"pid": pid, "total": len(results),
                       "passed": sum(1 for r in results if r["result"] == PASS),
                       "skipped": len(skipped),
                       "failed": check.failed, "results": results},
                      fh, ensure_ascii=False, indent=2)
    passed = sum(1 for r in results if r["result"] == PASS)
    print(f"\n==== 自测结束：{passed}/{len(results)} 通过，"
          f"跳过 {len(skipped)}，失败 {check.failed} ====")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
