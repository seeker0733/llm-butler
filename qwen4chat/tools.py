"""工具调用：6 个工具的实现、schema、确认与执行。"""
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
from .config import state
from .ui import note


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
