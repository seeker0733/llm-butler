#!/bin/zsh
# qwen4-start.sh — 启动本地 Qwen4-35B-A3B（llama-server）
# 面向用户的入口是 ~/tools/butler-srv-start（默认同时启动模型与私有接入层，自动生成凭证与二维码）；
# 本脚本仅负责模型进程，保留给排障与单独启停使用。
# 用法（在 终端 / ghostty / kitty 里运行）：
#   ~/tools/qwen4-start.sh              文本档（默认）：不加载视觉，省约 1GB 内存
#   ~/tools/qwen4-start.sh --vision     视觉档：加载 mmproj，多占约 0.9–1GB（32GB 机器仅 64K 稳定）
# 环境变量（都可选，默认值保持个人环境原样）：
#   QWEN4_CTX=98304                  改上下文长度（默认：文本档 98304，视觉档 65536）
#   QWEN4_LLAMA_DIR=~/tools/llama.cpp          llama.cpp 目录（其下有 llama-server）
#   QWEN4_MODEL=~/gguf/xxx.gguf                主模型文件
#   QWEN4_MMPROJ=~/gguf/mmproj-BF16.gguf       视觉投影文件（仅 --vision 用到）
#   QWEN4_ALIAS=qwen4-35b-a3b-abliterated      对外模型别名
#   QWEN4_HOST=127.0.0.1 / QWEN4_PORT=8080     监听地址与端口
#   QWEN4_LOG=~/tools/qwen4.log                服务日志
#   QWEN4_PIDFILE=~/tools/qwen4.pid            PID 文件
#   QWEN4_CMDFILE=~/tools/qwen4.cmd            启动参数记录（供 /args 查询）
#   QWEN4_CACHE_DIR=~/tools/qwen4-cache        磁盘 prompt 缓存（上限 2GB，明文，可随时删）
#   QWEN4_GATEWAY=1                          一并启动私有接入层（默认关闭，不影响本机 CLI）
#   QWEN4_GATEWAY_HOST / PORT                 接入层监听地址与端口（默认 127.0.0.1:8090）
#   QWEN4_GATEWAY_TOKEN / ADMIN               设备令牌与管理口令（监听非本机时必填）
# 切换档位：先 qwen4-stop.sh 再按需 start（mmproj 不支持热加载）
set -u

SELF_DIR="${0:A:h}"
LLAMA_DIR="${QWEN4_LLAMA_DIR:-$HOME/tools/llama.cpp}"
MODEL="${QWEN4_MODEL:-$HOME/gguf/Qwen4-35B-A3B-abliterated-UD-IQ4_XS-00001-of-00002.gguf}"
MMPROJ="${QWEN4_MMPROJ:-$HOME/gguf/mmproj-BF16.gguf}"
HOST="${QWEN4_HOST:-127.0.0.1}"
PORT="${QWEN4_PORT:-8080}"
LOG="${QWEN4_LOG:-$HOME/tools/qwen4.log}"
PIDFILE="${QWEN4_PIDFILE:-$HOME/tools/qwen4.pid}"
CMDFILE="${QWEN4_CMDFILE:-$HOME/tools/qwen4.cmd}"   # 记录本次启动参数（每行一个），供 qwen4-chat.py /args 查询
URL="http://$HOST:$PORT"
CACHE_DIR="${QWEN4_CACHE_DIR:-$HOME/tools/qwen4-cache}"   # 磁盘 prompt 缓存目录（上限 2GB，可随时删除）
ALIAS="${QWEN4_ALIAS:-qwen4-35b-a3b-abliterated}"

VISION=0                               # 默认文本档；--vision 切视觉档（--no-vision/--text 兼容保留）
for arg in "$@"; do
  case "$arg" in
    --vision) VISION=1 ;;
    --no-vision|--text) VISION=0 ;;
    -h|--help)
      echo "用法: $0 [--vision]"
      echo "  不带参数     文本档（默认，不加载视觉，省约 1GB 内存，默认 96K 上下文）"
      echo "  --vision     视觉档（加载 mmproj-BF16.gguf，多占约 0.9–1GB，默认 64K 上下文）"
      echo "  QWEN4_CTX=N  覆盖上下文长度（token）"
      exit 0 ;;
    \#*)
      # 粘贴命令时把行内注释也带进来了：忽略 # 及其后的内容
      break ;;
    *)
      echo "未知参数：$arg（可用：--vision）"
      exit 2 ;;
  esac
done

# 上下文长度：显式 QWEN4_CTX 优先；否则按档位取实测稳定值
if [ -n "${QWEN4_CTX:-}" ]; then
  CTX="$QWEN4_CTX"
elif [ "$VISION" = 1 ]; then
  CTX=65536       # 视觉档：实测 96K 会 Metal OOM，默认 64K
else
  CTX=98304       # 文本档：实测 96K 稳定
fi

if curl -fsS -m 2 "$URL/health" >/dev/null 2>&1; then
  cur=$(curl -s -m 2 "$URL/props" | python3 -c "import sys,json; print('视觉档' if (json.load(sys.stdin).get('modalities') or {}).get('vision') else '文本档')" 2>/dev/null)
  echo "Qwen4 已在运行：$URL（当前：${cur:-未知}）"
  if [ "$VISION" = 1 ] && [ "$cur" = "文本档" ]; then
    echo "提示：要切到视觉档，先运行 $SELF_DIR/qwen4-stop.sh 再执行 $SELF_DIR/qwen4-start.sh --vision"
  elif [ "$VISION" = 0 ] && [ "$cur" = "视觉档" ]; then
    echo "提示：当前是视觉档；要切到文本档，先运行 $SELF_DIR/qwen4-stop.sh 再执行 $SELF_DIR/qwen4-start.sh"
  fi
  exit 0
fi

if [ ! -x "$LLAMA_DIR/llama-server" ]; then
  echo "找不到 llama-server：$LLAMA_DIR/llama-server"
  exit 1
fi
if [ ! -f "$MODEL" ]; then
  echo "找不到模型文件：$MODEL"
  exit 1
fi
if [ "$VISION" = 1 ] && [ ! -f "$MMPROJ" ]; then
  echo "找不到视觉模块：$MMPROJ"
  echo "（不下载它也可以用文本档直接启动）"
  exit 1
fi

if [ "$VISION" = 1 ]; then
  echo "正在启动 Qwen4（视觉档：主干 20.5GB + mmproj 0.9GB，需约 40 秒）..."
else
  echo "正在启动 Qwen4（文本档：加载约 20.5GB，需约 40 秒）..."
fi

extra=()
if [ "$VISION" = 1 ]; then
  extra+=(--mmproj "$MMPROJ")
fi

mkdir -p "$CACHE_DIR"

nohup "$LLAMA_DIR/llama-server" \
  -m "$MODEL" \
  "${extra[@]}" \
  --alias "$ALIAS" \
  -ngl 999 -fa on --jinja -np 1 \
  -ot per_layer_token_embd=CPU \
  -c "$CTX" -ctk q8_0 -ctv q8_0 \
  --cache-ram 2048 \
  --cache-disk "$CACHE_DIR" \
  --cache-disk-max-size 2048 \
  --cache-disk-min-tokens 1024 \
  --temp 1.0 --top-p 0.95 --top-k 20 --min-p 0 \
  --no-reasoning-preserve \
  --host "$HOST" --port "$PORT" \
  >"$LOG" 2>&1 &
echo $! > "$PIDFILE"
{
  printf '%s\n' "$LLAMA_DIR/llama-server"
  printf '%s\n' -m "$MODEL"
  if [ "$VISION" = 1 ]; then printf '%s\n' --mmproj "$MMPROJ"; fi
  printf '%s\n' --alias "$ALIAS" \
    -ngl 999 -fa on --jinja -np 1 \
    -ot per_layer_token_embd=CPU \
    -c "$CTX" -ctk q8_0 -ctv q8_0 \
    --cache-ram 2048 \
    --cache-disk "$CACHE_DIR" \
    --cache-disk-max-size 2048 \
    --cache-disk-min-tokens 1024 \
    --temp 1.0 --top-p 0.95 --top-k 20 --min-p 0 \
    --no-reasoning-preserve \
    --host "$HOST" --port "$PORT"
} > "$CMDFILE"

for i in {1..150}; do
  if curl -fsS -m 2 "$URL/health" >/dev/null 2>&1; then
    echo "启动完成：$URL"
    if [ "$VISION" = 1 ]; then
      echo "模式：视觉档（vision=true）"
    else
      echo "模式：文本档（不加载视觉）"
    fi
    echo "上下文：$CTX tokens | 磁盘缓存：$CACHE_DIR（上限 2GB）"
    echo "日志：$LOG"
    if [ "${QWEN4_GATEWAY:-0}" = "1" ]; then
      GW_HOST="${QWEN4_GATEWAY_HOST:-127.0.0.1}"
      GW_PORT="${QWEN4_GATEWAY_PORT:-8090}"
      GW_LOG="${QWEN4_GATEWAY_LOG:-$HOME/tools/qwen4-gateway.log}"
      GW_PID="${QWEN4_GATEWAY_PIDFILE:-$HOME/tools/qwen4-gateway.pid}"
      QWEN4_GATEWAY_UPSTREAM="http://127.0.0.1:$PORT" \
        nohup python3 "$SELF_DIR/qwen4-gateway.py" serve >>"$GW_LOG" 2>&1 &
      echo $! > "$GW_PID"
      echo "接入层已启动：http://$GW_HOST:$GW_PORT（管理页 /admin，日志 $GW_LOG）"
    fi
    exit 0
  fi
  sleep 1
done

echo "启动超时（150 秒），最近日志："
tail -n 15 "$LOG"
exit 1
