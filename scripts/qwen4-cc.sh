#!/bin/zsh
# qwen4-cc.sh — 用本地 Qwen4 启动 Claude Code
# 作用：把 CC 的上下文窗口对齐到服务端实际 n_ctx（读 /props，避免按 1M 估算后撞限报错）。
# 只连接已在运行的 llama-server（127.0.0.1:8080），不会另起服务。
# 默认权限：acceptEdits（auto 模式的分类器请求会和主请求抢单 slot，必然超时）
# 默认禁用 Task 子代理（非 auto 模式下子代理 handback 会被拒，报 SubagentHandback 错误）
# 用法：qwen4-cc.sh [claude 的参数]
# 环境变量（可选）：QWEN4_PORT（默认 8080）、QWEN4_ALIAS（默认 qwen4-35b-a3b-abliterated）、
#                   ANTHROPIC_BASE_URL（默认 http://127.0.0.1:$QWEN4_PORT）
set -u

SELF_DIR="${0:A:h}"
URL="${ANTHROPIC_BASE_URL:-http://127.0.0.1:${QWEN4_PORT:-8080}}"

if ! curl -fsS -m 2 "${URL%/}/health" >/dev/null 2>&1; then
  echo "本地 Qwen4 服务没在运行：$URL"
  echo "请先在另一个终端启动：$SELF_DIR/qwen4-start.sh（默认文本档）或 $SELF_DIR/qwen4-start.sh --vision（视觉档）"
  exit 1
fi

export ANTHROPIC_BASE_URL="$URL"
export ANTHROPIC_MODEL="${ANTHROPIC_MODEL:-${QWEN4_ALIAS:-qwen4-35b-a3b-abliterated}}"
export ANTHROPIC_SMALL_FAST_MODEL="${ANTHROPIC_SMALL_FAST_MODEL:-$ANTHROPIC_MODEL}"
# 直接读服务端 /props 的 n_ctx（启动时用什么上下文就是什么，无需再手动同步 QWEN4_CTX）
SRV_CTX=$(curl -fsS -m 2 "${URL%/}/props" 2>/dev/null | python3 -c "import sys,json; print(int((json.load(sys.stdin).get('default_generation_settings') or {}).get('n_ctx') or 0))" 2>/dev/null)
export CLAUDE_CODE_MAX_CONTEXT_TOKENS="${CLAUDE_CODE_MAX_CONTEXT_TOKENS:-${SRV_CTX:-${QWEN4_CTX:-98304}}}"
# Qwen4 的聊天模板不支持 tool_reference 内容块；关闭 CC 的 tool search / 延迟加载工具
export ENABLE_TOOL_SEARCH="${ENABLE_TOOL_SEARCH:-false}"
# 本地 llama-server 不校验 key；仅在完全没配置任何凭证时补一个占位，避免与已有配置冲突
if [ -z "${ANTHROPIC_API_KEY:-}" ] && [ -z "${ANTHROPIC_AUTH_TOKEN:-}" ]; then
  export ANTHROPIC_API_KEY="local"
fi

cc_args=(--permission-mode acceptEdits --disallowedTools Task)
for a in "$@"; do
  if [ "$a" = "--permission-mode" ]; then
    cc_args=(--disallowedTools Task)
  fi
done

exec claude "${cc_args[@]}" "$@"
