#!/usr/bin/env bash
# 不依赖 Docker 的本机联调：用独立 venv 起两台模拟仪表 + Flask 看板。
# 用法:
#   scripts/local-run.sh up         普通启动
#   scripts/local-run.sh up-strace  用 strace 包裹 web 启动（受限环境也能追踪）
#   scripts/local-run.sh down
#   scripts/local-run.sh logs
#   scripts/local-run.sh selftest
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RUN_DIR="${RUN_DIR:-/tmp/force-rt}"
VENV="${VENV:-/tmp/probe-venv}"
LOG_DIR="${RUN_DIR}/logs"
# 优先用显式 PY，其次项目 venv；venv 不存在时回退系统 python3
# （flask 装在用户站点 ~/.local 时系统 python3 同样可导入）。
PY="${PY:-${VENV}/bin/python}"
if [ ! -x "${PY}" ]; then
  PY="$(command -v python3)"
fi
STRACE_LIB="/tmp/strace-root/usr/lib/x86_64-linux-gnu"
STRACE_BIN="${STRACE_BIN:-/tmp/strace-root/usr/bin/strace}"
BOOT_STRACE_LOG="${RUN_DIR}/web-boot.strace"

mkdir -p "${RUN_DIR}/sockets/control" "${LOG_DIR}"

start_meters() {
  SOCKET_DIR="${RUN_DIR}/sockets" \
    CONTROL_DIR="${RUN_DIR}/sockets/control" \
    STATE_FILE="${RUN_DIR}/state.json" \
    "${PY}" "${ROOT}/meters/meter_sim.py" --id M-OLD \
      --socket "${RUN_DIR}/sockets/meter-old.sock" \
      --control-dir "${RUN_DIR}/sockets/control" --base-force 120 \
      >"${LOG_DIR}/meter-old.log" 2>&1 &
  echo $! > "${RUN_DIR}/meter-old.pid"
  SOCKET_DIR="${RUN_DIR}/sockets" \
    CONTROL_DIR="${RUN_DIR}/sockets/control" \
    STATE_FILE="${RUN_DIR}/state.json" \
    "${PY}" "${ROOT}/meters/meter_sim.py" --id M-NEW \
      --socket "${RUN_DIR}/sockets/meter-new.sock" \
      --control-dir "${RUN_DIR}/sockets/control" --base-force 240 \
      >"${LOG_DIR}/meter-new.log" 2>&1 &
  echo $! > "${RUN_DIR}/meter-new.pid"

  for _ in $(seq 1 50); do
    [ -S "${RUN_DIR}/sockets/meter-old.sock" ] && \
    [ -S "${RUN_DIR}/sockets/meter-new.sock" ] && break
    sleep 0.2
  done
  [ -S "${RUN_DIR}/sockets/meter-old.sock" ] && \
  [ -S "${RUN_DIR}/sockets/meter-new.sock" ] || \
    { echo "仪表 socket 未就绪"; exit 1; }
}

start_web() {
  local wrap=("${PY}")
  if [ "${1:-}" = "strace" ]; then
    if [ ! -x "${STRACE_BIN}" ]; then
      echo "找不到 ${STRACE_BIN}，回退普通启动";
    else
      echo "以 strace 包裹 web，日志: ${BOOT_STRACE_LOG}"
      wrap=(env LD_LIBRARY_PATH="${STRACE_LIB}" "${STRACE_BIN}"
            -f -tt -yy -s 256 -e trace=connect,recvfrom,read
            -o "${BOOT_STRACE_LOG}" "${PY}")
    fi
  fi
  SOCKET_DIR="${RUN_DIR}/sockets" \
    CONTROL_DIR="${RUN_DIR}/sockets/control" \
    STATE_FILE="${RUN_DIR}/state.json" \
    "${wrap[@]}" "${ROOT}/app/server.py" >"${LOG_DIR}/web.log" 2>&1 &
  echo $! > "${RUN_DIR}/web.pid"
}

up() {
  if ! "${PY}" -c "import flask" >/dev/null 2>&1; then
    echo "缺少 flask：请先建 venv 并 pip install -r requirements.txt，" \
         "或用 python3 -m pip install --user flask==3.1.3（当前 PY=${PY}）"
    exit 1
  fi
  start_meters
  start_web "${1:-plain}"
  echo "已启动：web=http://127.0.0.1:8080  PID 文件在 ${RUN_DIR}/*.pid"
  echo "断连回收演示：scripts/local-run.sh reclaim"
}

reclaim() {
  BASE_URL="${BASE_URL:-http://127.0.0.1:8080}" \
  SOCKET_DIR="${RUN_DIR}/sockets" \
  RUN_DIR="${RUN_DIR}" \
  PY="${PY}" \
    bash "${ROOT}/scripts/reclaim_demo.sh" "${@:-all}"
}

down() {
  # 只按记录的 PID 杀，避免 pkill -f 误伤执行脚本的 shell 自身
  for n in web meter-old meter-new; do
    f="${RUN_DIR}/${n}.pid"
    if [ -f "$f" ]; then
      pid="$(cat "$f")"
      # strace 包裹时 pid 是 strace，连带杀其整个进程组的子进程
      kill "$pid" 2>/dev/null || true
      pkill -P "$pid" 2>/dev/null || true
      rm -f "$f"
    fi
  done
  sleep 0.5
  rm -f "${RUN_DIR}/sockets"/entry.sock* "${RUN_DIR}/state.json"
  echo "已停止（仪表 socket 文件保留）"
}

selftest() {
  BASE_URL=http://127.0.0.1:8080 \
  SOCKET_DIR="${RUN_DIR}/sockets" \
  TRACE_LOG="${RUN_DIR}/strace.log" \
  STRACE_BIN="${STRACE_BIN}" \
  STRACE_BOOTSTRAP_LOG="${BOOT_STRACE_LOG}" \
  SUMMARY_FILE="${RUN_DIR}/selftest-summary.json" \
  LD_LIBRARY_PATH="${STRACE_LIB}:${LD_LIBRARY_PATH:-}" \
    "${PY}" "${ROOT}/scripts/selftest.py"
}

case "${1:-}" in
  up) up plain ;;
  up-strace) up strace ;;
  down) down ;;
  logs) tail -f "${LOG_DIR}"/*.log ;;
  selftest) selftest ;;
  reclaim) shift; reclaim "$@" ;;
  *) echo "用法: $0 up|up-strace|down|logs|selftest|reclaim [all|bench|demo]"
     exit 1 ;;
esac
