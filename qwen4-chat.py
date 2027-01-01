#!/usr/bin/env python3
"""qwen4-chat 入口：转发到 qwen4chat 包（真正代码在 qwen4chat/ 下）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from qwen4chat.app import main

if __name__ == "__main__":
    main()
