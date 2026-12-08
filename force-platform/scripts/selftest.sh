#!/usr/bin/env bash
# Compose 自测入口：等 web 健康后跑 Python 端到端自测
set -euo pipefail
: "${BASE_URL:=http://web:8080}"
: "${SOCKET_DIR:=/var/run/force}"
export BASE_URL SOCKET_DIR

echo "等待看板 ${BASE_URL} 就绪…"
for _ in $(seq 1 60); do
  if curl -fsS "${BASE_URL}/healthz" >/dev/null 2>&1; then break; fi
  sleep 1
done

exec python3 scripts/selftest.py
