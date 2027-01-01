#!/bin/zsh
# qwen4-stop.sh — 停止本地 Qwen4（llama-server）
# 用法：qwen4-stop.sh
# 环境变量（可选）：QWEN4_PIDFILE（默认 ~/tools/qwen4.pid）、QWEN4_STOP_PATTERN（默认按模型名匹配进程）
set -u

PIDFILE="${QWEN4_PIDFILE:-$HOME/tools/qwen4.pid}"
PATTERN="${QWEN4_STOP_PATTERN:-llama-server.*Qwen4-35B-A3B-abliterated}"
GW_PIDFILE="${QWEN4_GATEWAY_PIDFILE:-$HOME/tools/qwen4-gateway.pid}"
SRV_PIDFILE="$HOME/.qwen4-chats/gateway.pid"

for gpf in "$SRV_PIDFILE" "$GW_PIDFILE"; do
  if [ -f "$gpf" ]; then
    gp=$(cat "$gpf" 2>/dev/null)
    if [ -n "$gp" ] && kill -0 "$gp" 2>/dev/null; then
      kill "$gp" 2>/dev/null
      echo "已停止接入层（PID: $gp）"
    fi
    rm -f "$gpf"
  fi
done

pids=()
if [ -f "$PIDFILE" ]; then
  p=$(cat "$PIDFILE" 2>/dev/null)
  if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then
    pids+=("$p")
  fi
fi
if [ ${#pids[@]} -eq 0 ]; then
  for p in $(pgrep -f "$PATTERN" 2>/dev/null); do
    pids+=("$p")
  done
fi

if [ ${#pids[@]} -eq 0 ]; then
  echo "Qwen4 未在运行"
  rm -f "$PIDFILE"
  exit 0
fi

echo "正在停止 Qwen4（PID: ${pids[@]}）..."
kill "${pids[@]}" 2>/dev/null

for i in {1..20}; do
  sleep 0.5
  if ! pgrep -f "$PATTERN" >/dev/null 2>&1; then
    echo "已停止"
    rm -f "$PIDFILE"
    exit 0
  fi
done

echo "进程未退出，强制结束"
pkill -9 -f "$PATTERN" 2>/dev/null
rm -f "$PIDFILE"
echo "已强制停止"
