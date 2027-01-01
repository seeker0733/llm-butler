"""终端样式、Markdown 轻量渲染、滚动区与底部状态栏、显示宽度计算。"""
import base64
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import textwrap
import time
import unicodedata
import urllib.error
import urllib.request
import zlib


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


PROMPT = "\033[1;36m❯\033[0m " if (sys.stdin.isatty() and sys.stdout.isatty()) else "❯ "


def _strip_ansi(s):
    return _ANSI_RE.sub("", s)


_TTY_OUT = sys.stdout.isatty() and sys.stdin.isatty()


def _c(code, s):
    return f"\033[{code}m{s}\033[0m" if _TTY_OUT else str(s)


def dim(s):
    return _c("2", s)


def ok_(s):
    return _c("1;32", "✓") + " " + s


def err_(s):
    return _c("1;31", "✗") + " " + s


def note(s):
    print(ok_(s))


def divider():
    if _TTY_OUT:
        cols = shutil.get_terminal_size((80, 24)).columns
        print("\033[2m" + "─" * min(cols, 60) + "\033[0m")


class _MdOut:
    """把回答里的 Markdown 轻量转成终端样式：`## 标题` 青色加粗、`**粗体**` 加粗。
    只影响显示，历史与导出仍保存原文。逐字符流式处理，可跨 chunk 的 `**` 与行首 `#`。"""

    def __init__(self, out):
        self.out = out
        self.bold = False
        self.head = False
        self.star = False
        self.tick = False
        self.at_start = True
        self.hashes = 0

    def _style(self):
        code = "\033[0m"
        if self.head:
            code += "\033[1;36m"
        elif self.bold:
            code += "\033[1m"
        self.out.write(code)

    def _emit(self, ch):
        if self.at_start:
            if ch == "#" and self.hashes < 6:
                self.hashes += 1
                return
            if self.hashes and ch == " ":
                self.head = True
                self.at_start = False
                self.hashes = 0
                self.out.write("\033[0m\033[1;36m")
                return
            if self.hashes:
                self.out.write("#" * self.hashes)
                self.hashes = 0
        if ch == "\n":
            self.out.write("\033[0m\n")
            self.bold = self.head = self.star = self.tick = False
            self.at_start = True
            return
        self.at_start = False
        if ch == "*":
            self.star = True
            return
        self.out.write(ch)

    def feed(self, s):
        for ch in s:
            if self.tick:
                if ch == "`":
                    self.tick = False
                    self._style()
                    continue
                self.out.write(ch)
                continue
            if ch == "`" and not self.head:
                self.tick = True
                self.at_start = False
                self.out.write("\033[0m\033[33m")
                continue
            if self.star:
                self.star = False
                if ch == "*":
                    self.bold = not self.bold
                    self._style()
                    continue
                self.out.write("*")
            self._emit(ch)

    def flush(self):
        if self.tick:
            self.tick = False
            self.out.write("\033[0m")
        if self.star:
            self.star = False
            self.out.write("*")
        if self.hashes:
            self.out.write("#" * self.hashes)
            self.hashes = 0
        if self.head or self.bold:
            self.out.write("\033[0m")
            self.head = self.bold = False


_SCREEN = {"active": False, "rows": 0, "cols": 0}


def _term_size():
    s = shutil.get_terminal_size((80, 24))
    return max(20, s.columns), max(6, s.lines)


def _rows():
    return _term_size()[1]


def _apply_scroll_region(rows):
    """建立滚动区 1..rows-1（最后一行留给状态栏），并保证光标留在区域内。

    DECSTBM 会把光标移到 (1,1)，所以用 DECSC/DECRC 包住以保持光标位置。但被恢复的位置
    可能正好在最后一行——滚动区之外：启动时 shell 提示符停在最后一行、或终端缩放后光标被
    重排到屏幕底部都会这样。光标在区域外时换行不会滚动（index 只在区域内滚动），输出会一直
    叠在最后一行，结束时又被状态栏清除擦掉。`CSI 1 A` + `CSI 1 B` 在区域内等价于原地不动，
    落在最后一行时则被夹回区域底行。最后清空状态栏行，避免残留旧内容。"""
    sys.stdout.write(
        f"\0337\033[r\033[1;{rows - 1}r\0338"
        "\033[1A\033[1B"
        f"\0337\033[{rows};1H\033[K\0338"
    )
    sys.stdout.flush()


def screen_setup():
    """TTY 下预留最后一行给状态栏（滚动区 1..rows-1）；非 TTY 或终端过小不启用。"""
    if _SCREEN["active"] or not (sys.stdout.isatty() and sys.stdin.isatty()):
        return False
    cols, rows = _term_size()
    if rows < 8:
        return False
    _apply_scroll_region(rows)
    _SCREEN.update(active=True, rows=rows, cols=cols)
    return True


def screen_sync():
    """终端尺寸变化后重建滚动区，保证状态栏仍在最后一行。"""
    if not _SCREEN["active"]:
        return False
    cols, rows = _term_size()
    if (cols, rows) == (_SCREEN["cols"], _SCREEN["rows"]):
        return False
    _apply_scroll_region(rows)
    _SCREEN.update(rows=rows, cols=cols)
    return True


def screen_teardown():
    """清除状态栏并恢复整屏滚动（光标保持在原处，不跳回左上角）。"""
    if not _SCREEN["active"]:
        return
    rows = _SCREEN["rows"]
    sys.stdout.write(f"\0337\033[{rows};1H\033[K\0338\0337\033[r\0338")
    sys.stdout.flush()
    _SCREEN["active"] = False


def show_status(n, tps):
    if not _SCREEN["active"]:
        return
    screen_sync()
    rows = _SCREEN["rows"]
    sys.stderr.write(f"\0337\033[{rows};1H\033[K  ⚡ {n} tok · {tps:.1f} tok/s\0338")
    sys.stderr.flush()


def clear_status():
    if not _SCREEN["active"]:
        return
    rows = _SCREEN["rows"]
    sys.stderr.write(f"\0337\033[{rows};1H\033[K\0338")
    sys.stderr.flush()


def _char_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _disp_width(s):
    return sum(_char_width(c) for c in s)
