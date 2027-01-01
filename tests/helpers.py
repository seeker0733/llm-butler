"""测试公共设施：临时会话目录、mock llama-server、pty 会话、迷你 VT 模拟器。"""
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENTRY = os.path.join(REPO_ROOT, "qwen4-chat.py")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# 必须在导入 qwen4chat 之前设置环境变量（config 在导入时读取）
_BOOT_DIR = tempfile.mkdtemp(prefix="q4test-boot-")
os.environ["QWEN4_CHAT_DIR"] = _BOOT_DIR
os.environ["QWEN4_URL"] = "http://127.0.0.1:9/v1"
os.environ["QWEN4_INPUT_HIST"] = "1"
os.environ["QWEN4_MODEL"] = "test-model"

from qwen4chat import app, client, commands, config, lineedit, media, server, store, tools, ui  # noqa: E402

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(s):
    return ANSI_RE.sub("", s)


def set_base(url):
    """把所有模块里的 BASE 改到 mock 服务地址。"""
    for m in (config, client, server, app, commands, tools):
        if hasattr(m, "BASE"):
            setattr(m, "BASE", url)


def set_chat_dir(path):
    for m in (config, store, lineedit, app, commands, server, tools):
        if hasattr(m, "CHAT_DIR"):
            setattr(m, "CHAT_DIR", path)


def fresh_env():
    """新建临时会话目录并重置全局 state。返回目录路径。"""
    d = tempfile.mkdtemp(prefix="q4test-")
    set_chat_dir(d)
    state = config.state
    state["history"] = []
    state["summary"] = ""
    state["system"] = ""
    state["thinking"] = True
    state["session"] = None
    state["model"] = "test-model"
    state["n_ctx"] = 98304
    state["retry_content"] = None
    state["tools"] = True
    state["tool_allow"] = set()
    state.pop("_tool_interrupted", None)
    state.pop("self_modified", None)
    store.INPUT_HISTORY[:] = []
    return d


def cleanup(path):
    shutil.rmtree(path, ignore_errors=True)


class MockServer:
    """可编排回复的 mock llama-server。script 中每项可为 dict 或 callable(body)->dict。

    dict 字段：
      chunks: [("content"|"reasoning", text), ...]
      tool_calls: [{"id","name","arguments"}, ...]（arguments 会被拆成两片流式发送）
      error: {"code":500,"message":"Compute error."}（以 SSE 负载发送）
      timings: bool（默认 True）
      http_error: (code, body_text) 返回 HTTP 错误
    """

    def __init__(self, script=None):
        self.script = list(script or [])
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send_json(self, obj, code=200):
                b = json.dumps(obj, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _send_text(self, text, ctype="text/plain; charset=utf-8"):
                b = text.encode()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path.endswith("/props"):
                    self._send_json({"default_generation_settings": {"n_ctx": 98304},
                                     "modalities": {"vision": outer.vision}, "model_alias": "test-model"})
                elif self.path.endswith("/health"):
                    self._send_json({"status": "ok"})
                elif self.path.startswith("/doc"):
                    self._send_text("<html><body>hello fetch</body></html>", "text/html; charset=utf-8")
                else:
                    self._send_json({"error": "not found"}, 404)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                try:
                    body = json.loads(raw)
                except Exception:
                    body = {}
                outer.requests.append(body)
                if outer.script:
                    item = outer.script.pop(0) if len(outer.script) > 1 else outer.script[0]
                else:
                    item = {"chunks": [("content", "ok")]}
                if callable(item):
                    item = item(body)
                if item.get("http_error"):
                    code, text = item["http_error"]
                    b = text.encode()
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                def emit(obj):
                    self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode())
                    self.wfile.flush()

                try:
                    delay = float(item.get("delay") or 0)
                    for ci, (kind, text) in enumerate(item.get("chunks", [])):
                        if delay and ci:
                            time.sleep(delay)
                        key = "reasoning_content" if kind == "reasoning" else "content"
                        emit({"choices": [{"delta": {key: text}}]})
                    for i, tc in enumerate(item.get("tool_calls", [])):
                        args = str(tc.get("arguments", "{}"))
                        mid = len(args) // 2
                        first = {"index": i, "id": tc.get("id", f"call_{i}"), "type": "function",
                                 "function": {"name": tc.get("name", ""), "arguments": args[:mid]}}
                        second = {"index": i, "function": {"arguments": args[mid:]}}
                        emit({"choices": [{"delta": {"tool_calls": [first]}}]})
                        emit({"choices": [{"delta": {"tool_calls": [second]}}]})
                    if item.get("error"):
                        emit({"error": item["error"]})
                    else:
                        final = {"choices": [{"delta": {}, "finish_reason": item.get("finish_reason", "stop")}]}
                        if item.get("timings", True):
                            final["timings"] = {"prompt_n": 10, "prompt_ms": 100, "prompt_per_second": 100.0,
                                                "predicted_n": 2, "predicted_ms": 50, "predicted_per_second": 40.0}
                        emit(final)
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.vision = False
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def root_url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def last_user(self, idx=-1):
        body = self.requests[idx]
        for m in reversed(body.get("messages", [])):
            if m.get("role") == "user":
                c = m.get("content")
                if isinstance(c, list):
                    return "".join(p.get("text", "") for p in c if isinstance(p, dict))
                return c
        return None


class PtySession:
    """在伪终端里运行 qwen4-chat.py 入口，捕获原始输出。"""

    def __init__(self, rows=24, cols=80, chat_dir=None, hist="0", url=None, args=None, cwd=None):
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

        def pre():
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

        env = dict(os.environ, TERM="xterm-256color",
                   QWEN4_CHAT_DIR=chat_dir or tempfile.mkdtemp(prefix="q4pty-"),
                   QWEN4_URL=url or "http://127.0.0.1:9/v1",
                   QWEN4_INPUT_HIST=hist, QWEN4_MODEL="test-model")
        self.proc = subprocess.Popen([sys.executable, ENTRY] + list(args or []),
                                     stdin=slave, stdout=slave, stderr=slave,
                                     env=env, preexec_fn=pre, close_fds=True, cwd=cwd)
        os.close(slave)
        self.buf = ""

    def read(self, t=0.3):
        end = time.time() + t
        while time.time() < end:
            r, _, _ = select.select([self.master], [], [], 0.03)
            if r:
                try:
                    c = os.read(self.master, 65536)
                except OSError:
                    return
                if not c:
                    return
                self.buf += c.decode("utf-8", "replace")

    def send(self, s):
        os.write(self.master, s.encode("utf-8") if isinstance(s, str) else s)

    def until(self, pred, timeout=8.0):
        end = time.time() + timeout
        while time.time() < end:
            if pred(self.buf):
                return True
            self.read(0.08)
        return pred(self.buf)

    def plain(self, s=None):
        return strip_ansi(self.buf if s is None else s)

    def mark(self):
        return len(self.buf)

    def resize(self, rows, cols):
        """改变伪终端窗口大小（内核会给前台进程组发 SIGWINCH）。"""
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def since(self, m):
        return self.buf[m:]

    def close(self):
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        except Exception:
            pass
        try:
            self.proc.wait(timeout=2)
        except Exception:
            pass
        try:
            os.close(self.master)
        except Exception:
            pass


def _ch_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


class VTScreen:
    """极简 VT 模拟器：够验证滚动区（DECSTBM）、自动换行、DECSC/DECRC、CUP、EL、CR/LF。"""

    def __init__(self, rows=24, cols=80):
        self.rows, self.cols = rows, cols
        self.lines = [[" "] * cols for _ in range(rows)]
        self.history = []          # 滚出顶部的行（纯文本）
        self.row = 0
        self.col = 0
        self.saved = (0, 0)
        self.top, self.bottom = 0, rows - 1
        self.wrap_pending = False
        self.buf = ""

    def feed(self, data):
        data = self.buf + data
        self.buf = ""
        i = 0
        n = len(data)
        while i < n:
            ch = data[i]
            if ch == "\x1b":
                m = re.match(r"\x1b\[([0-9;?<>]*)([A-Za-z])", data[i:])
                if m:
                    self._csi(m.group(1), m.group(2))
                    i += m.end()
                    continue
                if data[i:i + 1] == "\x1b" and i + 1 < n and data[i + 1] in "78":
                    if data[i + 1] == "7":
                        self.saved = (self.row, self.col)
                    else:
                        self.row, self.col = self.saved
                    i += 2
                    continue
                # 不完整序列留待下次
                if n - i < 8:
                    self.buf = data[i:]
                    return
                i += 1
                continue
            if ch == "\r":
                self.col = 0
                self.wrap_pending = False
            elif ch == "\n":
                self._linefeed()
            elif ch == "\b":
                self.col = max(0, self.col - 1)
            elif ch >= " ":
                self._put(ch)
            i += 1

    def _csi(self, params, final):
        if final == "r" and "?" not in params:
            parts = [int(x) for x in params.split(";") if x.strip().isdigit()]
            if not parts:
                self.top, self.bottom = 0, self.rows - 1
            else:
                top = parts[0] - 1
                bottom = (parts[1] - 1) if len(parts) > 1 else self.rows - 1
                self.top, self.bottom = top, bottom
            self.row, self.col = 0, 0
            return
        if "?" in params or ">" in params or "<" in params:
            return  # 私有模式（括号粘贴、kitty 协议等）与画面无关
        nums = [int(x) if x.isdigit() else 0 for x in params.split(";")] if params else []
        n = nums[0] if nums and nums[0] else 1
        if final == "H" or final == "f":
            r = (nums[0] if len(nums) > 0 and nums[0] else 1) - 1
            c = (nums[1] if len(nums) > 1 and nums[1] else 1) - 1
            self.row = max(0, min(self.rows - 1, r))
            self.col = max(0, min(self.cols - 1, c))
            self.wrap_pending = False
        elif final == "A":
            self.row = max(self.top if self.row >= self.top else 0, self.row - n)
        elif final == "B":
            self.row = min(self.bottom if self.row <= self.bottom else self.rows - 1, self.row + n)
        elif final == "C":
            self.col = min(self.cols - 1, self.col + n)
        elif final == "D":
            self.col = max(0, self.col - n)
        elif final == "G":
            self.col = max(0, min(self.cols - 1, n - 1))
        elif final == "K":
            mode = nums[0] if nums else 0
            if mode == 0:
                for c in range(self.col, self.cols):
                    self.lines[self.row][c] = " "
            elif mode == 1:
                for c in range(0, self.col + 1):
                    self.lines[self.row][c] = " "
            else:
                self.lines[self.row] = [" "] * self.cols
        elif final == "J":
            mode = nums[0] if nums else 0
            if mode in (2, 3):
                for r in range(self.top, self.bottom + 1):
                    self.lines[r] = [" "] * self.cols
            elif mode == 0:
                for c in range(self.col, self.cols):
                    self.lines[self.row][c] = " "
                for r in range(self.row + 1, self.bottom + 1):
                    self.lines[r] = [" "] * self.cols

    def _put(self, ch):
        w = _ch_width(ch)
        if w == 0:
            return
        if self.wrap_pending:
            self.col = 0
            self._linefeed()
            self.wrap_pending = False
        if self.col + w > self.cols:
            self.col = 0
            self._linefeed()
        self.lines[self.row][self.col] = ch
        if w == 2 and self.col + 1 < self.cols:
            self.lines[self.row][self.col + 1] = ""
        self.col += w
        if self.col >= self.cols:
            self.col = self.cols - 1
            self.wrap_pending = True

    def _linefeed(self):
        if self.row == self.bottom:
            if self.top == 0:
                self.history.append("".join(self.lines[0]).rstrip())
            del self.lines[self.top]
            self.lines.insert(self.bottom, [" "] * self.cols)
        else:
            self.row = min(self.rows - 1, self.row + 1)
        self.wrap_pending = False

    def resize(self, rows, cols, cursor_last=True):
        """模拟终端缩放：按 Ghostty 的行为把滚动区重置为整屏，光标重排到最后一行。"""
        self.top, self.bottom = 0, rows - 1
        if rows < self.rows:
            for _ in range(self.rows - rows):
                self.history.append("".join(self.lines[0]).rstrip())
                del self.lines[0]
        elif rows > self.rows:
            self.lines.extend([" "] * cols for _ in range(rows - self.rows))
        self.lines = [(ln + [" "] * max(0, cols - len(ln)))[:cols] for ln in self.lines]
        self.rows, self.cols = rows, cols
        if cursor_last:
            self.row, self.col = rows - 1, 0
        self.wrap_pending = False

    def text(self):
        return "\n".join("".join(row).rstrip() for row in self.lines)

    def all_text(self):
        return "\n".join(self.history + ["".join(row).rstrip() for row in self.lines])


class ScreenWatcher:
    """把 pty 输出增量喂给 VTScreen，读取“当前画面”。"""

    def __init__(self, rows=24, cols=80):
        self.vt = VTScreen(rows, cols)
        self.pos = 0

    def pump(self, sess):
        chunk = sess.buf[self.pos:]
        self.pos = len(sess.buf)
        if chunk:
            self.vt.feed(chunk)
        return self.vt

    def text(self, sess):
        return self.pump(sess).text()

    def all_text(self, sess):
        return self.pump(sess).all_text()


class PtyTestMixin:
    def start(self, **kw):
        s = PtySession(**kw)
        self.addCleanup(s.close)
        ok = s.until(lambda b: "❯" in strip_ansi(b), 12)
        self.assertTrue(ok, "启动超时：" + strip_ansi(s.buf)[-400:])
        s.read(0.15)
        return s

    def wait(self, sess, needle, timeout=8):
        ok = sess.until(lambda b: needle in strip_ansi(b), timeout)
        self.assertTrue(ok, f"等待 {needle!r} 超时；最近输出：{strip_ansi(sess.buf)[-500:]!r}")

    def wait_plain(self, sess, needle, timeout=8):
        ok = sess.until(lambda b: needle in b, timeout)
        self.assertTrue(ok, f"等待原始序列 {needle!r} 超时")
