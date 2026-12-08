#!/usr/bin/env bash
# 用 strace 找到“仍在供数的旧连接”。
#
# 原理：看板进程通过 AF_UNIX SOCK_STREAM 连仪表 socket。strace 抓到
# connect(...) 的目标路径与返回的 fd，再抓该 fd 上的 sendto/recvfrom
# 即可看到读数应答从哪条连接回来。把入口符号链接改指新机后：
#   * legacy 模式：进程不再发起新 connect，仍在旧 fd 上 recvfrom 旧机数据；
#   * fixed 模式：每次读数都有新 connect(... "entry.sock")，对端为新机。
#
# 用法: trace_connection.sh <web_pid> <seconds>
set -euo pipefail

WEB_PID="${1:?usage: trace_connection.sh <web_pid> <seconds>}"
SECONDS_TO_TRACE="${2:-8}"
OUT="${TRACE_OUT:-/tmp/strace-web.log}"
SOCKET_DIR="${SOCKET_DIR:-/var/run/force}"

if ! command -v strace >/dev/null 2>&1; then
  echo "strace 未安装（Docker 镜像内已装；本机请自行安装）" >&2
  exit 2
fi

echo "== strace attach PID=${WEB_PID}，持续 ${SECONDS_TO_TRACE}s =="
echo "== 日志: ${OUT}"

# -f 跟踪线程；-tt 微秒时间戳；-s 256 保留完整路径；-yy 打印 fd 对端
timeout "${SECONDS_TO_TRACE}" strace -f -tt -yy -s 256 \
  -e trace=connect,sendto,recvfrom,read,write \
  -p "${WEB_PID}" -o "${OUT}" 2>/tmp/strace-attach.err || true

echo
echo "== 1) 抓到的 Unix socket connect（看建连目标与 fd） =="
grep -E 'connect\([0-9]+, .*AF_UNIX' "${OUT}" | \
  sed -E 's/^([0-9]+\s+[0-9:.]+ )/  \1/' || echo "  （无 connect）"

echo
echo "== 2) entry.sock 解析链路（符号链接当前指向） =="
for f in "${SOCKET_DIR}/entry.sock"; do
  if [ -L "$f" ]; then
    echo "  $f -> $(readlink "$f")"
  fi
done

echo
echo "== 3) 各仪表 socket inode 对照 =="
for s in "${SOCKET_DIR}/meter-old.sock" "${SOCKET_DIR}/meter-new.sock"; do
  [ -S "$s" ] && echo "  $s inode=$(stat -c %i "$s")"
done

echo
echo "== 4) 含仪表读数应答（OK METER=）的 fd 活动 =="
grep -E 'recvfrom|read' "${OUT}" | grep -E 'METER|OK ' | head -20 || \
  echo "  （本窗口内没有读到应答，请在追踪期间发起 /api/read）"

echo
echo "判读方法：若改指 M-NEW 后这里仍只有指向 meter-old.sock 的旧 fd 在"
echo "recvfrom 回 M-OLD 数据、且没有新的 connect，即坐实旧连接仍在供数。"
