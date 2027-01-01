"""TTY 行编辑器：命令菜单、补全、历史、多行输入（kitty 键盘协议）。"""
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
from .config import ARG_COMMANDS, CHAT_DIR, COMMANDS, COMMAND_DESC, PRESETS
from .store import INPUT_HISTORY
from .ui import _char_width, _disp_width, _strip_ansi, screen_sync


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
        screen_sync()  # 终端在输入期间被缩放时，先重建滚动区并夹回光标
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
            screen_sync()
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
