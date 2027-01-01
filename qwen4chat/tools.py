"""工具调用：9 个工具的实现、schema、CC 风格确认框与写入安全（diff/备份/语法检查/回滚）。"""
import base64
import difflib
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import stat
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

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

from . import docs, table
from .config import CHAT_DIR, state
from .ui import _c, _char_width, _disp_width, note


MAX_TOOL_ROUNDS = 8          # 单轮对话里最多自动调用工具的轮数，超过后强制模型给出文本回答


MAX_TOOL_OUTPUT = 8000       # 回传给模型的单条工具结果最大字符数

LONG_OUTPUT_HINT = 2000      # 命令输出超过此字符数时附提醒（请提炼后再回答）

LONG_CMD_CHARS = 200         # 命令超过此长度视为"长命令"，确认框提示拆分

LONG_CMD_SEPS = 2            # 含 2 个及以上 ; / && / ||（即 3+ 个子命令）时确认框提示拆分


MAX_TOOL_FILE_CHARS = 40000  # 单次 read_file / fetch_url 最多返回字符数


BACKUP_KEEP = 20             # 每个目标文件在 backups/ 下最多保留的备份份数

DIFF_MAX_LINES = 80          # 确认框里最多显示的 diff 行数（超出只提示剩余行数）

SYNTAX_TIMEOUT = 10          # bash -n / zsh -n 语法检查的超时秒数

PREVIEW_MAX_OLD_BYTES = 400_000   # 超过此大小的旧文件不做 diff 预览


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
        if docs.is_document(p):
            return (f"[错误] {os.path.splitext(p)[1].lower()} 是二进制文档，read_file 只读文本；"
                    f"请改用 read_document 工具读取：{p}")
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


def _tool_read_document(path, max_chars=12000, pages=None, sheets=None, slides=None):
    """读取 PDF / Word / Excel / PPT 等文档并转成文本（只读、免确认）。"""
    p = os.path.expanduser(str(path or ""))
    if not p:
        return "[错误] path 不能为空"
    if os.path.isdir(p):
        return f"[错误] 这是目录不是文件：{p}（可用 list_dir）"
    if not os.path.exists(p):
        return f"[错误] 文件不存在：{path}"
    if not docs.is_document(p):
        # 不是文档：按普通文本读（与 read_file 一致）
        return _tool_read_file(path, 1, None, max_chars)
    max_chars = _as_int(max_chars, 12000, 500, MAX_TOOL_OUTPUT * 2 - 500)
    try:
        text, info = docs.extract(p, max_chars=max_chars, pages=pages, sheets=sheets, slides=slides)
    except docs.DocError as e:
        return f"[无法读取文档] {p}\n{e}"
    size = os.path.getsize(p)
    head = f"[文档 {p}｜{info['format']}｜{info['detail']}｜工具 {info['tool']}｜{size:,} 字节]"
    notes = []
    if info.get("truncated"):
        notes.append(f"（内容已截断到 {max_chars} 字符；可用 pages/sheets/slides 指定范围或分段读取）")
    notes.extend(info.get("hints") or [])
    body = text if text.strip() else "（没有提取到文本内容）"
    return head + ("\n" + "\n".join(notes) if notes else "") + "\n" + body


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


def _running_paths():
    """返回 (仓库根, 包目录, 入口脚本) 的真实路径，用于识别“修改运行中的 qwen4-chat”。"""
    pkg = os.path.dirname(os.path.realpath(__file__))
    root = os.path.dirname(pkg)
    return root, pkg, os.path.join(root, "qwen4-chat.py")


def _is_self_modify(path):
    """目标是否为正在运行的 qwen4-chat 入口脚本或包内源码（改了要重启才生效）。"""
    raw = str(path or "").strip()
    if not raw:
        return False
    p = os.path.realpath(os.path.abspath(os.path.expanduser(raw)))
    _root, pkg, entry = _running_paths()
    if p == os.path.realpath(entry):
        return True
    pkg_r = os.path.realpath(pkg)
    return p == pkg_r or p.startswith(pkg_r + os.sep)


def _backup_dir():
    d = os.path.join(CHAT_DIR, "backups")
    os.makedirs(d, exist_ok=True)
    return d


def _backup_target(p):
    """把已有文件复制到 <CHAT_DIR>/backups/<名字>.<路径哈希>.<时间戳>.bak；
    每个目标只保留最近 BACKUP_KEEP 份。文件不存在返回 None。"""
    if not os.path.isfile(p):
        return None
    d = _backup_dir()
    base = os.path.basename(p).replace(os.sep, "_") or "file"
    tag = hashlib.sha1(os.path.abspath(p).encode("utf-8", "replace")).hexdigest()[:8]
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    dst = os.path.join(d, f"{base}.{tag}.{stamp}.bak")
    shutil.copy2(p, dst)
    prefix = f"{base}.{tag}."
    olds = sorted(f for f in os.listdir(d) if f.startswith(prefix) and f.endswith(".bak"))
    for f in olds[:max(0, len(olds) - BACKUP_KEEP)]:
        try:
            os.remove(os.path.join(d, f))
        except OSError:
            pass
    return dst


def _atomic_write(p, data):
    """原子写入：同目录临时文件 + fsync + os.replace；已有文件保留权限，新文件 0644。"""
    d = os.path.dirname(os.path.abspath(p)) or "."
    os.makedirs(d, exist_ok=True)
    mode = None
    if os.path.exists(p):
        try:
            mode = stat.S_IMODE(os.stat(p).st_mode)
        except OSError:
            mode = None
    fd, tmp = tempfile.mkstemp(prefix=".q4write-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode if mode is not None else 0o644)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _shell_from_shebang(p):
    try:
        with open(p, "rb") as f:
            first = f.readline(200)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    line = first[2:].decode("utf-8", "replace").strip()
    name = os.path.basename(line.split()[0]) if line else ""
    if name in ("bash", "sh"):
        return "bash"
    if name == "zsh":
        return "zsh"
    return None


def _syntax_check(p):
    """按扩展名（无扩展名时看 shebang）做语法检查；通过返回 None，否则返回错误说明。"""
    ext = os.path.splitext(p)[1].lower()
    try:
        if ext == ".py":
            with open(p, "rb") as f:
                src = f.read()
            try:
                compile(src, p, "exec", dont_inherit=True)
            except SyntaxError as e:
                return f"Python 语法错误：{e.msg}（第 {e.lineno} 行）"
            except (ValueError, UnicodeDecodeError) as e:
                return f"Python 编译失败：{e}"
            return None
        if ext == ".json":
            try:
                with open(p, encoding="utf-8") as f:
                    json.load(f)
            except Exception as e:
                return f"JSON 解析错误：{e}"
            return None
        if ext == ".toml":
            if tomllib is None:
                return None
            try:
                with open(p, "rb") as f:
                    tomllib.load(f)
            except Exception as e:
                return f"TOML 解析错误：{e}"
            return None
        shell = None
        if ext in (".sh", ".bash"):
            shell = "bash"
        elif ext == ".zsh":
            shell = "zsh"
        elif not ext:
            shell = _shell_from_shebang(p)
        if shell:
            if not shutil.which(shell):
                return None
            try:
                r = subprocess.run([shell, "-n", p], capture_output=True, text=True, timeout=SYNTAX_TIMEOUT)
            except subprocess.TimeoutExpired:
                return f"{shell} -n 检查超时（{SYNTAX_TIMEOUT}s）"
            if r.returncode != 0:
                msg = " ".join((r.stderr or r.stdout or "").split())
                return f"{shell} 语法错误：{msg[:400]}"
        return None
    except Exception as e:
        return f"语法检查失败：{type(e).__name__}: {e}"


def _diff_lines(old_text, new_text, existed=True):
    """生成 unified diff 行列表（每行不带换行符；CRLF 先归一化为 LF）。"""
    old_text = old_text.replace("\r\n", "\n").replace("\r", "\n")
    new_text = new_text.replace("\r\n", "\n").replace("\r", "\n")
    a = old_text.splitlines(keepends=True) if existed else []
    b = new_text.splitlines(keepends=True)
    if a and not a[-1].endswith("\n"):
        a[-1] += "\n"
    if b and not b[-1].endswith("\n"):
        b[-1] += "\n"
    d = difflib.unified_diff(a, b, fromfile="原文件" if existed else "/dev/null",
                             tofile="修改后", n=3)
    return [ln.rstrip("\n") for ln in d]


def _diff_stats(diff):
    added = sum(1 for ln in diff if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff if ln.startswith("-") and not ln.startswith("---"))
    return added, removed


def _tool_write_file(path, content):
    """写入文件：写前备份、原子写入、写后语法检查，失败自动回滚。"""
    p = os.path.expanduser(str(path or ""))
    if not p:
        return "[错误] path 不能为空"
    if os.path.isdir(p):
        return f"[错误] 目标是目录：{p}"
    data = str(content).encode("utf-8")
    existed = os.path.isfile(p)
    backup = None
    try:
        if existed:
            backup = _backup_target(p)
        _atomic_write(p, data)
    except Exception as e:
        return f"[错误] 写入失败：{e}"
    err = _syntax_check(p)
    if err:
        if existed:
            if backup:
                try:
                    shutil.copy2(backup, p)
                except Exception as e2:
                    return (f"[错误] 写入后语法检查未通过：{err}；回滚失败：{e2}"
                            f"（原文件备份在 {backup}）")
                return (f"[已回滚] 写入后语法检查未通过：{err}\n"
                        f"已恢复原文件：{p}（备份：{backup}）")
            return f"[已回滚] 写入后语法检查未通过：{err}；但原文件没有备份，请人工检查：{p}"
        try:
            os.remove(p)
        except OSError:
            pass
        return f"[已回滚] 写入后语法检查未通过：{err}\n已删除新写入的文件：{p}"
    tail = f"；原文件已备份：{os.path.basename(backup)}" if backup else ""
    head = f"[已{'覆盖' if existed else '写入'}文件] {p}（{len(data)} 字节{tail}）"
    if _is_self_modify(p):
        state["self_modified"] = True
        return (head + "\n[提示] 修改的是运行中的 qwen4-chat 源码：当前进程仍运行旧代码，"
                       "改动重启后生效（退出后重新运行 ~/tools/qwen4-chat.py）。")
    return head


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
    if len(out) > LONG_OUTPUT_HINT:
        out += "\n…（输出较长，请先提炼要点再回答，不要原样粘贴给用户）"
    return f"[退出码 {r.returncode}]\n{out}" if out else f"[退出码 {r.returncode}]（无输出）"


def _tool_ask_user(question, options=None, recommended=None):
    """向用户提一个 2-4 选项的选择题（TTY 下用 ↑↓/数字键选择）；返回用户选择或取消说明。"""
    q = " ".join(str(question or "").split())
    if not q:
        return "[错误] question 不能为空"
    if isinstance(options, str) or not isinstance(options, (list, tuple)):
        return "[错误] options 必须是字符串数组（2-4 项）"
    opts = [" ".join(str(o).split()) for o in options if str(o).strip()]
    if len(opts) < 2:
        return f"[错误] options 至少需要 2 个选项（收到 {len(opts)} 个）"
    if len(opts) > 4:
        return f"[错误] options 最多 4 个选项（收到 {len(opts)} 个），请合并后重试"
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return "[非交互环境] 无法询问用户：请选择最保守方案，或直接用文字说明你的建议与选项。"
    default = _as_int(recommended, 1, 1, len(opts)) - 1
    print(f"\n  {_c('1;36', '?')} {_c('1', q)}")
    try:
        idx = _pick(opts, default=default, allow_shortcuts=False)
    except KeyboardInterrupt:
        idx = None
    if idx is None:
        print("  " + _c("2", "（用户未选择）"))
        return "[用户取消] 用户没有选择；请直接说明你的建议或换一种问法。"
    print("  " + _c("32", f"✓ 已选择：{idx + 1}. {opts[idx]}"))
    return f"[用户选择] {idx + 1}. {opts[idx]}"


def _tool_table(**args):
    """表格汇总：overview / query 只读；export 写新文件（确认后执行）。"""
    return table.execute(args)


TOOLS = {
    "read_file": {
        "confirm": False, "run": _tool_read_file,
        "label": "读取文本文件（返回带行号内容，可指定起止行）",
        "schema": {"type": "function", "function": {
            "name": "read_file",
            "description": "读取本地文本文件内容，返回带行号的文本；二进制文件会被拒绝（PDF/Word/Excel/PPT 等文档请用 read_document）。适合查看代码、配置、日志。",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "文件路径（支持 ~ 开头）"},
                "start_line": {"type": "integer", "description": "起始行号，从 1 开始（可选）"},
                "end_line": {"type": "integer", "description": "结束行号，含该行（可选）"},
                "max_chars": {"type": "integer", "description": "最多返回字符数，默认 20000，上限 40000"},
            }, "required": ["path"]}}},
    },
    "read_document": {
        "confirm": False, "run": _tool_read_document,
        "label": "读取 PDF/Word/Excel/PPT 文档并转成文本（自动选工具，缺库时给安装命令）",
        "schema": {"type": "function", "function": {
            "name": "read_document",
            "description": ("把 PDF / Word(.docx/.doc) / Excel(.xlsx/.xls) / PPT(.pptx/.ppt) / RTF / ODT 等"
                            "二进制文档转成文本后返回。自动选择可用的转换工具（PyMuPDF、python-docx、"
                            "openpyxl、python-pptx、textutil、libreoffice 等），缺库时用内置 zip/XML 解析兜底；"
                            "完全没有可用工具时返回带安装命令的错误提示（把命令告诉用户，经同意后用 run_command 安装再重试）。"
                            "普通文本文件也可读，但优先用 read_file。"),
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "文档路径（支持 ~ 开头）"},
                "max_chars": {"type": "integer", "description": "最多返回字符数，默认 12000，上限 15500"},
                "pages": {"type": "string", "description": "PDF 页码范围，如 '1-3,5'（可选，默认全部）"},
                "sheets": {"type": "string", "description": "Excel 工作表名或 1 起序号，如 'Sheet1' 或 '1,3'（可选，默认全部）"},
                "slides": {"type": "string", "description": "PPT 幻灯片页码，如 '1-5'（可选，默认全部）"},
            }, "required": ["path"]}}},
    },
    "table": {
        "confirm": lambda args: str(args.get("operation") or "overview").strip().lower() == "export",
        "run": _tool_table,
        "label": "表格汇总：概览、筛选分组统计、导出新 .xlsx/.csv（导出需确认）",
        "schema": {"type": "function", "function": {
            "name": "table",
            "description": ("对 .csv / .tsv / .xlsx / .xlsm / .ods / .xls 表格做概览、筛选与分组汇总，并可将结果导出成新的 .xlsx 或 .csv 文件。"
                            "只要涉及求和/均值/计数/极值、按列筛选、分组统计或导出汇总表，无论表大小一律用这个工具，"
                            "不要用 read_document 读原始表格再自己心算；read_document 仅用于浏览原文明细或非表格文档。"
                            "推荐流程：先用 operation=overview 看表头与列概况，再用 operation=query 做筛选/分组统计，"
                            "必要时用 operation=export 导出结果（只写新文件，绝不覆盖原表；会弹出确认框，调用时填写 purpose）。"
                            "用户只用自然语言提需求，以上参数全部由你内部翻译填写，不要向用户展示或要求用户填写参数语法；"
                            "overview/query 必须提供 path；export 必须提供 output 与 path 或 source 之一，缺少参数时工具会返回明确错误。"),
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "源表格路径（.csv/.tsv/.xlsx/.xlsm/.ods/.xls，支持 ~ 开头；.xls 需本机 LibreOffice 转换；overview/query 必填，export 时 path 与 source 二选一）"},
                "operation": {"type": "string", "enum": ["overview", "query", "export"],
                              "description": "overview=看表头/前几行/列概况；query=筛选与分组汇总；export=导出结果到新文件。默认 overview"},
                "sheet": {"type": "string", "description": "工作表名或 1 起序号（可选，默认第一个工作表）"},
                "filters": {"type": "string", "description": "筛选条件，简写如 '金额>1000; 月份=1月; 备注非空'，或对象数组 [{'column':'金额','op':'>','value':'1000'}]；运算符 = != > >= < <= contains empty not_empty"},
                "group_by": {"type": "string", "description": "分组列名（可选；可传字符串数组）"},
                "agg": {"type": "object", "description": "聚合方式，如 {'金额': 'sum'} 或 {'金额': ['sum','avg'], '*': 'count'}；sum/count/avg/min/max；未填且指定 group_by 时默认按行数统计"},
                "columns": {"type": "string", "description": "结果保留的列名（可选；可传字符串数组）"},
                "sort_by": {"type": "string", "description": "按结果中的某列排序（可选）"},
                "desc": {"type": "boolean", "description": "排序是否降序，默认 false"},
                "limit": {"type": "integer", "description": "query 最多返回行数，默认 20，上限 200；export 默认导出全部结果"},
                "output": {"type": "string", "description": "仅 export 使用：新文件路径（.xlsx 或 .csv，必须尚不存在）"},
                "source": {"type": "string", "description": "源表格路径别名（export 时可用它代替 path，也可用于 overview/query）"},
                "purpose": {"type": "string", "description": "仅 export 使用：一句话目的，显示在确认框第一行"},
            }, "required": []}}},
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
    "ask_user": {
        "confirm": False, "run": _tool_ask_user,
        "label": "向用户提选择题（2-4 个选项，↑↓/数字键选择）",
        "schema": {"type": "function", "function": {
            "name": "ask_user",
            "description": ("信息不足、需求含糊或需要用户在几个方案间做决定时，向用户提一个简短问题和 2-4 个选项，"
                            "用户在终端用 ↑↓ / 数字键选择，返回选中的选项。选项要互斥并写清做法与代价/影响。"
                            "不要用它问开放性问题；不要用它确认危险操作（危险操作由确认框负责）。"),
            "parameters": {"type": "object", "properties": {
                "question": {"type": "string", "description": "一句话问题（尽量短，说明要决定什么）"},
                "options": {"type": "array", "items": {"type": "string"},
                            "description": "2-4 个互斥选项，每项写清做法与影响，如 '裁剪（原图不改，输出新文件）'"},
                "recommended": {"type": "integer", "description": "推荐项序号（1 起，可选），默认高亮该项"},
            }, "required": ["question", "options"]}}},
    },
    "write_file": {
        "confirm": True, "run": _tool_write_file,
        "label": "写入或覆盖文件（看 diff、自动备份、语法检查，需确认）",
        "schema": {"type": "function", "function": {
            "name": "write_file",
            "description": "把文本内容写入本地文件（不存在则创建，存在则覆盖；父目录不存在会自动创建）。执行前会弹出确认框显示目的与 unified diff；原文件自动备份；写入后按扩展名做语法检查（.py/.sh/.bash/.zsh/.json/.toml），不通过会自动回滚并把错误返回。调用时总是填写 purpose。",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "description": "目标文件路径"},
                "content": {"type": "string", "description": "要写入的完整文本内容"},
                "purpose": {"type": "string", "description": "一句话目的：改什么、为什么（显示在确认框第一行）"},
            }, "required": ["path", "content"]}}},
    },
    "run_command": {
        "confirm": True, "run": _tool_run_command,
        "label": "执行 shell 命令（执行前弹出确认框）",
        "schema": {"type": "function", "function": {
            "name": "run_command",
            "description": "在本机执行一条 shell 命令并返回退出码、标准输出和标准错误。执行前会请求用户确认。调用时总是填写 purpose（要查什么/做什么、为什么）；一次只做一件事，多个检查拆成多条短命令，不要塞进一条长 shell。",
            "parameters": {"type": "object", "properties": {
                "command": {"type": "string", "description": "要执行的 shell 命令"},
                "timeout": {"type": "integer", "description": "超时秒数，默认 30，上限 120"},
                "purpose": {"type": "string", "description": "一句话目的：要查什么/做什么、为什么（显示在确认框第一行）"},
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


def _wrap_disp(text, width):
    """按显示宽度折行（CJK 占 2 列），不处理 ANSI 转义。"""
    if width <= 0:
        return [text]
    out, cur, w = [], "", 0
    for ch in text:
        cw = _char_width(ch)
        if w + cw > width and cur:
            out.append(cur)
            cur, w = "", 0
        cur += ch
        w += cw
    out.append(cur)
    return out or [""]


def _diff_code(line):
    if line.startswith(("+++", "---")):
        return "1"
    if line.startswith("@@"):
        return "36"
    if line.startswith("+"):
        return "32"
    if line.startswith("-"):
        return "31"
    return "2"


def _box_lines(title, content, width=None):
    """生成 CC 风格边框确认框的文本行。content 为 [(kind, text)]：
    kind ∈ cmd（命令，自动加 "$ " 前缀）/ diff（按 +/- 着色）/ warn（黄色警告）/ meta（暗色说明）。"""
    cols = shutil.get_terminal_size((80, 24)).columns
    total = max(40, min(width or 78, cols - 2))
    cw = total - 4  # "│ " + 内容 + " │"
    title_s = f" {title} "
    top = "╭─" + title_s + "─" * max(0, total - 3 - _disp_width(title_s)) + "╮"
    bottom = "╰" + "─" * (total - 2) + "╯"
    rows = []
    for kind, text in content:
        code, prefix, avail = "", "", cw
        if kind == "cmd":
            code, prefix, avail = "1", "$ ", cw - 2
        elif kind == "warn":
            code = "1;33"
        elif kind == "meta":
            code = "2"
        elif kind == "diff":
            code = _diff_code(text)
        for i, seg in enumerate(_wrap_disp(text, max(10, avail))):
            pre = prefix if i == 0 else " " * len(prefix)
            plain = pre + seg
            colored = _c(code, plain) if code else plain
            pad = " " * max(0, cw - _disp_width(plain))
            rows.append(_c("36", "│") + " " + colored + pad + " " + _c("36", "│"))
    return [_c("36", top)] + rows + [_c("36", bottom)]


def _draw_box(title, content):
    for ln in _box_lines(title, content):
        print(ln)


def _fit_disp(text, width):
    """把单行文本截到不超过 width 列（CJK 占 2 列），超出以 … 结尾。"""
    if width <= 0 or _disp_width(text) <= width:
        return text
    out, w = [], 0
    for ch in text:
        cw = _char_width(ch)
        if w + cw > width - 1:
            break
        out.append(ch)
        w += cw
    return "".join(out) + "…"


def _pick(options, default=0, hint="↑↓ 选择 · 数字键直选 · Enter 确认 · Esc 取消", allow_shortcuts=True):
    """TTY 下用 ↑↓ / 数字键 / Enter / Esc 选择；返回选中的下标（0 起），Esc/EOF 返回 None。
    allow_shortcuts=True 时兼容确认框的 y=第1项 / a=第2项 / n=第3项。"""
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    new = termios.tcgetattr(fd)
    new[0] &= ~(termios.ICRNL | termios.INLCR)
    new[3] &= ~(termios.ICANON | termios.ECHO)
    new[6][termios.VMIN] = 1
    new[6][termios.VTIME] = 0
    sel = default
    drawn = 0
    # 每项与提示都压成单行（窄终端截断），保证“一行一项”的计数不被折行打乱
    cols = shutil.get_terminal_size((80, 24)).columns
    labels = [_fit_disp(str(t), cols - 8) for t in options]
    hint = _fit_disp(hint, max(10, cols - 1))

    def draw():
        nonlocal drawn
        out = []
        if drawn:
            out.append(f"\033[{drawn}A\r")
        for i, text in enumerate(labels):
            out.append("\033[K")
            if i == sel:
                out.append("  " + _c("1;36", "❯") + " " + _c("1", f"{i + 1}. {text}") + "\n")
            else:
                out.append("    " + f"{i + 1}. {text}\n")
        out.append("\033[K" + _c("2", hint))
        # 光标停在提示行（没有换行），提示行上面依次是 n 个选项行；
        # 从提示行上移 n 行即回到首选项行。写多行时若在滚动区底行触发滚动，
        # 整个块仍贴着底行排列、光标仍在提示行，所以这个行数始终成立。
        drawn = len(labels)
        sys.stdout.write("".join(out))
        sys.stdout.flush()

    def end():
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()

    termios.tcsetattr(fd, termios.TCSADRAIN, new)
    try:
        draw()
        while True:
            b = os.read(fd, 1)
            if not b:
                end()
                return None
            if b in (b"\r", b"\n"):
                end()
                return sel
            if b == b"\x1b":
                r, _, _ = select.select([fd], [], [], 0.05)
                if not r:
                    end()
                    return None
                seq = b + os.read(fd, 1)
                if seq[1:2] in (b"[", b"O"):
                    while len(seq) < 8:  # 读完 CSI 序列（箭头等以 0x40-0x7E 结尾）
                        r2, _, _ = select.select([fd], [], [], 0.05)
                        if not r2:
                            break
                        nb = os.read(fd, 1)
                        if not nb:
                            break
                        seq += nb
                        if 0x40 <= nb[0] <= 0x7E:
                            break
                if seq in (b"\x1b[A", b"\x1bOA"):
                    sel = (sel - 1) % len(options)
                elif seq in (b"\x1b[B", b"\x1bOB"):
                    sel = (sel + 1) % len(options)
                elif seq == b"\x1b[5~":
                    sel = 0
                elif seq == b"\x1b[6~":
                    sel = len(options) - 1
                else:
                    continue
                draw()
            elif b.isdigit() and b != b"0":
                idx = int(b) - 1
                if idx < len(options):
                    end()
                    return idx
            elif allow_shortcuts and b in (b"y", b"Y"):
                end()
                return 0
            elif allow_shortcuts and b in (b"a", b"A"):
                end()
                return 1
            elif allow_shortcuts and b in (b"n", b"N"):
                end()
                return 2
            elif b in (b"\x04", b"\x03"):
                end()
                return None
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except Exception:
            pass


def _purpose_text(args):
    """确认框第一行显示的“目的”：模型传的 purpose，缺省标（未说明）。"""
    s = " ".join(str(args.get("purpose") or "").split())
    if len(s) > 160:
        s = s[:160] + "…"
    return f"目的：{s}" if s else "目的：（未说明）"


def _write_preview(args):
    """生成 write_file 确认框的标题与内容行（含着色 unified diff，最多 DIFF_MAX_LINES 行）。"""
    raw_path = str(args.get("path", ""))
    p = os.path.expanduser(raw_path)
    content = str(args.get("content", ""))
    lines = [("meta", _purpose_text(args))]
    if _is_self_modify(p):
        lines.append(("warn", "⚠ 正在修改运行中的 qwen4-chat：改动重启后生效"))
    if os.path.isdir(p):
        lines.append(("meta", f"目标 {raw_path} 是目录，无法写入"))
        return "写入文件", lines
    existed = os.path.isfile(p)
    old_text, binary, size = "", False, 0
    if existed:
        try:
            size = os.path.getsize(p)
            if size > PREVIEW_MAX_OLD_BYTES:
                binary = True
            else:
                with open(p, "rb") as f:
                    raw = f.read()
                if b"\x00" in raw[:8192]:
                    binary = True
                else:
                    old_text = raw.decode("utf-8", "replace")
        except OSError:
            binary = True
        lines.append(("meta", f"{raw_path} · 覆盖已有文件（{size:,} 字节 → {len(content.encode('utf-8')):,} 字节）"))
    else:
        lines.append(("meta", f"{raw_path} · 新建文件（{len(content.encode('utf-8')):,} 字节）"))
    if binary:
        lines.append(("meta", "（原文件为二进制或过大，不显示 diff）"))
        return "写入文件", lines
    old_norm = old_text.replace("\r\n", "\n")
    new_norm = content.replace("\r\n", "\n")
    if existed and old_norm == new_norm:
        lines.append(("meta", "（内容无变化）"))
        return "写入文件", lines
    diff = _diff_lines(old_norm, new_norm, existed)
    added, removed = _diff_stats(diff)
    lines.append(("meta", f"改动 +{added} -{removed}"))
    for d in diff[:DIFF_MAX_LINES]:
        lines.append(("diff", d))
    if len(diff) > DIFF_MAX_LINES:
        lines.append(("meta", f"… 还有 {len(diff) - DIFF_MAX_LINES} 行未显示（diff 共 {len(diff)} 行）"))
    return "写入文件", lines


_INSTALL_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:sudo\s+)?(?:"
    r"(?:[\w./~-]*python[\d.]*\s+-m\s+)?(?:[\w./~-]*/)?pip[\d.]*\s+install"
    r"|uv\s+(?:pip\s+)?(?:install|add)"
    r"|conda\s+install|mamba\s+install"
    r"|brew\s+(?:install|upgrade)"
    r"|npm\s+(?:install|i|add)|yarn\s+add|pnpm\s+(?:add|install)"
    r"|apt(?:-get)?\s+install|dnf\s+install|yum\s+install|apk\s+add"
    r"|gem\s+install|cargo\s+install|go\s+install"
    r")\b", re.I)


def _is_install_command(cmd):
    """命令是否疑似软件包安装（pip/brew/npm/conda/apt 等），用于确认框加黄色警告。"""
    return bool(_INSTALL_RE.search(str(cmd or "")))


def _is_long_command(cmd):
    """命令是否偏长或包含多个子命令；返回 (是否偏长, 子命令分隔符个数)。"""
    s = str(cmd or "")
    seps = len(re.findall(r"&&|\|\||;", s))
    return (len(s) > LONG_CMD_CHARS or seps >= LONG_CMD_SEPS), seps


def _command_preview(args):
    """生成 run_command 确认框的标题与内容行。"""
    t = _as_int(args.get("timeout"), 30, 1, 120)
    cmd = str(args.get("command", ""))
    content = [("meta", _purpose_text(args)), ("cmd", cmd)]
    if _is_install_command(cmd):
        content.append(("warn", "⚠ 疑似安装软件包：会修改本机 Python 环境或系统软件，请确认命令与来源可信"))
    long_cmd, seps = _is_long_command(cmd)
    if long_cmd:
        if seps >= LONG_CMD_SEPS:
            content.append(("warn", f"⚠ 命令较长（{len(cmd)} 字符，{seps + 1} 个子命令），建议拆成小步逐条确认"))
        else:
            content.append(("warn", f"⚠ 命令较长（{len(cmd)} 字符），建议拆成小步"))
    content.append(("meta", f"超时 {t}s · 工作目录 {os.getcwd()}"))
    return "执行命令", content


def _table_preview(args):
    """生成 table(export) 确认框：目的、目标路径、结果规模与前几行预览。"""
    lines = [("meta", _purpose_text(args))]
    try:
        out, data, headers, rows, notes = table.export_preview(args, preview=True)
    except table.TableError as e:
        lines.append(("warn", f"⚠ {e}"))
        return "导出表格", lines
    ext = "xlsx" if out.lower().endswith(".xlsx") else "csv"
    if data:
        lines.append(("meta", f"新建 {out}（{len(rows)} 行 × {len(headers)} 列，{ext}，{len(data):,} 字节）"))
    else:
        lines.append(("meta", f"新建 {out}（{len(headers)} 列，{ext}；确认后按全表计算并写入）"))
    lines.append(("meta", "列：" + "、".join(headers)))
    for row in rows[:table.PREVIEW_ROWS]:
        lines.append(("meta", " | ".join(str(x)[:40] for x in row)))
    if len(rows) > table.PREVIEW_ROWS:
        lines.append(("meta", f"…（共 {len(rows)} 行，仅预览前 {table.PREVIEW_ROWS} 行）"))
    for n in notes:
        lines.append(("meta", n))
    lines.append(("warn", "⚠ 仅写新文件，不覆盖原表；导出内容不含样式、公式与合并单元格"))
    return "导出表格", lines


def _confirm_tool(name, args):
    """写文件 / 执行命令前的 CC 风格确认。返回 (decision, reason)：
    decision 为 "yes"（允许本次）/ "always"（本会话总是允许）/ "no"（拒绝）。
    非交互环境默认拒绝；reason 为拒绝时用户填写的原因。"""
    if name in (state.get("tool_allow") or set()):
        return "yes", ""
    if not sys.stdin.isatty():
        print("\033[2m    (非交互环境，写操作/命令执行默认拒绝)\033[0m")
        return "no", ""
    if name == "run_command":
        title, content = _command_preview(args)
        always = "本会话总是允许 run_command（不再逐条确认）"
    elif name == "write_file":
        title, content = _write_preview(args)
        always = "本会话总是允许 write_file（仍会备份并做语法检查）"
    elif name == "table":
        title, content = _table_preview(args)
        always = "本会话总是允许 table（导出前仍检查目标不存在）"
    else:
        title, content = f"调用工具 {name}", [("meta", _brief_args(args, 400))]
        always = f"本会话总是允许 {name}"
    _draw_box(title, content)
    opts = ["允许本次", always, "拒绝并说明原因"]
    try:
        idx = _pick(opts, 0)
    except KeyboardInterrupt:
        print()
        idx = None
    except Exception:
        idx = None
    if idx is None:
        print("  " + _c("2", "已取消（视为拒绝）"))
        return "no", ""
    if idx == 0:
        print("  " + _c("32", "✓ 已允许本次"))
        return "yes", ""
    if idx == 1:
        state.setdefault("tool_allow", set()).add(name)
        print("  " + _c("32", f"✓ 本会话将自动允许 {name}"))
        return "always", ""
    print("  " + _c("31", "✗ 已拒绝"))
    reason = ""
    try:
        reason = input("  拒绝原因（可留空，模型会看到）：").strip()
    except (EOFError, KeyboardInterrupt):
        print()
    return "no", reason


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
    need_confirm = spec["confirm"](args) if callable(spec.get("confirm")) else spec.get("confirm")
    if need_confirm:
        decision, reason = _confirm_tool(name, args)
        if decision == "no":
            print("\033[2m    (已拒绝)\033[0m")
            msg = ("[用户拒绝该工具调用。不要立即换一条命令重试同一目的；"
                   "先用中文解释原因并给出替代方案或询问用户。]")
            if reason:
                msg += f"；用户说明：{reason}"
            return msg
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
