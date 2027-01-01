"""会话存储（Q4C1 混淆、原子写、导入导出）与输入历史持久化。"""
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
from . import endpoints
from .client import content_text
from .config import CHAT_DIR, SUMMARY_PREFIX, state


INPUT_HISTORY = []          # 输入历史（最多 HISTORY_MAX 条）


HISTORY_MAX = 200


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
        "endpoint": endpoints.current_key(),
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
    bound = d.get("endpoint") or ""
    if bound and bound != endpoints.current_key():
        try:
            ep = endpoints.resolve(bound)
            tag = endpoints.display(ep) if ep else bound
        except ValueError:
            tag = bound
        print(f"提示：该会话原在端点「{tag}」下使用，当前端点为「{endpoints.display(endpoints.current())}」；"
              f"如需继续原上下文可 /model {bound} 切回。")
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
            ep = d.get("endpoint") or ""
            tag = f"  [{ep}]" if ep and ep != "local" else ""
            print(f"  {fn[:-5]:<24} {len(d.get('messages', [])):>3} 条  {d.get('updated', '')}{tag}")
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
