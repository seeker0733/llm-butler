#!/usr/bin/env python3
"""llm-butler 私有接入层入口：转发 + 令牌鉴权 + 通道控制 + 主机状态。"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from qwen4chat.gateway import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
