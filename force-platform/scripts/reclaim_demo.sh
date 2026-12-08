#!/usr/bin/env bash
# 断连回收演示入口：本机联调或在 compose 的 reclaim-demo 容器内运行。
#
# 本机（先 scripts/local-run.sh up 起好看板+两表）：
#   scripts/reclaim_demo.sh all
#   METER=M-NEW scripts/reclaim_demo.sh demo
#   WINDOW=5 scripts/reclaim_demo.sh bench
#
# Docker Compose（见 docker-compose.yml 的 reclaim-demo profile 服务）：
#   docker compose --profile demo run --rm reclaim-demo
#
# 环境变量：
#   BASE_URL     看板地址（本机 http://127.0.0.1:8080；compose 内 http://web:8080）
#   SOCKET_DIR   仪表 socket 目录（本机 /tmp/force-rt/sockets；容器 /var/run/force）
#   METER        M-OLD | M-NEW（默认 M-OLD）
#   WINDOW       每轮上下文切换测量秒数（默认 5）
#   REPORT       JSON 报告路径（默认 ${RUN_DIR:-/tmp/force-rt}/reclaim-report.json）
#   PY           Python 解释器（默认 python3；演示脚本仅用标准库）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BASE_URL="${BASE_URL:-http://127.0.0.1:8080}"
SOCKET_DIR="${SOCKET_DIR:-/tmp/force-rt/sockets}"
METER="${METER:-M-OLD}"
WINDOW="${WINDOW:-5}"
RUN_DIR="${RUN_DIR:-/tmp/force-rt}"
REPORT="${REPORT:-${RUN_DIR}/reclaim-report.json}"
PY="${PY:-python3}"
MODE="${1:-all}"

mkdir -p "$(dirname "$REPORT")"

echo "== 断连回收演示 =="
echo "   BASE_URL=$BASE_URL  SOCKET_DIR=$SOCKET_DIR  METER=$METER"
echo "   WINDOW=${WINDOW}s  MODE=$MODE  REPORT=$REPORT"

exec "$PY" "${ROOT}/scripts/reclaim_demo.py" \
  --base-url "$BASE_URL" \
  --socket-dir "$SOCKET_DIR" \
  --meter "$METER" \
  --window "$WINDOW" \
  --mode "$MODE" \
  --report "$REPORT"
