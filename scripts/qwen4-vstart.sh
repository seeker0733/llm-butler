#!/bin/zsh
# qwen4-vstart.sh — 启动本地 Qwen4（视觉档：加载 mmproj-BF16.gguf）
# qwen4-start.sh 默认已是文本档；本脚本等价于 qwen4-start.sh --vision（兼容旧入口）
# 多占约 0.9–1GB 内存；纯文本场景直接用 qwen4-start.sh
set -u
SELF_DIR="${0:A:h}"
START="$SELF_DIR/qwen4-start.sh"
[ -x "$START" ] || START="$HOME/tools/qwen4-start.sh"
exec "$START" --vision "$@"
