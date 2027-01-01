#!/usr/bin/env python3
"""qwen4-chat — 终端里和本地 llama-server 对话

功能：多轮 / 流式 / 思考开关、会话保存恢复、上下文监控与压缩、速度统计、
      多行粘贴、文件上下文、图片输入（路径或剪贴板，需视觉档）、工具/函数调用、
      系统提示预设、Markdown 导出、上下键历史（可选加密持久化）、查询启动参数、
      TTY 行编辑（输入 / 即时弹出并过滤命令菜单，Tab 补全，括号粘贴）。
零依赖（仅标准库）。用法：~/tools/qwen4-chat.py [--load 名字] [--no-think] [--preset 名字]
环境变量：QWEN4_URL / QWEN4_MODEL / QWEN4_CHAT_DIR（会话目录，默认 ~/.qwen4-chats）
          QWEN4_INPUT_HIST=1 时把上下键输入历史以 Q4C1 格式保存到 <会话目录>/.history
"""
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

BASE = os.environ.get("QWEN4_URL", "http://127.0.0.1:8080/v1")
MODEL = os.environ.get("QWEN4_MODEL", "qwen4-35b-a3b-abliterated")
CHAT_DIR = os.environ.get("QWEN4_CHAT_DIR") or os.path.join(os.path.expanduser("~"), ".qwen4-chats")

PRESETS = {
    "code": "你是资深软件工程师。回答用中文，先给结论再解释；代码完整可运行，注明关键假设。",
    "review": "你是严格的代码审查员。按严重程度（Critical/Important/Minor）列出问题，每条给出修复建议；没有问题时明确说没有。",
    "translate": "你是专业翻译。只输出译文，不解释、不添加前后缀；保持原文格式。",
    "explain": "你是技术讲师。用简洁中文解释概念，先一句话定义，再给一个具体例子。",
}

COMMANDS = ("new", "save", "load", "list", "system", "preset", "file", "img", "tools", "paste",
            "compact", "ctx", "args", "think", "model", "export", "undo", "retry", "help", "exit")

SUMMARY_PREFIX = "[此前对话摘要]\n"

# ---------- 图片输入（OpenAI 兼容 image_url data URI） ----------
IMAGE_EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
MAX_IMAGE_BYTES = 20 * 1024 * 1024   # 单张图片上限 20MB（base64 后约 27MB）
IMAGE_PART_TYPES = ("image_url", "input_image", "image")
IMAGE_TOKEN_EST = 2048               # 图片 token 无法在客户端精确计数，按每张保守估算

state = {
    "history": [],        # [{"role": "user"|"assistant", "content": str}]
    "summary": "",        # /compact 生成的历史摘要（拼进 system 层，不占 user/assistant 交替位）
    "system": "",         # 系统提示
    "thinking": True,
    "session": None,      # 当前会话名
    "model": MODEL,
    "n_ctx": 98304,
    "retry_content": None,  # 最近一条未成功写入历史的用户输入，供 /retry 重发
    "tools": True,          # 是否启用工具/函数调用（/tools on|off）
    "tool_allow": set(),    # 本会话内选择"总是允许"的工具名（不持久化）
}


# ---------- 基础工具 ----------

def base_root():
    b = BASE.rstrip("/")
    return b[:-3] if b.endswith("/v1") else b


def server_ctx():
    try:
        with urllib.request.urlopen(base_root() + "/props", timeout=2) as r:
            d = json.load(r)
        n = (d.get("default_generation_settings") or {}).get("n_ctx")
        return int(n) if n else 98304
    except Exception:
        return 98304


def server_alive():
    try:
        with urllib.request.urlopen(base_root() + "/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def vision_enabled():
    """/props 的 modalities.vision：True 开 / False 关 / None 查询失败。"""
    try:
        with urllib.request.urlopen(base_root() + "/props", timeout=2) as r:
            d = json.load(r)
        return bool((d.get("modalities") or {}).get("vision"))
    except Exception:
        return None


def content_text(content):
    """把消息 content（str 或 OpenAI 多模态 parts 列表）转成纯文本，供统计/导出/摘要使用。"""
    if isinstance(content, str):
        return content or ""
    if isinstance(content, list):
        out = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                out.append(part.get("text") or "")
            elif part.get("type") in IMAGE_PART_TYPES:
                out.append("[图片]")
        return "\n".join(out)
    return str(content or "")


def content_images(content):
    if not isinstance(content, list):
        return 0
    return sum(1 for p in content if isinstance(p, dict) and p.get("type") in IMAGE_PART_TYPES)


def est_tokens(text):
    """粗估 token：CJK 按 1 字 1 token，ASCII 按 4 字符 1 token；多模态 parts 逐项累加。"""
    if isinstance(text, list):
        total = 0.0
        for part in text:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                total += est_tokens(part.get("text") or "")
            elif part.get("type") in IMAGE_PART_TYPES:
                total += IMAGE_TOKEN_EST
        return int(total)
    return int(sum(1.0 if ord(c) > 127 else 0.25 for c in (text or "")))


def history_tokens():
    """估算当前已占用的上下文（含系统提示、摘要与每条消息的结构开销）。"""
    total = est_tokens(state["system"]) + est_tokens(state.get("summary") or "")
    if state["system"] or state.get("summary"):
        total += 8
    for m in state["history"]:
        total += est_tokens(m.get("content")) + 4
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            total += est_tokens(fn.get("name") or "") + est_tokens(fn.get("arguments") or "") + 8
    return total


# ---------- 终端样式（ANSI） ----------

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PROMPT = "\033[1;36m❯\033[0m " if (sys.stdin.isatty() and sys.stdout.isatty()) else "❯ "
ARG_COMMANDS = ("system", "preset", "file", "img", "save", "load", "export", "model", "tools")


def _strip_ansi(s):
    return _ANSI_RE.sub("", s)


# ---------- 输出美化（ANSI 颜色；非 TTY 自动退化为纯文本） ----------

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


# ---------- 终端屏幕与底部状态栏 ----------
# 状态栏固定画在终端最后一行。若只做“绝对定位 + 保存/恢复光标”，正文一旦写满屏幕触发滚动，
# 状态栏会被卷进正文，且恢复光标指向的行列已错位，导致回答文字被清行序列擦掉、错位成碎片。
# 因此 TTY 下用 DECSTBM 把滚动区限制在 1..rows-1，正文只在滚动区内滚动，最后一行专供状态栏。

_SCREEN = {"active": False, "rows": 0, "cols": 0}


def _term_size():
    s = shutil.get_terminal_size((80, 24))
    return max(20, s.columns), max(6, s.lines)


def _rows():
    return _term_size()[1]


def screen_setup():
    """TTY 下预留最后一行给状态栏（滚动区 1..rows-1）；非 TTY 或终端过小不启用。"""
    if _SCREEN["active"] or not (sys.stdout.isatty() and sys.stdin.isatty()):
        return False
    cols, rows = _term_size()
    if rows < 8:
        return False
    # DECSTBM 会把光标移到 (1,1)，必须用 DECSC/DECRC 包住以保持光标位置
    sys.stdout.write(f"\0337\033[1;{rows - 1}r\0338")
    sys.stdout.flush()
    _SCREEN.update(active=True, rows=rows, cols=cols)
    return True


def screen_sync():
    """终端尺寸变化后重建滚动区，保证状态栏仍在最后一行。"""
    if not _SCREEN["active"]:
        return False
    cols, rows = _term_size()
    if (cols, rows) == (_SCREEN["cols"], _SCREEN["rows"]):
        return False
    sys.stdout.write(f"\0337\033[r\033[1;{rows - 1}r\0338")
    sys.stdout.flush()
    _SCREEN.update(rows=rows, cols=cols)
    return True


def screen_teardown():
    """清除状态栏并恢复整屏滚动。"""
    if not _SCREEN["active"]:
        return
    rows = _SCREEN["rows"]
    sys.stdout.write(f"\0337\033[{rows};1H\033[K\0338\033[r")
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


# ---------- 输入行编辑（TTY 下自绘；输入 / 即时弹出命令菜单） ----------

INPUT_HISTORY = []          # 输入历史（最多 HISTORY_MAX 条）
HISTORY_MAX = 200

COMMAND_DESC = {
    "new": "新会话（清空历史与摘要）",
    "save": "保存当前会话",
    "load": "加载会话（不带名字则列出）",
    "list": "列出已保存的会话",
    "system": "查看 / 设置系统提示（clear 清除）",
    "preset": "应用系统提示预设（code/review/translate/explain）",
    "file": "把文件内容加入对话并提问",
    "img": "发送图片提问（无参数读取剪贴板）",
    "tools": "查看 / 开关工具调用",
    "paste": "多行粘贴输入（单独一行 .end 结束）",
    "compact": "把历史压缩成摘要",
    "ctx": "查看上下文用量与开关状态",
    "args": "查看服务端启动参数",
    "think": "开 / 关思考",
    "model": "查看 / 切换模型",
    "export": "导出会话为 Markdown",
    "undo": "撤销最近一轮",
    "retry": "重发上一条提问",
    "help": "显示帮助",
    "exit": "退出",
}


def _input_hist_enabled():
    return os.environ.get("QWEN4_INPUT_HIST", "").strip().lower() in ("1", "true", "yes", "on")


def _hist_path():
    return os.path.join(CHAT_DIR, ".history")


def _push_history(text):
    text = (text or "").replace("\r", "")
    if not text.strip():
        return
    if INPUT_HISTORY and INPUT_HISTORY[-1] == text:
        return
    INPUT_HISTORY.append(text)
    if len(INPUT_HISTORY) > HISTORY_MAX:
        del INPUT_HISTORY[:-HISTORY_MAX]


def load_input_history():
    """仅当 QWEN4_INPUT_HIST=1 时生效：把加密输入历史读入内存。"""
    if not _input_hist_enabled():
        return 0
    path = _hist_path()
    if not os.path.isfile(path):
        return 0
    try:
        with open(path, "rb") as f:
            blob = f.read()
        if not blob.strip():
            return 0
        raw = _deobfuscate(blob)
        if raw is None:
            raw = blob  # 兼容旧版明文输入历史，下次保存时自动转为加密格式
        text = raw.decode("utf-8", "replace")
        entries = None
        try:
            obj = json.loads(text)
            if isinstance(obj, list) and all(isinstance(x, str) for x in obj):
                entries = obj  # 新格式：JSON 数组，保留多行输入里的换行
        except Exception:
            entries = None
        if entries is None:
            entries = [ln for ln in text.splitlines() if ln.strip()]  # 旧格式：一行一条
        lines = [e for e in entries if e.strip()]
    except Exception:
        return 0
    INPUT_HISTORY[:] = lines[-HISTORY_MAX:]
    return len(INPUT_HISTORY)


def save_input_history():
    """仅当 QWEN4_INPUT_HIST=1 时生效：输入历史以 Q4C1 格式落盘（0600，原子写）。"""
    if not _input_hist_enabled() or not INPUT_HISTORY:
        return
    try:
        raw = json.dumps(INPUT_HISTORY[-HISTORY_MAX:], ensure_ascii=False).encode("utf-8")
        _write_private(_hist_path(), _obfuscate(raw))
    except Exception:
        pass


def _char_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _disp_width(s):
    return sum(_char_width(c) for c in s)


class _LineEditor:
    """TTY 行编辑器：支持 UTF-8、左右/Home/End/退格/Delete、上下键历史、Tab 补全、
    括号粘贴、多行输入（Shift/Alt/Ctrl+Enter 或行尾反斜杠续行）；
    输入 / 时在输入行下方实时显示并按前缀过滤命令菜单。"""

    def __init__(self, prompt):
        self.prompt = prompt
        self.prompt_w = _disp_width(_strip_ansi(prompt))
        self.fd = sys.stdin.fileno()
        self.out = sys.stdout
        self.buf = []
        self.cur = 0
        self.hist_idx = None
        self.draft = ""
        self.tab_menu = []
        self.menu_sel = -1
        self.menu_drawn = 0
        self.drawn_rows = 0   # 输入区上次渲染占用的逻辑行数
        self.cur_row = 0      # 光标在输入区内的行号（0 起）
        self._submit = False  # CSI u 形式回车：标记本回合提交
        self.old_term = None

    def _write(self, s):
        self.out.write(s)
        self.out.flush()

    def _enter(self):
        self.old_term = termios.tcgetattr(self.fd)
        new = termios.tcgetattr(self.fd)
        new[0] &= ~(termios.ICRNL | termios.INLCR | termios.IXON)  # 保留 \r 与 \n 的区别，放行 Ctrl+S/Q
        new[3] &= ~(termios.ICANON | termios.ECHO)
        new[6][termios.VMIN] = 1
        new[6][termios.VTIME] = 0
        termios.tcsetattr(self.fd, termios.TCSADRAIN, new)
        # 括号粘贴 + 启用 kitty 键盘协议（flag 1：区分 Esc / Ctrl+字母 / Shift+Enter 等歧义键）。
        # 支持该协议的终端（Ghostty、kitty、WezTerm、iTerm2、Warp 等）随后会把 Shift+Enter
        # 发成 CSI 13;2u；不支持的终端（如 Terminal.app）会忽略此序列，无副作用。
        self._write("\033[?2004h\033[>1u")

    def _leave(self):
        try:
            self._write("\033[<u\033[?2004l")
            if self.old_term is not None:
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old_term)
        except Exception:
            pass

    def _clear_menu(self):
        if self.menu_drawn:
            self._write("\r" + "".join("\033[1B\r\033[K" for _ in range(self.menu_drawn))
                        + f"\033[{self.menu_drawn}A\r")
            self.menu_drawn = 0

    def _cmd_candidates(self):
        """命令菜单可见时返回按前缀过滤后的命令名列表；否则返回空列表。"""
        if self.tab_menu:
            return []
        s = "".join(self.buf)
        if not s.startswith("/") or " " in s or "\n" in s:
            return []
        pref = s[1:]
        return [c for c in COMMANDS if c.startswith(pref)]

    def _menu_move(self, delta):
        n = len(self._cmd_candidates())
        if not n:
            return
        if self.menu_sel < 0:
            self.menu_sel = 0 if delta > 0 else n - 1
        else:
            self.menu_sel = (self.menu_sel + delta) % n

    def _menu_lines(self):
        if self.tab_menu:
            lines = ["  " + t for t in self.tab_menu[:15]]
            if len(self.tab_menu) > 15:
                lines.append(f"  …还有 {len(self.tab_menu) - 15} 项")
            return ["\033[2m" + ln + "\033[0m" for ln in lines]
        s = "".join(self.buf)
        if not s.startswith("/") or " " in s or "\n" in s:
            return []
        cands = self._cmd_candidates()
        if not cands:
            return ["\033[2m  （没有匹配的命令）\033[0m"]
        lines = []
        for i, c in enumerate(cands):
            if i == self.menu_sel:
                lines.append(f"\033[1;36m❯ /{c:<11}\033[0m \033[1m{COMMAND_DESC.get(c, '')}\033[0m")
            else:
                lines.append(f"\033[2m  /{c:<11} {COMMAND_DESC.get(c, '')}\033[0m")
        return lines

    def _render(self):
        self._clear_menu()
        size = shutil.get_terminal_size((80, 24))
        cols = max(20, size.columns)
        rows = max(6, size.lines)
        avail = max(8, cols - self.prompt_w - 1)
        text = "".join(self.buf)
        lines = text.split("\n")
        before = "".join(self.buf[:self.cur])
        cur_line = before.count("\n")
        cur_off = len(before) - (before.rfind("\n") + 1)
        cont = "\033[2m│\033[0m" + " " * max(0, self.prompt_w - 1)
        rendered = []
        cur_col = self.prompt_w
        for i, ln in enumerate(lines):
            prefix = self.prompt if i == 0 else cont
            if i == cur_line:
                bpart, apart = ln[:cur_off], ln[cur_off:]
                if _disp_width(bpart) > avail:
                    keep, w = [], 0
                    for ch in reversed(bpart):
                        cw = _char_width(ch)
                        if w + cw > avail - 1:
                            break
                        keep.append(ch)
                        w += cw
                    bdisp = "…" + "".join(reversed(keep))
                else:
                    bdisp = bpart
                remain = max(0, avail - _disp_width(bdisp))
                kept, w = [], 0
                for ch in apart:
                    cw = _char_width(ch)
                    if w + cw > remain:
                        break
                    kept.append(ch)
                    w += cw
                adisp = "".join(kept)
                cur_col = self.prompt_w + _disp_width(bdisp)
                rendered.append(prefix + bdisp + adisp)
            else:
                if _disp_width(ln) > avail:
                    keep, w = [], 0
                    for ch in ln:
                        cw = _char_width(ch)
                        if w + cw > avail - 1:
                            break
                        keep.append(ch)
                        w += cw
                    ln = "".join(keep) + "…"
                rendered.append(prefix + ln)
        total = len(rendered)
        old = max(self.drawn_rows, total)
        out = ["\r" + (f"\033[{self.cur_row}A" if self.cur_row else "")]
        for i in range(old):
            out.append("\033[K")
            if i < total:
                out.append(rendered[i])
            if i < old - 1:
                out.append("\r\n")
        up = (old - 1) - cur_line
        if up > 0:
            out.append(f"\033[{up}A")
        out.append("\r")
        if cur_col:
            out.append(f"\033[{cur_col}C")
        menu = self._menu_lines()
        if menu:
            menu = menu[:max(1, rows - 2)]
            out.append("\n" + "\n".join("\033[K" + m for m in menu))
            self.menu_drawn = len(menu)
            out.append(f"\033[{self.menu_drawn}A\r")
            if cur_col:
                out.append(f"\033[{cur_col}C")
        self.drawn_rows = total
        self.cur_row = cur_line
        self._write("".join(out))

    def _finish(self):
        self._clear_menu()
        if self.drawn_rows > 1 and self.cur_row < self.drawn_rows - 1:
            self._write(f"\033[{self.drawn_rows - 1 - self.cur_row}B\r")
        self._write("\n")
        self.drawn_rows = 0
        self.cur_row = 0

    def _read_byte(self, timeout=None):
        if timeout is not None:
            r, _, _ = select.select([self.fd], [], [], timeout)
            if not r:
                return None
        try:
            return os.read(self.fd, 1)
        except InterruptedError:
            return None

    def _read_escape(self):
        seq = b"\x1b"
        b = self._read_byte(0.05)
        if b is None:
            return seq
        seq += b
        if b == b"[":
            while len(seq) < 32:
                nb = self._read_byte(0.05)
                if nb is None:
                    break
                seq += nb
                if 0x40 <= nb[0] <= 0x7E:
                    break
        elif b == b"O":
            nb = self._read_byte(0.05)
            if nb:
                seq += nb
        return seq

    def _insert_text(self, text):
        self.tab_menu = []
        self.menu_sel = -1
        self.hist_idx = None
        for ch in text:
            self.buf.insert(self.cur, ch)
            self.cur += 1

    def _newline(self):
        self._insert_text("\n")

    @staticmethod
    def _csi_u(seq):
        """解析 kitty 键盘协议的 CSI u 序列：CSI code[:alt] ; mods[:event] ; text u。
        返回 (codepoint, modifiers)；modifiers 为 1 + 位掩码（shift=1, alt=2, ctrl=4, super=8…）。"""
        try:
            s = seq.decode("ascii")
        except UnicodeDecodeError:
            return None
        m = re.match(r"^\x1b\[(\d+)(?::[\d:]*)?(?:;(\d+)(?::\d+)?)?(?:;[\d:]*)?u$", s)
        if not m:
            return None
        return int(m.group(1)), int(m.group(2)) if m.group(2) else 1

    def _apply_control_byte(self, b):
        """处理控制字节：普通路径（termios ISIG 关闭前的原始字节）与 CSI u 映射共用。"""
        if b == b"\x03":
            raise KeyboardInterrupt
        if b == b"\x04":
            if not self.buf:
                self._finish()
                raise EOFError
            self._delete_at()
        elif b == b"\x01":
            self.cur = 0
            self.menu_sel = -1
        elif b == b"\x05":
            self.cur = len(self.buf)
            self.menu_sel = -1
        elif b == b"\x0a":
            self._newline()
        elif b == b"\x0d":
            self._submit = True
        elif b == b"\x09":
            self._tab()
        elif b == b"\x15":
            del self.buf[:self.cur]
            self.cur = 0
            self.hist_idx = None
            self.menu_sel = -1
        elif b == b"\x0b":
            del self.buf[self.cur:]
            self.hist_idx = None
            self.menu_sel = -1
        elif b == b"\x17":
            self._kill_word()
        elif b in (b"\x7f", b"\x08"):
            self._backspace()

    def _handle_paste(self):
        data = b""
        while not data.endswith(b"\x1b[201~") and len(data) < 200_000:
            nb = self._read_byte(0.5)
            if nb is None:
                break
            data += nb
        if data.endswith(b"\x1b[201~"):
            data = data[:-6]
        text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        self._insert_text(text)

    def _handle_escape(self, seq):
        if seq == b"\x1b":
            self.menu_sel = -1
            self.tab_menu = []
            return
        self.tab_menu = []
        if seq.startswith(b"\x1b[200~"):
            self._handle_paste()
            return
        if seq in (b"\x1b\r", b"\x1b\n"):
            self._newline()  # Alt/Option+Enter（未启用协议或终端映射为 ESC CR）
            return
        csi = self._csi_u(seq)
        if csi is not None:
            code, mods = csi
            base = mods - 1  # shift=1, alt=2, ctrl=4, super=8, hyper=16, meta=32
            if code == 13:
                if base == 0:
                    self._submit = True
                elif not (base & ~7):  # 仅 Shift/Alt/Ctrl 组合的 Enter = 换行
                    self._newline()
                return
            if code == 27 and base == 0:  # 单独的 Esc
                self.menu_sel = -1
                return
            if base & 4 and not (base & (2 | 8 | 16 | 32)) and code < 128:
                low = code & 0x1F  # Ctrl+字母 → 对应控制字节（Ctrl+C=0x03 等）
                if low:
                    self._apply_control_byte(bytes([low]))
                return
            if base & 2 and not (base & (4 | 8)) and code == 127:
                self._kill_word()  # Alt+Backspace
            return
        # xterm modifyOtherKeys 回车：\x1b[27;<mods>;13~
        try:
            s = seq.decode("ascii")
        except UnicodeDecodeError:
            s = ""
        m = re.match(r"^\x1b\[27;(\d+);13~$", s)
        if m:
            if int(m.group(1)) == 1:
                self._submit = True
            else:
                self._newline()
            return
        if seq in (b"\x1b[13;2~", b"\x1b[13;3~", b"\x1b[13;5~"):
            self._newline()
            return
        if seq in (b"\x1b[A", b"\x1bOA", b"\x1b[5~", b"\x1b[1;1A"):
            if self._cmd_candidates() and self.hist_idx is None:
                self._menu_move(-1)
            else:
                self._history_move(-1)
        elif seq in (b"\x1b[B", b"\x1bOB", b"\x1b[6~", b"\x1b[1;1B"):
            if self._cmd_candidates() and self.hist_idx is None:
                self._menu_move(1)
            else:
                self._history_move(1)
        elif seq in (b"\x1b[C", b"\x1bOC", b"\x1b[1;1C"):
            self.hist_idx = None
            self.cur = min(len(self.buf), self.cur + 1)
        elif seq in (b"\x1b[D", b"\x1bOD", b"\x1b[1;1D"):
            self.hist_idx = None
            self.cur = max(0, self.cur - 1)
        elif seq in (b"\x1b[H", b"\x1bOH", b"\x1b[1~", b"\x1b[7~", b"\x1b[1;1H"):
            self.cur = 0
        elif seq in (b"\x1b[F", b"\x1bOF", b"\x1b[4~", b"\x1b[8~", b"\x1b[1;1F"):
            self.cur = len(self.buf)
        elif seq in (b"\x1b[3~", b"\x1b[3;1~"):
            self._delete_at()

    def _history_move(self, delta):
        self.menu_sel = -1
        n = len(INPUT_HISTORY)
        if n == 0:
            return
        if self.hist_idx is None:
            if delta > 0:
                return
            self.draft = "".join(self.buf)
            self.hist_idx = n - 1
        else:
            idx = self.hist_idx + delta
            if idx < 0:
                idx = 0
            if idx >= n:
                self.hist_idx = None
                self.buf = list(self.draft)
                self.cur = len(self.buf)
                self.tab_menu = []
                return
            self.hist_idx = idx
        self.buf = list(INPUT_HISTORY[self.hist_idx])
        self.cur = len(self.buf)
        self.tab_menu = []

    def _delete_at(self):
        if self.cur < len(self.buf):
            del self.buf[self.cur]
        self.hist_idx = None
        self.menu_sel = -1

    def _backspace(self):
        if self.cur > 0:
            del self.buf[self.cur - 1]
            self.cur -= 1
        self.hist_idx = None
        self.menu_sel = -1

    def _kill_word(self):
        i = self.cur
        while i > 0 and self.buf[i - 1] == " ":
            i -= 1
        while i > 0 and self.buf[i - 1] != " ":
            i -= 1
        del self.buf[i:self.cur]
        self.cur = i
        self.hist_idx = None
        self.menu_sel = -1

    def _completions(self):
        s = "".join(self.buf)
        if not s.startswith("/") or "\n" in s:
            return []
        if " " not in s:
            pref = s[1:]
            return ["/" + c for c in COMMANDS if c.startswith(pref)]
        parts = s.split(" ")
        cmd = parts[0][1:]
        word = parts[-1]
        if cmd == "preset" and len(parts) == 2:
            return [k for k in PRESETS if k.startswith(word)]
        if cmd == "load" and len(parts) == 2:
            try:
                names = sorted(f[:-5] for f in os.listdir(CHAT_DIR) if f.endswith(".json"))
            except OSError:
                names = []
            return [n for n in names if n.startswith(word)]
        if cmd in ("file", "img") and len(parts) >= 2 and not word.startswith("-"):
            p = os.path.expanduser(word)
            d = os.path.dirname(p) or "."
            base = os.path.basename(p)
            try:
                names = sorted(os.listdir(d))
            except OSError:
                return []
            out = []
            for nm in names:
                if nm.startswith(base):
                    full = os.path.join(os.path.dirname(word), nm) if os.path.dirname(word) else nm
                    if os.path.isdir(os.path.join(d, nm)):
                        full += "/"
                    out.append(full)
            return out
        return []

    def _tab(self):
        self.menu_sel = -1
        cands = self._completions()
        if not cands:
            return
        s = "".join(self.buf)
        word = s.split(" ")[-1] if " " in s else s
        pref = os.path.commonprefix(cands)
        if len(pref) > len(word):
            head = s[:len(s) - len(word)]
            self.buf = list(head + pref)
            self.cur = len(self.buf)
        if len(cands) == 1:
            c = cands[0]
            if " " not in s:
                self.buf = list(c + " ")
            else:
                head = s[:len(s) - len(word)]
                self.buf = list(head + c + " ")
            self.cur = len(self.buf)
            self.tab_menu = []
        else:
            self.tab_menu = cands
        self.hist_idx = None

    @staticmethod
    def _utf8_len(b):
        x = b[0]
        if x >= 0xF0:
            return 4
        if x >= 0xE0:
            return 3
        if x >= 0xC0:
            return 2
        return 1

    def _enter_pressed(self):
        """处理回车：菜单有选中项则执行/填入参数；行尾单个反斜杠则续行；
        否则结束编辑并返回整段文本（可能含换行）。返回 None 表示继续编辑。"""
        if self.menu_sel >= 0:
            cands = self._cmd_candidates()
            if cands and self.menu_sel < len(cands):
                cmd = cands[self.menu_sel]
                if cmd in ARG_COMMANDS:
                    # 需要参数的命令：填进输入行并留出空格，等用户补参数后再回车
                    self.buf = list("/" + cmd + " ")
                    self.cur = len(self.buf)
                    self.menu_sel = -1
                    self._render()
                    return None
                self._finish()
                return "/" + cmd
        s = "".join(self.buf)
        if s.endswith("\\") and self.cur == len(self.buf):
            del self.buf[-1]
            self.cur = len(self.buf)
            self._insert_text("\n")  # 行尾反斜杠 + 回车 = 续行（任何终端通用）
            self._render()
            return None
        self._finish()
        return s

    def read(self):
        self._enter()
        try:
            self._write("\n")
            self._render()
            while True:
                b = os.read(self.fd, 1)
                if not b:
                    self._finish()
                    raise EOFError
                if b == b"\x1b":
                    self._handle_escape(self._read_escape())
                    if self._submit:
                        self._submit = False
                        text = self._enter_pressed()
                        if text is not None:
                            return text
                        continue
                    self._render()
                    continue
                if b == b"\r":
                    text = self._enter_pressed()
                    if text is not None:
                        return text
                    continue
                if b == b"\n":
                    self._newline()  # Ctrl+J，或终端把 Shift+Enter 映射为 \n
                    self._render()
                    continue
                if b in (b"\x7f", b"\x08"):
                    self._backspace()
                elif b == b"\x04":
                    if not self.buf:
                        self._finish()
                        raise EOFError
                    self._delete_at()
                elif b == b"\x01":
                    self.cur = 0
                    self.menu_sel = -1
                elif b == b"\x05":
                    self.cur = len(self.buf)
                    self.menu_sel = -1
                elif b == b"\x15":
                    del self.buf[:self.cur]
                    self.cur = 0
                    self.hist_idx = None
                    self.menu_sel = -1
                elif b == b"\x0b":
                    del self.buf[self.cur:]
                    self.hist_idx = None
                    self.menu_sel = -1
                elif b == b"\x17":
                    self._kill_word()
                elif b == b"\t":
                    self._tab()
                elif b < b" ":
                    pass
                else:
                    n = self._utf8_len(b)
                    data = b
                    while len(data) < n:
                        nb = os.read(self.fd, 1)
                        if not nb:
                            break
                        data += nb
                    ch = data.decode("utf-8", "replace")
                    self.tab_menu = []
                    self.menu_sel = -1
                    self.hist_idx = None
                    for c in ch:
                        self.buf.insert(self.cur, c)
                        self.cur += 1
                self._render()
        except KeyboardInterrupt:
            self._finish()
            raise
        finally:
            self._leave()


def read_line(prompt="❯ "):
    """读取一行输入：TTY 下用自绘行编辑器（输入 / 弹出命令菜单）；非 TTY 退回 input()。"""
    if sys.stdin.isatty() and sys.stdout.isatty():
        try:
            ed = _LineEditor(prompt)
        except Exception:
            return input("\n" + _strip_ansi(prompt))
        return ed.read()
    return input("\n" + _strip_ansi(prompt))


# ---------- 流式请求 ----------

def _http_error_text(e):
    """把 HTTP 错误体压成一行可读信息，并对上下文超限给出提示。"""
    msg = ""
    try:
        body = e.read().decode("utf-8", "replace")
        try:
            d = json.loads(body)
            err = d.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or ""
            else:
                msg = err or d.get("message") or ""
        except Exception:
            msg = body
    except Exception:
        pass
    msg = " ".join(str(msg).split())[:300]
    return f"HTTP {e.code} {msg}".strip()


def _decorate_error(msg):
    """给服务端错误补充可操作的提示（显存不足 / 上下文超限）。"""
    low = (msg or "").lower()
    if "compute error" in low or "out of memory" in low or "insufficient memory" in low:
        return (f"{msg}（服务端计算后端已进入错误状态，通常需重启服务："
                "~/tools/qwen4-stop.sh && ~/tools/qwen4-start.sh；"
                "若为显存/内存不足，可降低上下文，如 QWEN4_CTX=32768，"
                "或限制每张图片 token：LLAMA_ARG_IMAGE_MAX_TOKENS=1024）")
    if "context" in low and ("exceed" in low or "available" in low or "too long" in low or "limit" in low):
        return f"{msg}（上下文超限：先 /compact 或 /new）"
    return msg


def stream(messages, thinking, status=True, quiet=False, tools=False):
    """流式请求；quiet=True 时不向终端输出任何内容（供 /compact 使用）；
    tools=True 时在请求里附带工具定义，并解析流式 delta.tool_calls。"""
    body = {
        "model": state["model"],
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if not thinking:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if tools:
        body["tools"] = tool_schemas()
    req = urllib.request.Request(
        BASE.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer local"},
    )
    content, reasoning = [], []
    tool_calls_acc = {}
    finish_reason = None
    usage = timings = None
    gen = 0
    t0 = time.monotonic()
    last_status = t0
    aborted = False
    error = None
    in_think = False
    show = not quiet
    tty = show and sys.stdout.isatty()
    md = _MdOut(sys.stdout) if tty else None
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    d = json.loads(payload)
                except Exception:
                    continue
                if d.get("usage"):
                    usage = d["usage"]
                if d.get("timings"):
                    timings = d["timings"]
                if d.get("error"):
                    err = d["error"]
                    if isinstance(err, dict):
                        error = f"服务端错误：{err.get('message') or json.dumps(err, ensure_ascii=False)}"
                    else:
                        error = f"服务端错误：{err}"
                    break
                choices = d.get("choices") or []
                if choices:
                    if choices[0].get("finish_reason"):
                        finish_reason = choices[0]["finish_reason"]
                    delta = choices[0].get("delta") or {}
                else:
                    delta = {}
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = tool_calls_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    nm = fn.get("name")
                    if nm and nm != slot["name"]:
                        slot["name"] += nm
                    if fn.get("arguments"):
                        slot["arguments"] += fn["arguments"]
                rc = delta.get("reasoning_content")
                cc = delta.get("content")
                if rc:
                    reasoning.append(rc)
                    gen += 1
                    if show:
                        if not in_think:
                            if tty:
                                sys.stdout.write("\033[2m")
                            in_think = True
                        sys.stdout.write(rc)
                        sys.stdout.flush()
                if cc:
                    content.append(cc)
                    gen += 1
                    if show:
                        if in_think:
                            # 思考结束进入正文：换行分隔，避免与思考内容粘在同一行
                            sys.stdout.write("\033[0m\n" if tty else "\n")
                            in_think = False
                        if md:
                            md.feed(cc)
                        else:
                            sys.stdout.write(cc)
                        sys.stdout.flush()
                now = time.monotonic()
                if status and tty and now - last_status >= 0.5:
                    show_status(gen, gen / max(now - t0, 1e-6))
                    last_status = now
    except KeyboardInterrupt:
        aborted = True
    except urllib.error.HTTPError as e:
        error = _http_error_text(e)
    except urllib.error.URLError as e:
        error = f"无法连接服务 {base_root()}：{e.reason}（先运行 ~/tools/qwen4-start.sh）"
    except (TimeoutError, OSError) as e:
        error = f"请求失败：{e}"
    finally:
        if show:
            if in_think:
                if tty:
                    sys.stdout.write("\033[0m")
                in_think = False
            if md:
                md.flush()
            if status and tty:
                clear_status()
            if content or reasoning:
                sys.stdout.write("\n")
            sys.stdout.flush()
    total_s = time.monotonic() - t0
    if error:
        error = _decorate_error(error)
    tool_calls = []
    for idx in sorted(tool_calls_acc):
        tc = tool_calls_acc[idx]
        if not tc["name"]:
            continue
        if not tc["id"]:
            tc["id"] = f"call_{int(time.time() * 1000) % 100000000}_{idx}"
        tool_calls.append({"id": tc["id"], "name": tc["name"], "arguments": tc["arguments"] or "{}"})
    info = {"aborted": aborted, "total_s": total_s, "gen_n": gen, "error": error,
            "finish_reason": finish_reason, "tool_calls": tool_calls}
    if usage:
        info["prompt_tokens"] = usage.get("prompt_tokens")
        info["completion_tokens"] = usage.get("completion_tokens")
    if timings:
        info["prompt_n"] = timings.get("prompt_n")
        info["prompt_ms"] = timings.get("prompt_ms")
        info["prefill_tps"] = timings.get("prompt_per_second")
        info["gen_n"] = timings.get("predicted_n") or gen
        info["decode_ms"] = timings.get("predicted_ms")
        info["decode_tps"] = timings.get("predicted_per_second")
    return "".join(content), "".join(reasoning), info


def print_stats(info):
    parts = []
    if info.get("prompt_n") and info.get("prompt_ms"):
        parts.append(f"prefill {info['prompt_n']:,} tok / {info['prompt_ms']/1000:.1f}s "
                     f"({info.get('prefill_tps') or 0:.1f} tok/s)")
    elif info.get("prompt_tokens"):
        parts.append(f"输入 {info['prompt_tokens']:,} tok")
    if info.get("gen_n"):
        if info.get("decode_ms"):
            parts.append(f"decode {info['gen_n']:,} tok / {info['decode_ms']/1000:.1f}s "
                         f"({info.get('decode_tps') or 0:.1f} tok/s)")
        else:
            parts.append(f"输出 {info['gen_n']:,} tok")
    parts.append(f"总 {info['total_s']:.1f}s")
    if info.get("aborted"):
        parts.append("已中断")
    line = "  " + " · ".join(parts)
    print(f"\033[2m{line}\033[0m" if sys.stdout.isatty() else line)


# ---------- 会话存储（非明文：zlib + 固定 key XOR + base64，防君子不防小人） ----------

_MAGIC = b"Q4C1:"
_XOR_KEY = b"qwen4-local-chat-v1"


def _xor_bytes(data, key):
    """与重复 key 做 XOR；用大整数异或走 C 实现，比逐字节 Python 循环快一个量级。"""
    if not data:
        return b""
    n = len(data)
    k = (key * (n // len(key) + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


def _obfuscate(raw):
    return _MAGIC + base64.b64encode(_xor_bytes(zlib.compress(raw, 6), _XOR_KEY))


def _deobfuscate(blob):
    if not blob.startswith(_MAGIC):
        return None
    try:
        data = base64.b64decode(blob[len(_MAGIC):].strip())
        return zlib.decompress(_xor_bytes(data, _XOR_KEY))
    except Exception:
        return None


def _read_session_file(path):
    with open(path, "rb") as f:
        blob = f.read()
    raw = _deobfuscate(blob)
    if raw is None:
        raw = blob          # 兼容旧版明文 JSON
    return json.loads(raw.decode("utf-8"))


def _safe_name(name):
    name = re.sub(r"[^\w.\-]+", "_", (name or "").strip())[:60]
    return name or "session"


def session_path(name):
    return os.path.join(CHAT_DIR, _safe_name(name) + ".json")


def _write_private(path, data):
    """原子写入且创建即 0600：先写临时文件再 os.replace，避免中断留下半个文件。"""
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_session(name=None):
    name = name or state["session"] or "last"
    data = {
        "name": name,
        "model": state["model"],
        "system": state["system"],
        "summary": state.get("summary", ""),
        "thinking": state["thinking"],
        "tools": state.get("tools", True),
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "messages": state["history"],
    }
    path = session_path(name)
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    _write_private(path, _obfuscate(raw))
    state["session"] = name
    return path


def load_session(name):
    path = session_path(name)
    if not os.path.exists(path):
        print(f"找不到会话：{path}")
        return
    try:
        d = _read_session_file(path)
    except Exception as e:
        print(f"读取失败：{e}")
        return
    history = d.get("messages", [])
    summary = d.get("summary", "")
    # 兼容旧版：摘要曾以第一条 user 消息的形式存进 history
    if history and history[0].get("role") == "user" and \
            str(history[0].get("content", "")).startswith(SUMMARY_PREFIX):
        old = history[0]["content"][len(SUMMARY_PREFIX):].strip()
        if not summary:
            summary = old
        history = history[1:]
    state["history"] = history
    state["summary"] = summary
    state["system"] = d.get("system", "")
    state["thinking"] = d.get("thinking", True)
    state["model"] = d.get("model", state["model"])
    state["session"] = d.get("name", name)
    state["tools"] = d.get("tools", True)
    state["tool_allow"] = set()
    state["retry_content"] = None
    extra = "，含历史摘要" if summary else ""
    print(f"已加载会话「{state['session']}」：{len(state['history'])} 条消息{extra}")


def list_sessions():
    os.makedirs(CHAT_DIR, exist_ok=True)
    files = sorted(f for f in os.listdir(CHAT_DIR) if f.endswith(".json"))
    if not files:
        print("(还没有保存的会话)")
        return
    for fn in files:
        try:
            d = _read_session_file(os.path.join(CHAT_DIR, fn))
            print(f"  {fn[:-5]:<24} {len(d.get('messages', [])):>3} 条  {d.get('updated', '')}")
        except Exception:
            print(f"  {fn[:-5]}  (读取失败)")


def export_md(name=None, path=None):
    name = name or state["session"] or "last"
    path = path or os.path.join(CHAT_DIR, _safe_name(name) + ".md")
    lines = [
        f"# 会话 {name}",
        "",
        f"- 模型：{state['model']}",
        f"- 导出时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    if state["system"]:
        lines += ["", "## 系统提示", "", state["system"]]
    if state.get("summary"):
        lines += ["", "## 此前对话摘要", "", state["summary"]]
    for m in state["history"]:
        role = m.get("role")
        if role == "tool":
            title = f"## 工具结果 {m.get('name') or ''}".rstrip()
            body = content_text(m.get("content"))
        elif role == "assistant":
            title = "## Qwen4"
            body = content_text(m.get("content"))
            tcs = m.get("tool_calls") or []
            if tcs:
                calls = []
                for tc in tcs:
                    fn = tc.get("function") or {}
                    calls.append(f"- 调用 `{fn.get('name', '?')}`：`{fn.get('arguments', '')}`")
                body = (body + "\n\n" if body.strip() else "") + "工具调用：\n" + "\n".join(calls)
        else:
            title = "## 你"
            body = content_text(m.get("content"))
        lines += ["", title, "", body]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"已导出（明文 Markdown）：{path}")


# ---------- 对话逻辑 ----------

def build_messages():
    sys_parts = []
    if state["system"]:
        sys_parts.append(state["system"])
    if state.get("summary"):
        sys_parts.append(SUMMARY_PREFIX + state["summary"])
    msgs = [{"role": "system", "content": "\n\n".join(sys_parts)}] if sys_parts else []
    msgs.extend(state["history"])
    return msgs


def _truncate_to_tokens(text, budget):
    """按 est_tokens 口径保留不超过 budget 的最长前缀，返回 (前缀, 是否截断)。"""
    acc = 0.0
    for i, ch in enumerate(text):
        acc += 1.0 if ord(ch) > 127 else 0.25
        if acc > budget:
            return text[:i], True
    return text, False


def read_file_block(path, token_budget=None):
    p = os.path.expanduser(path)
    if not os.path.isfile(p):
        return f"[文件不存在: {path}]"
    try:
        with open(p, "rb") as f:
            raw = f.read(800_000)
    except Exception as e:
        return f"[读取失败: {e}]"
    if b"\x00" in raw[:8192]:
        return f"[跳过二进制文件: {p}]"
    text = raw.decode("utf-8", "replace")[:200_000]
    note = ""
    if token_budget is not None:
        cut, truncated = _truncate_to_tokens(text, max(200, int(token_budget)))
        if truncated:
            note = f"\n…（已截断：原 {len(text):,} 字符，为适配上下文仅保留前 {len(cut):,} 字符）"
            text = cut
    return f"[文件: {p}]\n```\n{text}\n```{note}"


def _content_blank(content):
    return not content_text(content).strip() and content_images(content) == 0


def is_image_path(path):
    return os.path.splitext(path or "")[1].lower() in IMAGE_EXT_MIME


def _load_image_part(path):
    """读取图片并转成 OpenAI 兼容的 image_url data URI part；失败返回 (None, 原因)。"""
    p = os.path.expanduser(path)
    ext = os.path.splitext(p)[1].lower()
    mime = IMAGE_EXT_MIME.get(ext)
    if not mime:
        return None, f"不支持的图片格式：{path}（支持 png/jpg/jpeg/webp/gif/bmp）"
    if not os.path.isfile(p):
        return None, f"文件不存在：{path}"
    try:
        size = os.path.getsize(p)
        if size > MAX_IMAGE_BYTES:
            return None, f"图片过大：{path}（{size / 1048576:.1f}MB，上限 {MAX_IMAGE_BYTES // 1048576}MB）"
        with open(p, "rb") as f:
            raw = f.read()
    except Exception as e:
        return None, f"读取失败：{path}：{e}"
    if not raw:
        return None, f"空文件：{path}"
    return {"type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"}}, None


def _image_part_from_bytes(raw, mime="image/png"):
    return {"type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"}}


def _clipboard_via_tools():
    """非 macOS 或已安装 pngpaste 时优先走命令行工具；返回 (bytes, ext) 或 None。"""
    candidates = [
        (["pngpaste", "-"], "png"),
        (["wl-paste", "--no-newline", "--type", "image/png"], "png"),
        (["xclip", "-selection", "clipboard", "-t", "image/png", "-o"], "png"),
    ]
    for cmd, ext in candidates:
        if not shutil.which(cmd[0]):
            continue
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=3)
        except Exception:
            continue
        if r.returncode == 0 and r.stdout:
            return r.stdout, ext
    return None


def _clipboard_via_osascript():
    """macOS：用 AppleScript 读取剪贴板里的 PNGf/TIFF/JPEG 数据（«data XXXX<hex>»）。"""
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return None
    for cls, ext in (("PNGf", "png"), ("TIFF", "tiff"), ("JPEG", "jpg")):
        try:
            r = subprocess.run(["osascript", "-e", f"get the clipboard as «class {cls}»"],
                               capture_output=True, text=True, timeout=3)
        except Exception:
            continue
        if r.returncode != 0:
            continue
        m = re.search(r"«data [A-Za-z0-9]{4}([0-9A-Fa-f]+)»", r.stdout or "")
        if not m:
            continue
        try:
            raw = bytes.fromhex(m.group(1))
        except ValueError:
            continue
        if raw:
            return raw, ext
    return None


def _convert_image_to_png(raw, ext):
    """把 TIFF/JPEG 转成 PNG（macOS 用 sips）；失败则原样返回。"""
    if ext == "png":
        return raw
    tmpdir = tempfile.mkdtemp(prefix="qwen4-clip-")
    try:
        src = os.path.join(tmpdir, f"clip.{ext}")
        dst = os.path.join(tmpdir, "clip.png")
        with open(src, "wb") as f:
            f.write(raw)
        sips = shutil.which("sips")
        if sips:
            subprocess.run([sips, "-s", "format", "png", src, "--out", dst],
                           capture_output=True, timeout=5)
            if os.path.isfile(dst) and os.path.getsize(dst) > 0:
                with open(dst, "rb") as f:
                    return f.read()
    except Exception:
        pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return raw


def read_clipboard_image():
    """读取剪贴板图片，返回 (png_bytes, 扩展名)；失败抛 RuntimeError。"""
    res = _clipboard_via_tools() or _clipboard_via_osascript()
    if res is None:
        raise RuntimeError("剪贴板里没有图片（支持 PNG/TIFF/JPEG），或本机缺少 pngpaste/osascript；"
                           "也可以先存成文件再用 /img <路径>")
    raw, ext = res
    raw = _convert_image_to_png(raw, ext)
    return raw, "png"


def send_images(paths=None, question="", clipboard=False):
    """发送图片 + 文本问题；clipboard=True 时读取剪贴板图片。"""
    if vision_enabled() is False:
        print("当前服务为文本档（未加载视觉模块），无法处理图片。\n"
              "切换视觉档：~/tools/qwen4-stop.sh && ~/tools/qwen4-start.sh（默认加载 mmproj）")
        return
    parts = []
    if clipboard:
        try:
            raw, ext = read_clipboard_image()
        except RuntimeError as e:
            print(f"[图片不可用] {e}")
            return
        if len(raw) > MAX_IMAGE_BYTES:
            print(f"[图片不可用] 剪贴板图片过大（{len(raw) / 1048576:.1f}MB，上限 {MAX_IMAGE_BYTES // 1048576}MB）")
            return
        parts.append(_image_part_from_bytes(raw, f"image/{ext}"))
    for p in (paths or []):
        part, err = _load_image_part(p)
        if err:
            print(f"[图片不可用] {err}")
            return
        parts.append(part)
    if not parts:
        print("[图片不可用] 没有可用图片")
        return
    n_img = len(parts)
    q = (question or "").strip() or ("请描述这张图片。" if n_img == 1 else "请描述这些图片。")
    parts.append({"type": "text", "text": q})
    _dispatch(parts)


CLIP_TOKENS = ("--clip", "-c", "--paste", "@clip")


def _parse_img_args(arg):
    """解析 /img 参数：返回 (paths, question, clipboard, error)。
    无参数或首参数为 --clip/-c/--paste/@clip 时表示读取剪贴板图片。"""
    try:
        toks = shlex.split(arg or "")
    except ValueError:
        toks = (arg or "").split()
    if not toks:
        return [], "", True, None
    if toks[0] in CLIP_TOKENS:
        return [], " ".join(toks[1:]), True, None
    paths, rest = [], []
    for t in toks:
        if not rest and is_image_path(t):
            paths.append(t)
        else:
            rest.append(t)
    if not paths:
        return None, None, False, ("未识别到图片路径（支持 png/jpg/jpeg/webp/gif/bmp；"
                                   "路径含空格请加引号；读剪贴板用 /img 或 /img --clip）")
    return paths, " ".join(rest), False, None


# ---------- 工具调用（OpenAI 兼容 tools / tool_calls） ----------

MAX_TOOL_ROUNDS = 8          # 单轮对话里最多自动调用工具的轮数，超过后强制模型给出文本回答
MAX_TOOL_OUTPUT = 8000       # 回传给模型的单条工具结果最大字符数
MAX_TOOL_FILE_CHARS = 40000  # 单次 read_file / fetch_url 最多返回字符数


def _as_int(v, default, lo=None, hi=None):
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def _as_bool(v):
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _tool_read_file(path, start_line=1, end_line=None, max_chars=20000):
    p = os.path.expanduser(str(path or ""))
    if not p:
        return "[错误] path 不能为空"
    if os.path.isdir(p):
        return f"[错误] 这是目录不是文件：{p}（可用 list_dir）"
    if not os.path.exists(p):
        return f"[错误] 文件不存在：{path}"
    try:
        size = os.path.getsize(p)
        with open(p, "rb") as f:
            raw = f.read(2 * 1024 * 1024)
    except Exception as e:
        return f"[错误] 读取失败：{e}"
    if b"\x00" in raw[:8192]:
        return f"[错误] 二进制文件，拒绝读取：{p}（{size} 字节）"
    lines = raw.decode("utf-8", "replace").splitlines()
    total = len(lines)
    if total == 0:
        return f"[文件 {p}｜空文件]"
    s = _as_int(start_line, 1, 1, total)
    e = _as_int(end_line, total, 1, total) if end_line is not None else total
    if e < s:
        s, e = e, s
    max_chars = _as_int(max_chars, 20000, 500, MAX_TOOL_FILE_CHARS)
    body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
    note = ""
    if len(body) > max_chars:
        body = body[:max_chars]
        note = f"\n…（输出已截断到 {max_chars} 字符；可用 start_line/end_line 分段读取）"
    return f"[文件 {p}｜第 {s}-{e} 行 / 共 {total} 行｜{size} 字节]\n{body}{note}"


def _tool_list_dir(path=".", show_hidden=False):
    p = os.path.expanduser(str(path or "."))
    if not os.path.isdir(p):
        return f"[错误] 目录不存在：{path}"
    hidden = _as_bool(show_hidden)
    rows = []
    try:
        with os.scandir(p) as it:
            for ent in it:
                if not hidden and ent.name.startswith("."):
                    continue
                try:
                    if ent.is_dir():
                        rows.append((0, ent.name + "/", ""))
                    else:
                        rows.append((1, ent.name, f"{ent.stat().st_size} B"))
                except OSError:
                    continue
    except Exception as e:
        return f"[错误] 无法列出目录：{e}"
    rows.sort(key=lambda r: (r[0], r[1].lower()))
    out = [f"[目录 {p}｜{len(rows)} 项]"]
    for _, name, size in rows[:300]:
        out.append(f"{name}  {size}".rstrip())
    if len(rows) > 300:
        out.append(f"…（仅显示前 300 项，共 {len(rows)} 项）")
    return "\n".join(out)


def _tool_search_text(query, path=".", max_results=50, regex=False, case_sensitive=False):
    q = str(query or "")
    if not q.strip():
        return "[错误] query 不能为空"
    base = os.path.expanduser(str(path or "."))
    if not os.path.exists(base):
        return f"[错误] 路径不存在：{path}"
    flags = 0 if _as_bool(case_sensitive) else re.IGNORECASE
    try:
        pat = re.compile(q if _as_bool(regex) else re.escape(q), flags)
    except re.error as e:
        return f"[错误] 正则表达式无效：{e}"
    limit = _as_int(max_results, 50, 1, 200)
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv",
                 ".mypy_cache", ".pytest_cache", "qwen4-cache"}
    files = []
    if os.path.isfile(base):
        files = [base]
    elif os.path.isdir(base):
        scanned = 0
        for root, dirs, names in os.walk(base):
            dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".")]
            for nm in names:
                files.append(os.path.join(root, nm))
                scanned += 1
                if scanned >= 20000:
                    break
            if scanned >= 20000:
                break
    hits = []
    for fp in files:
        if len(hits) >= limit:
            break
        try:
            if os.path.getsize(fp) > 2 * 1024 * 1024:
                continue
            with open(fp, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        for i, ln in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
            if pat.search(ln):
                hits.append(f"{fp}:{i}: {ln.strip()[:200]}")
                if len(hits) >= limit:
                    break
    if not hits:
        return f"[未找到匹配] query={q!r} path={base}"
    return f"[匹配 {len(hits)} 条（最多 {limit} 条）]\n" + "\n".join(hits)


def _tool_fetch_url(url, max_chars=20000):
    u = str(url or "").strip()
    if not re.match(r"^https?://", u, re.I):
        return "[错误] 只支持 http/https 链接"
    req = urllib.request.Request(u, headers={"User-Agent": "qwen4-chat/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            ctype = r.headers.get("Content-Type", "") or ""
            raw = r.read(2 * 1024 * 1024)
    except Exception as e:
        return f"[错误] 请求失败：{e}"
    low = ctype.lower()
    if "text" not in low and "json" not in low and "xml" not in low and b"\x00" in raw[:4096]:
        return f"[错误] 非文本响应：{ctype or '未知类型'}（{len(raw)} 字节）"
    text = re.sub(r"\r\n?", "\n", raw.decode("utf-8", "replace"))
    max_chars = _as_int(max_chars, 20000, 500, MAX_TOOL_FILE_CHARS)
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n…（已截断，原 {len(text)} 字符）"
    return f"[GET {u}｜{ctype or '未知类型'}]\n{text}"


def _tool_write_file(path, content):
    p = os.path.expanduser(str(path or ""))
    if not p:
        return "[错误] path 不能为空"
    if os.path.isdir(p):
        return f"[错误] 目标是目录：{p}"
    data = str(content).encode("utf-8")
    existed = os.path.exists(p)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    except Exception as e:
        return f"[错误] 写入失败：{e}"
    return f"[已{'覆盖' if existed else '写入'}文件] {p}（{len(data)} 字节）"


def _tool_run_command(command, timeout=30):
    cmd = str(command or "").strip()
    if not cmd:
        return "[错误] command 不能为空"
    t = _as_int(timeout, 30, 1, 120)
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=t)
    except subprocess.TimeoutExpired:
        return f"[命令超时 {t}s，已终止]"
    except Exception as e:
        return f"[错误] 执行失败：{e}"
    out = r.stdout or ""
    if r.stderr:
        out += ("\n[stderr]\n" if out else "[stderr]\n") + r.stderr
    out = out.strip()
    if len(out) > MAX_TOOL_OUTPUT:
        out = out[:MAX_TOOL_OUTPUT] + f"\n…（输出已截断，原 {len(out)} 字符）"
    return f"[退出码 {r.returncode}]\n{out}" if out else f"[退出码 {r.returncode}]（无输出）"


TOOLS = {
    "read_file": {
        "confirm": False, "run": _tool_read_file,
        "label": "读取文本文件（返回带行号内容，可指定起止行）",
        "schema": {"type": "function", "function": {
            "name": "read_file",
            "description": "读取本地文本文件内容，返回带行号的文本；二进制文件会被拒绝。适合查看代码、配置、日志。",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "文件路径（支持 ~ 开头）"},
                "start_line": {"type": "integer", "description": "起始行号，从 1 开始（可选）"},
                "end_line": {"type": "integer", "description": "结束行号，含该行（可选）"},
                "max_chars": {"type": "integer", "description": "最多返回字符数，默认 20000，上限 40000"},
            }, "required": ["path"]}}},
    },
    "list_dir": {
        "confirm": False, "run": _tool_list_dir,
        "label": "列出目录内容",
        "schema": {"type": "function", "function": {
            "name": "list_dir",
            "description": "列出指定目录下的文件和子目录（目录名以 / 结尾）。",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "目录路径，默认当前目录 ."},
                "show_hidden": {"type": "boolean", "description": "是否显示以 . 开头的隐藏项，默认 false"},
            }, "required": []}}},
    },
    "search_text": {
        "confirm": False, "run": _tool_search_text,
        "label": "在目录中搜索文本（子串或正则）",
        "schema": {"type": "function", "function": {
            "name": "search_text",
            "description": "在目录（或单个文件）中逐行搜索文本，返回 文件:行号: 内容。自动跳过二进制文件和常见缓存目录。",
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string", "description": "要搜索的文本；regex=true 时按正则解释"},
                "path": {"type": "string", "description": "搜索根目录或文件，默认当前目录 ."},
                "max_results": {"type": "integer", "description": "最多返回条数，默认 50，上限 200"},
                "regex": {"type": "boolean", "description": "是否按正则表达式匹配，默认 false（按字面子串）"},
                "case_sensitive": {"type": "boolean", "description": "是否区分大小写，默认 false"},
            }, "required": ["query"]}}},
    },
    "fetch_url": {
        "confirm": False, "run": _tool_fetch_url,
        "label": "抓取网页或接口文本（http/https）",
        "schema": {"type": "function", "function": {
            "name": "fetch_url",
            "description": "用 HTTP GET 抓取一个 http/https 链接的文本内容（HTML/JSON/纯文本），超过长度会截断。",
            "parameters": {"type": "object", "properties": {
                "url": {"type": "string", "description": "要抓取的 http/https 链接"},
                "max_chars": {"type": "integer", "description": "最多返回字符数，默认 20000，上限 40000"},
            }, "required": ["url"]}}},
    },
    "write_file": {
        "confirm": True, "run": _tool_write_file,
        "label": "写入或覆盖文件（执行前需确认）",
        "schema": {"type": "function", "function": {
            "name": "write_file",
            "description": "把文本内容写入本地文件（不存在则创建，存在则覆盖；父目录不存在会自动创建）。执行前会请求用户确认。",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "目标文件路径"},
                "content": {"type": "string", "description": "要写入的完整文本内容"},
            }, "required": ["path", "content"]}}},
    },
    "run_command": {
        "confirm": True, "run": _tool_run_command,
        "label": "执行 shell 命令（执行前需确认）",
        "schema": {"type": "function", "function": {
            "name": "run_command",
            "description": "在本机执行一条 shell 命令并返回退出码、标准输出和标准错误。执行前会请求用户确认。",
            "parameters": {"type": "object", "properties": {
                "command": {"type": "string", "description": "要执行的 shell 命令"},
                "timeout": {"type": "integer", "description": "超时秒数，默认 30，上限 120"},
            }, "required": ["command"]}}},
    },
}


def tool_schemas():
    return [t["schema"] for t in TOOLS.values()]


def _brief(text, n=120):
    s = " ".join(str(text).split())
    return s if len(s) <= n else s[:n] + "…"


def _brief_args(args, n=160):
    try:
        s = json.dumps(args, ensure_ascii=False)
    except Exception:
        s = str(args)
    return _brief(s, n)


def _confirm_tool(name, args):
    """写文件 / 执行命令前的确认；a = 本会话内总是允许该工具。非交互环境默认拒绝。"""
    if name in (state.get("tool_allow") or set()):
        return True
    if not sys.stdin.isatty():
        print("\033[2m    (非交互环境，写操作/命令执行默认拒绝)\033[0m")
        return False
    if name == "run_command":
        detail = f"执行命令：{args.get('command', '')}"
    elif name == "write_file":
        content = str(args.get("content", ""))
        detail = (f"写入文件：{args.get('path', '')}（{len(content.encode('utf-8'))} 字节）\n"
                  f"    预览：{_brief(content, 100)}")
    else:
        detail = _brief_args(args)
    try:
        ans = input(f"    允许 {name}？\n    {detail}\n    [y/N/a=本会话总是允许] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if ans in ("a", "always"):
        state.setdefault("tool_allow", set()).add(name)
        return True
    return ans in ("y", "yes")


def run_tool_call(tc):
    """执行一次模型请求的工具调用，返回给模型的文本结果。"""
    name = tc.get("name") or ""
    raw_args = tc.get("arguments") or "{}"
    try:
        args = json.loads(raw_args) if raw_args.strip() else {}
        if not isinstance(args, dict):
            raise ValueError("参数必须是 JSON 对象")
    except Exception as e:
        print(f"\033[2m  ⚠ 工具 {name} 参数解析失败：{e}\033[0m")
        return f"[工具参数错误] arguments 不是合法 JSON 对象：{e}；原始参数：{str(raw_args)[:200]}"
    spec = TOOLS.get(name)
    if not spec:
        print(f"\033[2m  ⚠ 未知工具：{name}\033[0m")
        return f"[未知工具] {name}；可用工具：{', '.join(TOOLS)}"
    print(f"  \033[36m→\033[0m \033[2m{name} {_brief_args(args, 200)}\033[0m")
    if spec.get("confirm") and not _confirm_tool(name, args):
        print("\033[2m    (已拒绝)\033[0m")
        return "[用户拒绝执行该工具调用，请改用其他方式或说明无法执行]"
    try:
        result = spec["run"](**args)
    except KeyboardInterrupt:
        print("\n\033[2m    (工具执行被中断)\033[0m")
        state["_tool_interrupted"] = True
        result = "[用户中断了该工具的执行]"
    except TypeError as e:
        result = f"[工具参数错误] {e}；请按工具定义传参"
    except Exception as e:
        result = f"[工具执行失败] {type(e).__name__}: {e}"
    if not isinstance(result, str):
        result = str(result)
    if len(result) > MAX_TOOL_OUTPUT * 2:
        result = result[:MAX_TOOL_OUTPUT * 2] + "\n…（结果过长已截断）"
    print(f"  \033[36m←\033[0m \033[2m{_brief(result, 100)}\033[0m")
    return result


def send(text, files=None):
    if files:
        question = text or "请阅读以上文件。"
        # 给文件内容设总预算：上下文的一半，扣除已有历史与问题本身
        remaining = int(state["n_ctx"] * 0.5) - history_tokens() - est_tokens(question)
        per = max(500, remaining // len(files))
        blocks = [read_file_block(p, per) for p in files]
        blocks.append(question)
        content = "\n\n".join(blocks)
    else:
        content = text
    if not content or _content_blank(content):
        return
    _dispatch(content)


def _dispatch(content):
    start_len = len(state["history"])
    used = est_tokens(content) + history_tokens()
    n = state["n_ctx"]
    if n and used > n * 0.85:
        print(f"提示：预计 {used:,} tokens / {n:,}（{used / n * 100:.0f}%），接近上限；建议先 /compact 或 /new。")
    state["history"].append({"role": "user", "content": content})
    total_s = 0.0
    rounds = 0
    while True:
        allow_tools = bool(state.get("tools", True)) and rounds < MAX_TOOL_ROUNDS
        if rounds == 0:
            divider()
        content_out, _reasoning, info = stream(build_messages(), state["thinking"], tools=allow_tools)
        total_s += info.get("total_s") or 0.0
        if info.get("error"):
            del state["history"][start_len:]
            state["retry_content"] = content
            err = info["error"] or ""
            hint = "输入已保留；重启服务后可用 /retry 重发" if "重启服务" in err else "可用 /retry 重发"
            print(err_(f"请求失败：{err}（{hint}）"))
            return
        tool_calls = info.get("tool_calls") or []
        if info.get("aborted") and tool_calls:
            tool_calls = []  # 工具参数生成到一半被中断：不执行不完整的调用
        if tool_calls and allow_tools:
            rounds += 1
            state["history"].append({
                "role": "assistant",
                "content": content_out or "",
                "tool_calls": [{"id": tc["id"], "type": "function",
                                "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                               for tc in tool_calls],
            })
            interrupted = False
            for tc in tool_calls:
                if interrupted:
                    result = "[前一个工具被用户中断，未执行]"
                else:
                    result = run_tool_call(tc)
                    if state.pop("_tool_interrupted", False):
                        interrupted = True
                state["history"].append({"role": "tool", "tool_call_id": tc["id"],
                                         "name": tc["name"], "content": result})
            if interrupted:
                state["history"].append({"role": "assistant", "content": "…[回复被中断]"})
                state["retry_content"] = None
                print_stats({"total_s": total_s, "gen_n": 0, "aborted": True})
                save_session(state["session"] or "last")
                return
            continue
        if tool_calls and not allow_tools:
            # 工具被关闭或已达轮数上限：不再执行，直接收尾
            msg = content_out.strip() or f"（工具调用已达上限 {MAX_TOOL_ROUNDS} 轮，已停止）"
            state["history"].append({"role": "assistant", "content": msg})
            state["retry_content"] = None
            info = dict(info)
            info["total_s"] = total_s
            print_stats(info)
            save_session(state["session"] or "last")
            return
        if content_out.strip():
            if info.get("aborted"):
                content_out += "\n…[回复被中断]"
            state["history"].append({"role": "assistant", "content": content_out})
            state["retry_content"] = None
            info = dict(info)
            info["total_s"] = total_s
            print_stats(info)
            save_session(state["session"] or "last")
        else:
            del state["history"][start_len:]
            state["retry_content"] = content
            print(dim("\n已中断或请求失败（输入未写入历史，可用 /retry 重发）"))
        return


def _build_transcript(items, cap):
    out = []
    for who, text in items:
        if len(text) > cap:
            text = text[:cap] + "…（截断）"
        out.append(f"{who}: {text}")
    return "\n\n".join(out)


def _transcript_entry(m):
    role = m.get("role")
    if role == "tool":
        return ("工具结果", content_text(m.get("content")))
    text = content_text(m.get("content"))
    tcs = m.get("tool_calls") or []
    if tcs:
        parts = []
        for tc in tcs:
            fn = tc.get("function") or {}
            parts.append(f"{fn.get('name', '?')}({_brief(fn.get('arguments', ''), 200)})")
        text = ((text + "\n") if text.strip() else "") + "[调用工具] " + "; ".join(parts)
    return ("用户" if role == "user" else "助手", text)


def compact():
    if len(state["history"]) < 2:
        print(dim("(历史太短，无需压缩)"))
        return
    n_msgs = len(state["history"])
    items = [_transcript_entry(m) for m in state["history"]]
    head = ("已有摘要：\n" + state["summary"] + "\n\n") if state.get("summary") else ""
    instr = ("请把以下对话压缩成简洁摘要，保留关键事实、决定、待办和未解决的问题，"
             "用中文分条列出，不要遗漏重要结论：\n\n")
    budget = max(2000, int(state["n_ctx"] * 0.7))
    cap = 4000
    while True:
        transcript = head + _build_transcript(items, cap)
        if est_tokens(instr + transcript) <= budget or cap <= 200:
            break
        cap = max(200, cap * 3 // 4)
    # 仍超预算：丢最旧的消息，保最新的
    while items and est_tokens(instr + head + _build_transcript(items, cap)) > budget:
        items.pop(0)
    prompt = instr + head + _build_transcript(items, cap)
    print(dim(f"(正在压缩历史：{n_msgs} 条 → 摘要…)"))
    summary, _, info = stream([{"role": "user", "content": prompt}], False, status=False, quiet=True)
    if info.get("error"):
        print(err_(f"压缩失败：{info['error']}，历史未变"))
        return
    if info.get("aborted"):
        print(dim("(压缩已中断，历史未变)"))
        return
    if not summary.strip():
        print(dim("(压缩失败，历史未变)"))
        return
    state["summary"] = summary.strip()
    state["history"] = []
    state["retry_content"] = None
    note(f"已压缩为摘要（{len(state['summary'])} 字，原 {n_msgs} 条消息已归档进摘要）")
    save_session(state["session"] or "last")


def do_undo():
    removed = 0
    while state["history"] and state["history"][-1]["role"] != "user":
        state["history"].pop()
        removed += 1
    if state["history"]:
        state["history"].pop()
        removed += 1
    state["retry_content"] = None
    if not removed:
        print(dim("(没有可撤销的消息)"))
        return
    note(f"已撤销 {removed} 条消息，剩余 {len(state['history'])} 条")
    save_session(state["session"] or "last")


def do_retry():
    content = state.pop("retry_content", None)
    if content is None:
        if state["history"] and state["history"][-1]["role"] == "user":
            content = state["history"].pop()["content"]
        elif len(state["history"]) >= 2 and state["history"][-1]["role"] == "assistant" \
                and state["history"][-2]["role"] == "user":
            state["history"].pop()
            content = state["history"].pop()["content"]
    if content is None:
        print(dim("(没有可重试的消息)"))
        return
    print(dim("(重试上一条…)"))
    _dispatch(content)


def cmd_ctx():
    used = history_tokens()
    n = state["n_ctx"]
    pct = used / n * 100 if n else 0
    v = vision_enabled()
    vtxt = "开" if v else ("关" if v is False else "未知")
    imgs = sum(content_images(m["content"]) for m in state["history"])
    color = "1;32" if pct < 60 else ("1;33" if pct < 85 else "1;31")
    fill = min(10, int(pct // 10))
    bar = "█" * fill + "░" * (10 - fill)
    print(f"上下文：{_c(color, bar)} {pct:.1f}% · 约 {used:,} / {n:,} tokens · 剩余约 {max(n - used, 0):,}")
    print(f"消息数：{len(state['history'])} · 历史摘要：{'有' if state.get('summary') else '无'} · "
          f"系统提示：{'有' if state['system'] else '无'} · "
          f"思考：{'开' if state['thinking'] else '关'} · 视觉：{vtxt} · "
          f"工具：{'开' if state.get('tools', True) else '关'} · 模型：{state['model']}")
    if imgs:
        print(f"图片：{imgs} 张（按每张 {IMAGE_TOKEN_EST:,} tokens 估算，实际以服务端 usage 为准）")
    if pct >= 80:
        print("提示：接近上限，建议 /compact 压缩历史或 /new 开新会话。")


ARG_DESC = {
    "-m": "模型文件", "--model": "模型文件",
    "--alias": "模型别名",
    "-c": "上下文长度", "--ctx-size": "上下文长度",
    "-ngl": "GPU 层数", "--n-gpu-layers": "GPU 层数",
    "-fa": "Flash Attention", "--flash-attn": "Flash Attention",
    "-np": "并行槽位", "--parallel": "并行槽位",
    "-ot": "张量卸载规则", "--override-tensor": "张量卸载规则",
    "-ctk": "K 缓存类型", "--cache-type-k": "K 缓存类型",
    "-ctv": "V 缓存类型", "--cache-type-v": "V 缓存类型",
    "--cache-ram": "内存 prompt 缓存上限(MB)",
    "--cache-disk": "磁盘 prompt 缓存目录",
    "--cache-disk-max-size": "磁盘缓存上限(MB)",
    "--cache-disk-min-tokens": "磁盘缓存最小 token",
    "--temp": "温度", "--top-p": "top-p", "--top-k": "top-k", "--min-p": "min-p",
    "--no-reasoning-preserve": "不保留思考内容",
    "--jinja": "使用 Jinja 模板",
    "--host": "监听地址", "--port": "端口",
    "-t": "线程数", "--threads": "线程数",
    "-b": "批大小", "--batch-size": "批大小",
    "-ub": "微批大小", "--ubatch-size": "微批大小",
    "--mmproj": "视觉投影文件", "--no-mmproj": "禁用视觉投影",
    "--no-mmproj-offload": "视觉投影不卸载到 GPU",
    "-s": "随机种子", "--seed": "随机种子",
    "--repeat-penalty": "重复惩罚", "--presence-penalty": "存在惩罚",
    "--frequency-penalty": "频率惩罚", "--repeat-last-n": "重复惩罚窗口",
    "-n": "最大生成 token", "--n-predict": "最大生成 token",
    "--reasoning-budget": "思考预算",
    "--log-file": "日志文件", "--log-verbosity": "日志级别",
}


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _server_cmdline():
    """返回 (pid, argv)：优先读 qwen4.pid + qwen4.cmd（启动脚本记录），失效时用 ps/pgrep 兜底。"""
    pidfile = os.path.expanduser("~/tools/qwen4.pid")
    cmdfile = os.path.expanduser("~/tools/qwen4.cmd")
    pid = None
    try:
        with open(pidfile) as f:
            pid = int(f.read().strip())
    except Exception:
        pass
    if pid and _pid_alive(pid) and os.path.isfile(cmdfile):
        try:
            with open(cmdfile) as f:
                argv = [ln.strip() for ln in f if ln.strip()]
            if argv:
                return pid, argv
        except Exception:
            pass
    pids = []
    if pid and _pid_alive(pid):
        pids.append(pid)
    try:
        out = subprocess.run(["pgrep", "-f", "llama-server"], capture_output=True, text=True, timeout=2).stdout
        pids += [int(x) for x in out.split() if x.isdigit()]
    except Exception:
        pass
    seen = set()
    for p in pids:
        if p in seen:
            continue
        seen.add(p)
        try:
            r = subprocess.run(["ps", "-p", str(p), "-o", "args="], capture_output=True, text=True, timeout=2)
            cmd = r.stdout.strip()
        except Exception:
            continue
        if not cmd:
            continue
        argv = cmd.split()
        if "llama-server" in os.path.basename(argv[0]) or any("llama-server" in a for a in argv[:2]):
            return p, argv
    return None, None


def cmd_args():
    props = None
    try:
        with urllib.request.urlopen(base_root() + "/props", timeout=2) as r:
            props = json.load(r)
    except Exception:
        pass
    pid, argv = _server_cmdline()
    if props is None and not argv:
        print(f"服务未运行：{base_root()} 无响应，也找不到 llama-server 进程。")
        return
    if props is not None:
        g = props.get("default_generation_settings") or {}
        mod = props.get("modalities") or {}
        vision = "开" if mod.get("vision") else "关"
        print(f"服务：运行中" + (f" · PID {pid}" if pid else "") +
              (f" · 构建 {props.get('build_info')}" if props.get("build_info") else ""))
        print(f"模型：{props.get('model_alias', '-')}" +
              (f" · {props.get('model_ftype')}" if props.get("model_ftype") else ""))
        if props.get("model_path"):
            print(f"文件：{props['model_path']}")
        print(f"上下文：{g.get('n_ctx', state['n_ctx']):,} · 槽位：{props.get('total_slots', '-')} · 视觉：{vision}")
    else:
        print(f"服务：/props 无响应，仅显示进程命令行" + (f" · PID {pid}" if pid else ""))
    if argv:
        print("启动命令：")
        for ln in textwrap.wrap(" ".join(argv), width=max(60, shutil.get_terminal_size((80, 24)).columns - 2),
                                break_long_words=True, break_on_hyphens=False):
            print("  " + ln)
        print("关键参数：")
        i = 1
        while i < len(argv):
            tok = argv[i]
            if not tok.startswith("-"):
                i += 1
                continue
            if "=" in tok:
                flag, val = tok.split("=", 1)
            else:
                flag = tok
                if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                    val = argv[i + 1]
                    i += 1
                else:
                    val = "开"
            desc = ARG_DESC.get(flag)
            if desc:
                print(f"  {desc} {flag}: {val}")
            i += 1


def cmd_help():
    print("""用法：qwen4-chat.py [--load 名字] [--preset 名字] [--no-think] [--no-tools] [--system 文本] [--model 名字]

命令：
  /new [名字]        新会话（清空历史与摘要）
  /save [名字]       保存当前会话到 ~/.qwen4-chats/<名字>.json（Q4C1 非明文格式）
  /load [名字]       加载会话（不带名字则列出）
  /list              列出已保存的会话
  /system [文本]     查看 / 设置系统提示（/system clear 清除）
  /preset [名字]     应用系统提示预设：code / review / translate / explain
  /file <路径> [问题] 把文件内容加入对话并提问（路径含空格用引号；按上下文自动截断）
  /img [路径…] [问题] 发送图片提问（需视觉档）；不带参数或 --clip 读取剪贴板图片
  /tools [on|off]    查看 / 开关工具调用（read_file、list_dir、search_text、fetch_url、write_file、run_command）
  /paste             多行粘贴输入，单独一行 .end 结束并发送
  /compact           把当前历史压缩成摘要（摘要进 system 层，省上下文）
  /undo              撤销最近一轮（用户提问 + 助手回复）
  /retry             重发上一条提问（请求失败或中断后也可用）
  /ctx               查看上下文用量（估算）与开关状态
  /args              查看服务端启动参数（PID、启动命令、关键参数、模型信息）
  /think             开 / 关思考
  /model [名字]      查看 / 切换模型
  /export [路径]     导出当前会话为 Markdown（明文）
  /help              显示本帮助
  /exit              退出（当前会话自动保存为 last 或已命名会话）
交互：输入 / 即时弹出命令菜单（继续输入按前缀过滤，↑↓ 选择菜单项，回车执行/填入参数）；
      Tab 补全命令/预设/会话名/路径；Ctrl+C 中断当前回复（不退出）；Ctrl+D 退出；
      上下键翻历史输入（菜单未打开时）；支持括号粘贴多行。
多行输入：Enter 提交；Shift+Enter / Alt(Option)+Enter / Ctrl+J 换行。行编辑器启动时自动启用
      kitty 键盘协议（flag 1），Ghostty/kitty/WezTerm/iTerm2/Warp 等会把 Shift+Enter 报为独立序列；
      不支持该协议的终端（如 Terminal.app）可用 Ctrl+J、Option+Enter 或行尾 \\ + Enter 续行。
工具：模型可自动调用 read_file / list_dir / search_text / fetch_url（免确认）与
      write_file / run_command（执行前需 y 确认，a 为本会话总是允许）；/tools off 可关闭。
环境变量：QWEN4_URL / QWEN4_MODEL / QWEN4_CHAT_DIR / QWEN4_INPUT_HIST=1（加密保存输入历史）。""")


def handle_command(line):
    parts = line[1:].split(None, 1)
    cmd = parts[0] if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd in ("exit", "quit"):
        return "exit"
    if cmd in ("help", "h", "?"):
        cmd_help()
    elif cmd == "new":
        state["history"].clear()
        state["summary"] = ""
        state["retry_content"] = None
        state["session"] = arg or None
        note(f"新会话{'「' + arg + '」' if arg else ''}")
    elif cmd == "think":
        state["thinking"] = not state["thinking"]
        note(f"思考 {'开' if state['thinking'] else '关'}")
    elif cmd == "system":
        if not arg:
            print("系统提示：" + (state["system"] or "(空)"))
        elif arg == "clear":
            state["system"] = ""
            note("已清除系统提示")
        else:
            state["system"] = arg
            note("已设置系统提示")
    elif cmd == "preset":
        if not arg or arg not in PRESETS:
            print("预设：" + "、".join(PRESETS) + "（用法：/preset code）")
        else:
            state["system"] = PRESETS[arg]
            note(f"已应用预设 {arg}")
    elif cmd == "ctx":
        cmd_ctx()
    elif cmd in ("args", "info"):
        cmd_args()
    elif cmd == "compact":
        compact()
    elif cmd == "undo":
        do_undo()
    elif cmd == "retry":
        do_retry()
    elif cmd == "model":
        if arg:
            state["model"] = arg
            note(f"模型 → {arg}")
        else:
            print(f"模型：{state['model']}")
    elif cmd == "save":
        print(f"已保存：{save_session(arg or state['session'] or 'last')}")
    elif cmd == "load":
        if not arg:
            list_sessions()
        else:
            load_session(arg)
    elif cmd == "list":
        list_sessions()
    elif cmd == "export":
        export_md(state["session"] or "last", arg or None)
    elif cmd == "file":
        if not arg:
            print("用法：/file <路径> [问题]")
        else:
            path, q = arg, ""
            if not os.path.exists(os.path.expanduser(arg)):
                bits = arg.rsplit(None, 1)
                if len(bits) == 2 and os.path.exists(os.path.expanduser(bits[0])):
                    path, q = bits[0], bits[1]
                else:
                    try:
                        sp = shlex.split(arg)
                    except ValueError:
                        sp = []
                    if sp and os.path.exists(os.path.expanduser(sp[0])):
                        path, q = sp[0], " ".join(sp[1:])
            send(q, files=[path])
    elif cmd in ("img", "image"):
        paths, q, clip, err = _parse_img_args(arg)
        if err:
            print(err)
        else:
            send_images(paths, q, clipboard=clip)
    elif cmd == "tools":
        if arg in ("on", "off"):
            state["tools"] = arg == "on"
            note(f"工具调用 {'开' if state['tools'] else '关'}")
        elif arg:
            print("用法：/tools [on|off]")
        else:
            print(f"工具调用：{'开' if state.get('tools', True) else '关'}"
                  f" · 最多自动调用 {MAX_TOOL_ROUNDS} 轮")
            for name, spec in TOOLS.items():
                mark = "需确认" if spec.get("confirm") else "免确认"
                print(f"  {name:<12} {spec.get('label', '')}（{mark}）")
    elif cmd == "paste":
        print(dim("(粘贴多行内容，单独一行 .end 结束并发送)"))
        lines = []
        while True:
            try:
                ln = input("…> ")
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if ln.strip() == ".end":
                break
            lines.append(ln)
        text = "\n".join(lines)
        if text.strip():
            send(text)
    else:
        print(err_(f"未知命令：/{cmd}（/help 查看命令）"))
    return "handled"


def parse_cli(argv):
    opts = {"load": None, "thinking": True, "tools": True, "preset": None, "system": None, "model": None}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            cmd_help()
            sys.exit(0)
        elif a in ("--load", "--session") and i + 1 < len(argv):
            opts["load"] = argv[i + 1]
            i += 2
        elif a == "--no-think":
            opts["thinking"] = False
            i += 1
        elif a == "--no-tools":
            opts["tools"] = False
            i += 1
        elif a in ("--preset", "--system", "--model") and i + 1 < len(argv):
            opts[a[2:]] = argv[i + 1]
            i += 2
        else:
            print(f"未知参数：{a}（--help 查看用法）")
            sys.exit(2)
    return opts


def main():
    opts = parse_cli(sys.argv[1:])
    os.makedirs(CHAT_DIR, exist_ok=True)
    load_input_history()
    state["n_ctx"] = server_ctx()
    if opts["model"]:
        state["model"] = opts["model"]
    if not opts["thinking"]:
        state["thinking"] = False
    if not opts["tools"]:
        state["tools"] = False
    if opts["system"] is not None:
        state["system"] = opts["system"]
    if opts["preset"]:
        if opts["preset"] not in PRESETS:
            print(f"未知预设：{opts['preset']}（可用：{'、'.join(PRESETS)}）")
            return
        state["system"] = PRESETS[opts["preset"]]
    print(_c("1;36", "qwen4-chat") + dim(f"  →  {BASE}  ")
          + _c("1", state["model"]) + dim(f"  ctx={state['n_ctx']:,}"))
    if not server_alive():
        print(err_("警告：服务未响应，请先运行 ~/tools/qwen4-start.sh（发送时会重试连接）"))
    elif vision_enabled():
        print("视觉：已启用（/img <路径> [问题] 可发送图片）")
    print(f"工具：{'已启用（/tools 查看，/tools off 关闭）' if state.get('tools', True) else '已关闭（/tools on 开启）'}")
    if opts["load"]:
        load_session(opts["load"])
    elif os.path.exists(session_path("last")):
        print("上次会话已自动保存：/load last 可恢复")
    print("输入 / 弹出命令菜单，/help 查看帮助；Shift+Enter 换行、Enter 发送；Ctrl+C 中断当前回复，Ctrl+D 退出。")
    screen_setup()
    try:
        while True:
            screen_sync()
            try:
                line = read_line(PROMPT)
            except KeyboardInterrupt:
                print("^C")
                continue
            except EOFError:
                print()
                break
            text = line.strip()
            if not text:
                continue
            _push_history(text)
            if text.startswith("/"):
                if handle_command(text) == "exit":
                    break
                continue
            try:
                send(text)
            except KeyboardInterrupt:
                print(dim("\n已中断"))
        save_input_history()
        if state["history"] or state.get("summary"):
            save_session(state["session"] or "last")
        print("bye")
    finally:
        screen_teardown()


if __name__ == "__main__":
    main()
