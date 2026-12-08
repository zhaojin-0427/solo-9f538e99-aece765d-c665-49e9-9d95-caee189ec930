"""测力台看板服务（Flask）。

背景故障：换表后只改了共享入口 socket 的指向，但旧版看板进程把首次
建立的仪表长连接缓存复用，于是入口虽已改指新机，看板仍通过旧连接读
旧机。本服务保留该故障模式（mode=legacy），并提供修复（mode=fixed，
每次读请求新建连接，建连时才解析入口指向）与一键回退。

端点总览：
  GET  /                 看板页面（读数旁标仪表号）
  GET  /api/state        当前模式、入口指向、解析到的实际 socket
  GET  /api/read?kind=FORCE|ZERO
                         读一次；返回读数、仪表号、耗时与连接信息
  POST /api/point        改入口指向 {target: M-OLD|M-NEW}
  POST /api/fix          启用修复（切 fixed 模式，丢弃旧长连接）
  POST /api/rollback     回退（切 legacy 模式并把入口指回旧机）
  POST /api/reclaim      回收开关 {enabled: bool}，运行期下发两台仪表，
                         切换不重启 web/仪表，PID 不变
  GET  /api/meters       两台仪表自报的连接统计（含仪表 PID、回收计数）
  POST /api/hold         挂起一笔读数 {token}，连接保持打开
  POST /api/hold/release {token}  放行挂起读数（写控制目录）
  GET  /api/hold/<token> 查看挂起读数结果
  POST /api/calibrate    校准端：2 秒内并发连上当前机两路，取力值+零点
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from flask import Flask, jsonify, render_template, request

from meter_client import HeldRead, MeterClient, MeterError, MeterFull

SOCKET_DIR = os.environ.get("SOCKET_DIR", "/var/run/force")
CONTROL_DIR = os.environ.get("CONTROL_DIR", "/var/run/force/control")
STATE_FILE = os.environ.get("STATE_FILE", "/var/run/force/state.json")
CALIBRATE_TIMEOUT = float(os.environ.get("CALIBRATE_TIMEOUT", "2.0"))

METER_OLD = "M-OLD"
METER_NEW = "M-NEW"
METER_FILES = {METER_OLD: "meter-old.sock", METER_NEW: "meter-new.sock"}
ENTRY_NAME = "entry.sock"

app = Flask(__name__)
_state_lock = threading.RLock()
_legacy_lock = threading.RLock()
_held_lock = threading.RLock()
_held_reads: dict[str, HeldRead] = {}
_legacy_conn = None          # legacy 模式缓存的长连接
_legacy_peer = None          # 该长连接实际连着哪台仪表


# ---------------------------------------------------------------------- #
# 状态与入口指向
# ---------------------------------------------------------------------- #
def _default_state() -> dict:
    return {
        "mode": "legacy",          # legacy=故障版（缓存长连接）/ fixed=修复版
        "target": METER_OLD,       # 入口应指向的仪表
        "reclaim": False,          # 挂起通道回收开关（运行期切换，不重启任何进程）
        "history": [],             # 指向/模式/回收开关变更留痕
    }


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        for key, val in _default_state().items():
            state.setdefault(key, val)
        return state
    except (FileNotFoundError, json.JSONDecodeError):
        return _default_state()


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def entry_path() -> str:
    return os.path.join(SOCKET_DIR, ENTRY_NAME)


def target_socket(target: str) -> str:
    return os.path.join(SOCKET_DIR, METER_FILES[target])


def repoint_entry(target: str) -> None:
    """把共享入口 entry.sock 用符号链接改指到目标仪表的 socket。"""
    link = entry_path()
    tmp_link = link + ".linktmp"
    if os.path.islink(tmp_link) or os.path.exists(tmp_link):
        os.unlink(tmp_link)
    # 用绝对路径做链接目标，避免相对符号链接随工作目录失效
    os.symlink(target_socket(target), tmp_link)
    os.replace(tmp_link, link)  # 原子换链；已建立的旧连接不受影响


def resolve_entry() -> dict:
    """解析入口当前指向（不建连，只读符号链接）。"""
    link = entry_path()
    try:
        dest = os.readlink(link)
    except OSError:
        return {"entry": link, "dest": None, "target": None, "exists": False}
    base = os.path.basename(dest)
    target = next((k for k, v in METER_FILES.items() if v == base), None)
    return {
        "entry": link,
        "dest": dest,
        "target": target,
        "exists": os.path.exists(link),
    }


def propagate_reclaim(enabled: bool) -> dict:
    """把回收开关通过行协议下发给两台仪表（各开一条短连接）。

    只写仪表进程内的开关标志，不重启看板/仪表，因此两边 PID 都不变。
    单台失败不影响另一台，结果逐台返回供页面/脚本核对。
    """
    out: dict[str, dict] = {}
    for meter, fname in METER_FILES.items():
        try:
            fields = MeterClient(os.path.join(SOCKET_DIR, fname),
                                timeout=5.0).set_reclaim(enabled)
            out[meter] = {"ok": True,
                          "enabled": fields.get("ENABLED", str(int(enabled))),
                          "pid": int(fields["PID"]) if fields.get("PID") else None}
        except (MeterError, OSError) as exc:
            out[meter] = {"ok": False, "error": str(exc)}
    return out


def startup_sync_reclaim() -> None:
    """看板启动后把 state.json 里持久化的回收开关补发给仪表。

    Compose 下仪表与看板分别常驻、仪表不读 state.json；若看板重启而
    state 中 reclaim=True，需要等仪表 socket 就绪后重新下发，保持一致。
    """
    state = load_state()
    enabled = bool(state.get("reclaim", False))
    if not enabled:
        return
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        results = propagate_reclaim(True)
        if all(v.get("ok") for v in results.values()):
            return
        time.sleep(1.0)


def _record(state: dict, action: str, detail: dict) -> None:
    state["history"].append({
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "action": action,
        **detail,
    })
    state["history"] = state["history"][-50:]


# ---------------------------------------------------------------------- #
# legacy 故障模式：进程内缓存一条长连接，入口改指后仍读旧机
# ---------------------------------------------------------------------- #
def _parse_kv(resp: str) -> dict:
    """只解析顶层 KEY=VALUE 标记，跳过 STAT 后的 JSON 负载。"""
    out = {}
    for part in resp.split():
        if "=" in part and not part.startswith("{"):
            k, v = part.split("=", 1)
            if k.isupper():
                out[k] = v
    return out


class LegacyConnection:
    """模拟旧版看板：首次读数时建一条长连接并永久复用。"""

    def __init__(self, socket_path: str) -> None:
        import socket as _socket
        self.socket_path = socket_path
        self.conn = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        self.conn.settimeout(10.0)
        self.conn.connect(socket_path)
        self.connected_at = time.monotonic()
        self._serial = threading.Lock()

    def _roundtrip(self, cmd: str) -> str:
        self.conn.sendall((cmd + "\n").encode("ascii"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = self.conn.recv(256)
            if not chunk:
                raise MeterError("旧长连接已断开")
            data += chunk
        return data.decode("ascii").strip()

    def read(self, kind: str) -> dict:
        with self._serial:
            start = time.monotonic()
            # 建连后的 100ms 就绪窗口（仪表从 accept 起算，先睡到窗口边界）
            wait_left = 0.100 - (time.monotonic() - self.connected_at)
            waited = max(0.0, wait_left)
            if wait_left > 0:
                time.sleep(wait_left)
            # 仍可能因 connect/accept 时间差收到 NOT_READY，按提示重试
            resp = self._roundtrip(f"READ {kind}")
            while resp.startswith("NOT_READY"):
                backoff = 0.02
                for part in resp.split():
                    if part.startswith("WAIT_MS="):
                        try:
                            backoff = max(0.005,
                                          int(part.split("=", 1)[1]) / 1000.0)
                        except ValueError:
                            pass
                time.sleep(backoff)
                waited += backoff
                resp = self._roundtrip(f"READ {kind}")
            if not resp.startswith("OK"):
                raise MeterError(resp)
            fields = _parse_kv(resp)
            return {
                "meter_id": fields.get("METER", "?"),
                "kind": fields.get("KIND", "?"),
                "value": float(fields["VALUE"]),
                "raw": resp,
                "socket_path": self.socket_path,
                "wait_seconds": waited,
                "elapsed_seconds": time.monotonic() - start,
                "connection": "legacy-persistent",
            }

    def close(self) -> None:
        try:
            self.conn.close()
        except OSError:
            pass


def _get_legacy_conn() -> LegacyConnection:
    global _legacy_conn, _legacy_peer
    with _legacy_lock:
        if _legacy_conn is None:
            path = entry_path()  # 仅在首次建连时解析一次入口
            _legacy_conn = LegacyConnection(path)
            _legacy_peer = resolve_entry()["target"]
        return _legacy_conn


def _drop_legacy_conn() -> None:
    global _legacy_conn, _legacy_peer
    with _legacy_lock:
        if _legacy_conn is not None:
            _legacy_conn.close()
        _legacy_conn = None
        _legacy_peer = None


# ---------------------------------------------------------------------- #
# 读路由
# ---------------------------------------------------------------------- #
def do_read(kind: str) -> dict:
    state = load_state()
    mode = state["mode"]
    if mode == "legacy":
        try:
            result = _get_legacy_conn().read(kind)
        except (MeterError, OSError):
            # 长连接失效（仪表重启/启动时序）：丢弃后重建一次
            _drop_legacy_conn()
            result = _get_legacy_conn().read(kind)
        result["mode"] = "legacy"
        result["entry_target"] = state["target"]
        result["peer_meter"] = _legacy_peer
        return result

    # fixed：每次请求新建连接，此刻才解析入口指向，读完即关
    path = entry_path()
    client = MeterClient(path)
    reading = client.read(kind)
    result = asdict(reading)
    result["mode"] = "fixed"
    result["entry_target"] = state["target"]
    result["peer_meter"] = reading.meter_id
    result["connection"] = "per-request"
    return result


# ---------------------------------------------------------------------- #
# 页面与 API
# ---------------------------------------------------------------------- #
@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/state")
def api_state():
    state = load_state()
    return jsonify({
        "mode": state["mode"],
        "target": state["target"],
        "reclaim": bool(state.get("reclaim", False)),
        "pid": os.getpid(),
        "entry": resolve_entry(),
        "legacy_peer": _legacy_peer,
        "held": sorted(_held_reads),
        "history": state["history"],
    })


@app.post("/api/reclaim")
def api_reclaim():
    """回收开关：运行期切换挂起通道回收策略，并下发给两台仪表。

    不重启 web/仪表进程，切换前后看板与仪表 PID 均保持不变。
    body: {"enabled": true|false}
    """
    body = request.get_json(silent=True) or {}
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return jsonify({"error": "enabled 必须是布尔值 true/false"}), 400
    with _state_lock:
        state = load_state()
        old = bool(state.get("reclaim", False))
        state["reclaim"] = enabled
        _record(state, "reclaim", {"from": old, "to": enabled})
        save_state(state)
    # 锁外做 socket 下发，避免网络往返阻塞其它状态接口
    meters = propagate_reclaim(enabled)
    ok_all = all(v.get("ok") for v in meters.values())
    return jsonify({
        "ok": ok_all,
        "enabled": enabled,
        "web_pid": os.getpid(),
        "meters": meters,
        "note": ("回收已开启：完全断开的挂起通道将被立即回收，"
                 "半关闭(SHUT_WR)等待中的通道保留" if enabled else
                 "回收已关闭：恢复旧版 20ms 文件轮询，断开的挂起通道"
                 "占用至 120s 保护超时"),
    })


@app.get("/api/read")
def api_read():
    kind = (request.args.get("kind") or "FORCE").upper()
    if kind not in ("FORCE", "ZERO"):
        return jsonify({"error": "kind 仅支持 FORCE / ZERO"}), 400
    try:
        return jsonify(do_read(kind))
    except MeterFull as exc:
        return jsonify({"error": "仪表两路已满", "detail": str(exc)}), 503
    except MeterError as exc:
        return jsonify({"error": str(exc)}), 502


@app.post("/api/point")
def api_point():
    body = request.get_json(silent=True) or {}
    target = body.get("target")
    if target not in METER_FILES:
        return jsonify({"error": f"target 必须是 {list(METER_FILES)}"}), 400
    with _state_lock:
        state = load_state()
        old = state["target"]
        repoint_entry(target)
        state["target"] = target
        _record(state, "point", {"from": old, "to": target})
        save_state(state)
    return jsonify({"ok": True, "target": target, "entry": resolve_entry()})


@app.post("/api/fix")
def api_fix():
    """启用修复：切 per-request 模式并丢弃缓存的旧长连接。"""
    with _state_lock:
        state = load_state()
        old_mode = state["mode"]
        _drop_legacy_conn()
        state["mode"] = "fixed"
        _record(state, "fix", {"from_mode": old_mode})
        save_state(state)
    return jsonify({"ok": True, "mode": "fixed"})


@app.post("/api/rollback")
def api_rollback():
    """回退：入口指回旧机并恢复 legacy 长连接模式。"""
    with _state_lock:
        state = load_state()
        old_mode, old_target = state["mode"], state["target"]
        _drop_legacy_conn()
        repoint_entry(METER_OLD)
        state["mode"] = "legacy"
        state["target"] = METER_OLD
        _record(state, "rollback",
                {"from_mode": old_mode, "from_target": old_target})
        save_state(state)
    return jsonify({"ok": True, "mode": "legacy", "target": METER_OLD})


@app.get("/api/meters")
def api_meters():
    out = {}
    for meter, fname in METER_FILES.items():
        try:
            out[meter] = MeterClient(os.path.join(SOCKET_DIR, fname)).stat()
        except MeterFull as exc:
            # 满两路时无法再开探针连接，返回已知状态而非 500
            out[meter] = {"meter_id": meter, "error": "FULL",
                          "detail": str(exc), "note": "两路占满，计数暂不可读"}
        except (MeterError, OSError) as exc:
            out[meter] = {"meter_id": meter, "error": str(exc)}
    return jsonify(out)


# ---------------------------------------------------------------------- #
# 挂起读数（测试用）
# ---------------------------------------------------------------------- #
@app.post("/api/hold")
def api_hold():
    body = request.get_json(silent=True) or {}
    token = body.get("token") or f"hold-{uuid.uuid4().hex[:8]}"
    with _held_lock:
        if token in _held_reads:
            return jsonify({"error": f"token {token} 已存在"}), 409
        client = MeterClient(entry_path())
        try:
            held = client.hold(token)
        except MeterFull as exc:
            return jsonify({"error": "仪表两路已满", "detail": str(exc)}), 503
        _held_reads[token] = held
    state = load_state()
    return jsonify({
        "ok": True,
        "token": token,
        "socket": held.socket_path,
        "mode": state["mode"],
        "target": state["target"],
        "note": "连接保持打开并占用一路，等待 /api/hold/release 放行",
    })


@app.post("/api/hold/release")
def api_hold_release():
    body = request.get_json(silent=True) or {}
    token = body.get("token")
    if not token:
        return jsonify({"error": "缺少 token"}), 400
    os.makedirs(CONTROL_DIR, exist_ok=True)
    flag = os.path.join(CONTROL_DIR, f"release-{token}")
    with open(flag, "w", encoding="utf-8") as fh:
        fh.write(f"released at {time.time()}\n")
    with _held_lock:
        held = _held_reads.get(token)
    result = None
    external = held is None
    if held is not None:
        try:
            reading = held.wait(timeout=10.0)
            result = asdict(reading)
        finally:
            with _held_lock:
                _held_reads.pop(token, None)
            held.close()
    # 外部脚本直接挂在仪表上的 token 不在 _held_reads 中：
    # 放行标志已写入共享控制目录，仪表会把答复发回脚本自己的连接，
    # 看板这里返回 external=true，由陪测脚本接收并核对原表力值。
    return jsonify({"ok": True, "token": token,
                    "external": external, "reading": result})


@app.get("/api/hold/<token>")
def api_hold_status(token: str):
    with _held_lock:
        held = _held_reads.get(token)
        if held is None:
            return jsonify({"token": token, "status": "not-found"}), 404
        return jsonify({
            "token": token,
            "status": "pending",
            "socket": held.socket_path,
            "age_seconds": round(time.monotonic() - held.started_at, 3),
        })


# ---------------------------------------------------------------------- #
# 校准端：看板停读后，2 秒内并发连上当前机两路取力值与零点
# ---------------------------------------------------------------------- #
@app.post("/api/calibrate")
def api_calibrate():
    t0 = time.monotonic()
    path = entry_path()
    target = resolve_entry()["target"]

    def _one(kind: str) -> dict:
        started = time.monotonic() - t0
        client = MeterClient(path, timeout=CALIBRATE_TIMEOUT)
        reading = client.read(kind)
        return {
            "kind": kind,
            "meter_id": reading.meter_id,
            "value": reading.value,
            "wait_seconds": round(reading.wait_seconds, 4),
            "elapsed_seconds": round(reading.elapsed_seconds, 4),
            "connect_offset_seconds": round(started, 4),
        }

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_force = pool.submit(_one, "FORCE")
            fut_zero = pool.submit(_one, "ZERO")
            force = fut_force.result(timeout=CALIBRATE_TIMEOUT)
            zero = fut_zero.result(timeout=CALIBRATE_TIMEOUT)
    except MeterFull as exc:
        return jsonify({"error": "仪表两路已满，无法同时校准",
                        "detail": str(exc)}), 503
    except Exception as exc:  # noqa: BLE001 - 超时/仪表错误统一上报
        return jsonify({"error": f"校准失败: {exc}"}), 502

    total = time.monotonic() - t0
    ok = total <= CALIBRATE_TIMEOUT and force["meter_id"] == zero["meter_id"]
    return jsonify({
        "ok": ok,
        "target": target,
        "total_elapsed_seconds": round(total, 4),
        "limit_seconds": CALIBRATE_TIMEOUT,
        "channels": [force, zero],
        "wait_report": (
            f"两路并发建连，建连后就绪窗口等待 "
            f"{max(force['wait_seconds'], zero['wait_seconds'])*1000:.0f}ms "
            f"量级，总耗时 {total*1000:.0f}ms（限值 {CALIBRATE_TIMEOUT*1000:.0f}ms）"
        ),
    })


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "pid": os.getpid()})


if __name__ == "__main__":
    os.makedirs(SOCKET_DIR, exist_ok=True)
    os.makedirs(CONTROL_DIR, exist_ok=True)
    # 首次启动：初始化入口符号链接（默认指向旧机）
    if not os.path.islink(entry_path()):
        state = load_state()
        repoint_entry(state["target"])
    # 若 state.json 里回收开关为开，后台等仪表就绪后补发一次（不阻塞启动）
    threading.Thread(target=startup_sync_reclaim, daemon=True).start()
    app.run(host="0.0.0.0", port=8080, threaded=True, use_reloader=False)
