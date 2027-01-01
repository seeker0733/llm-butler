"""文档读取：PDF / Word / Excel / PPT 等二进制文档转纯文本（多级兜底）与环境体检。

设计原则：
- 优先用专门的库（PyMuPDF、python-docx、openpyxl、python-pptx），读到的结构最完整；
- 缺库时用内置 zipfile 解 OOXML（.docx/.xlsx/.pptx 本质是 zip + XML）或 macOS 自带
  textutil 兜底，保证"没有装库也能读"；
- 再缺就抛 DocError，消息里带可执行的安装命令（针对当前解释器 sys.executable）；
- 每次调用都重新探测（不缓存），这样会话中途装上的库下一次调用就能用上。
"""
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET


MAX_DOC_BYTES = 300 * 1024 * 1024   # 单个文档大小上限
SUBPROCESS_TIMEOUT = 120            # textutil / libreoffice / pdftotext 超时秒数
MAX_SHEET_ROWS = 500                # 每个工作表最多读取的行数
MAX_SHEET_COLS = 60                 # 每个工作表最多读取的列数
MAX_SLIDES_FALLBACK = 200           # 兜底解析 pptx 时最多读取的幻灯片数


DOC_EXTS = (".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".rtf", ".odt", ".ods", ".odp")


_PIP = f"{shlex.quote(sys.executable)} -m pip install"


INSTALL_HINTS = {
    "fitz": f"{_PIP} pymupdf",
    "pdfplumber": f"{_PIP} pdfplumber",
    "pypdf": f"{_PIP} pypdf",
    "pdftotext": "brew install poppler",
    "docx": f"{_PIP} python-docx",
    "openpyxl": f"{_PIP} openpyxl",
    "pptx": f"{_PIP} python-pptx",
    "libreoffice": "brew install --cask libreoffice",
    "textutil": "（macOS 自带）",
    "zipfile": "（Python 内置，无需安装）",
}

TOOL_KIND = {
    "fitz": "mod", "pdfplumber": "mod", "pypdf": "mod", "pdftotext": "bin",
    "docx": "mod", "openpyxl": "mod", "pptx": "mod",
    "textutil": "bin", "libreoffice": "bin", "zipfile": "builtin",
}

TOOL_LABEL = {
    "fitz": "PyMuPDF (fitz)", "pdfplumber": "pdfplumber", "pypdf": "pypdf", "pdftotext": "pdftotext (poppler)",
    "docx": "python-docx", "openpyxl": "openpyxl", "pptx": "python-pptx",
    "textutil": "textutil", "libreoffice": "libreoffice", "zipfile": "内置 zip/XML 解析",
}

FORMATS = [
    {"key": "pdf", "label": "PDF", "exts": ".pdf",
     "primary": ["fitz", "pdfplumber", "pypdf", "pdftotext"], "fallback": [],
     "install": ["fitz", "pdftotext"], "note": ""},
    {"key": "docx", "label": "Word", "exts": ".docx",
     "primary": ["docx"], "fallback": ["zipfile", "textutil"],
     "install": ["docx"], "note": ""},
    {"key": "xlsx", "label": "Excel", "exts": ".xlsx",
     "primary": ["openpyxl"], "fallback": ["zipfile"],
     "install": ["openpyxl"], "note": "兜底不含合并单元格、公式计算等细节"},
    {"key": "pptx", "label": "PPT", "exts": ".pptx",
     "primary": ["pptx"], "fallback": ["zipfile"],
     "install": ["pptx"], "note": "兜底不含备注页与版式信息"},
    {"key": "doc", "label": "旧Word", "exts": ".doc/.rtf/.odt",
     "primary": ["textutil", "libreoffice"], "fallback": [],
     "install": ["libreoffice"], "note": "textutil 为 macOS 自带；非 macOS 需 libreoffice"},
    {"key": "xls", "label": "旧表格", "exts": ".xls/.ods",
     "primary": ["libreoffice"], "fallback": [],
     "install": ["libreoffice"], "note": "经 libreoffice 转 csv，仅第一个工作表"},
    {"key": "ppt", "label": "旧PPT", "exts": ".ppt/.odp",
     "primary": ["libreoffice"], "fallback": [],
     "install": ["libreoffice"], "note": "经 libreoffice 转 PDF 后提取文本"},
]


class DocError(Exception):
    """文档无法读取（缺少工具 / 加密 / 损坏 / 参数错误）；消息里带可操作的建议。"""


# ---------------------------------------------------------------- 探测

def _has_mod(name):
    """当前解释器里能否导入某个模块（会话中途 pip 安装后也能立刻发现）。"""
    try:
        if importlib.util.find_spec(name) is not None:
            return True
        importlib.invalidate_caches()
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _has_bin(name):
    return shutil.which(name) is not None


def _tool_ok(name):
    kind = TOOL_KIND.get(name, "bin")
    if kind == "builtin":
        return True
    if kind == "mod":
        return _has_mod(name)
    return _has_bin(name)


def probe():
    """按格式族检测环境，返回列表（每项一个格式族），供 /docs 展示与测试：
    {"key","label","exts","status": "ok"|"fallback"|"missing", "best": 主工具名或 None,
     "fallback": [可用兜底名], "install": [缺失主工具的安装命令], "note": 说明}"""
    out = []
    for fmt in FORMATS:
        primary_ok = [n for n in fmt["primary"] if _tool_ok(n)]
        fallback_ok = [n for n in fmt["fallback"] if _tool_ok(n)]
        if primary_ok:
            status = "ok"
        elif fallback_ok:
            status = "fallback"
        else:
            status = "missing"
        install = [INSTALL_HINTS.get(n, n) for n in fmt["install"] if not _tool_ok(n)]
        out.append({
            "key": fmt["key"], "label": fmt["label"], "exts": fmt["exts"],
            "status": status, "best": primary_ok[0] if primary_ok else None,
            "fallback": [TOOL_LABEL.get(n, n) for n in fallback_ok],
            "primary_ok": primary_ok, "install": install, "note": fmt["note"],
        })
    return out


def is_document(path):
    """扩展名是否属于文档类型（需要转换才能读）。"""
    return os.path.splitext(str(path or ""))[1].lower() in DOC_EXTS


# ---------------------------------------------------------------- 公共小工具

def _parse_range(spec, total, what="页"):
    """把 '1-3,5' 解析成 0 起的下标列表；None/空/all → 全部。越界忽略，非法抛 DocError。"""
    if total <= 0:
        return []
    s = str(spec or "").strip()
    if not s or s.lower() in ("all", "*", "全部"):
        return list(range(total))
    out = []
    for tok in re.split(r"[,，\s]+", s):
        if not tok:
            continue
        m = re.match(r"^(\d+)(?:-(\d+))?$", tok)
        if not m:
            raise DocError(f"{what}码范围写法不对：{spec!r}（示例：'1-3,5'）")
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        if a > b:
            a, b = b, a
        for n in range(a, b + 1):
            if 1 <= n <= total and (n - 1) not in out:
                out.append(n - 1)
    if not out:
        raise DocError(f"{what}码超出范围：{spec!r}（共 {total} {what}）")
    return sorted(out)


def _span_text(nos, total, unit="页"):
    """描述读到的范围：'共 12 页' 或 '共 12 页，已读第 3-5 页'。"""
    if not nos:
        return f"共 {total} {unit}"
    if len(nos) == total and nos[0] == 1 and nos[-1] == total:
        return f"共 {total} {unit}"
    if len(nos) == 1:
        return f"共 {total} {unit}，已读第 {nos[0]} {unit}"
    return f"共 {total} {unit}，已读第 {nos[0]}-{nos[-1]} {unit}（{len(nos)} {unit}）"


def _finish(text, max_chars, fmt, tool, detail, hints=None):
    text = (text or "").strip("\n")
    truncated = False
    if len(text) > max_chars:
        text = text[:max_chars]
        truncated = True
    hints = list(hints or [])
    if not text.strip():
        hints.append("没有提取到文本内容（可能是空文档、图片型内容或扫描件）")
    return text, {"format": fmt, "tool": tool, "detail": detail,
                  "truncated": truncated, "hints": hints}


def _run(cmd, timeout=SUBPROCESS_TIMEOUT):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


# ---------------------------------------------------------------- PDF

def _pdf_fitz(p, spec, max_chars):
    import fitz
    doc = fitz.open(p)
    try:
        if getattr(doc, "needs_pass", False):
            raise DocError("PDF 已加密，需要密码才能读取")
        total = doc.page_count
        idx = _parse_range(spec, total, "页")
        pages, acc, partial = [], 0, False
        for i in idx:
            t = doc.load_page(i).get_text("text") or ""
            pages.append((i + 1, t))
            acc += len(t)
            if acc >= max_chars:
                partial = True
                break
        return pages, total, partial
    finally:
        doc.close()


def _pdf_pdfplumber(p, spec, max_chars):
    import pdfplumber
    with pdfplumber.open(p) as pdf:
        total = len(pdf.pages)
        idx = _parse_range(spec, total, "页")
        pages, acc, partial = [], 0, False
        for i in idx:
            t = pdf.pages[i].extract_text() or ""
            pages.append((i + 1, t))
            acc += len(t)
            if acc >= max_chars:
                partial = True
                break
        return pages, total, partial


def _pdf_pypdf(p, spec, max_chars):
    from pypdf import PdfReader
    reader = PdfReader(p)
    if getattr(reader, "is_encrypted", False):
        try:
            reader.decrypt("")
        except Exception:
            raise DocError("PDF 已加密，需要密码才能读取")
    total = len(reader.pages)
    idx = _parse_range(spec, total, "页")
    pages, acc, partial = [], 0, False
    for i in idx:
        t = reader.pages[i].extract_text() or ""
        pages.append((i + 1, t))
        acc += len(t)
        if acc >= max_chars:
            partial = True
            break
    return pages, total, partial


def _pdf_pdftotext(p, spec, max_chars):
    r = _run(["pdftotext", "-layout", p, "-"])
    if r.returncode != 0:
        raise DocError(f"pdftotext 失败：{(r.stderr or '').strip()[:200]}")
    chunks = r.stdout.split("\f")
    if chunks and not chunks[-1].strip():
        chunks.pop()
    total = len(chunks)
    idx = _parse_range(spec, total, "页")
    pages, acc, partial = [], 0, False
    for i in idx:
        t = chunks[i]
        pages.append((i + 1, t))
        acc += len(t)
        if acc >= max_chars:
            partial = True
            break
    return pages, total, partial


def _extract_pdf(p, max_chars, pages_spec):
    backends = [
        ("fitz", _has_mod("fitz"), _pdf_fitz),
        ("pdfplumber", _has_mod("pdfplumber"), _pdf_pdfplumber),
        ("pypdf", _has_mod("pypdf"), _pdf_pypdf),
        ("pdftotext", _has_bin("pdftotext"), _pdf_pdftotext),
    ]
    errors = []
    for name, ok, fn in backends:
        if not ok:
            continue
        try:
            page_list, total, partial = fn(p, pages_spec, max_chars)
        except DocError:
            raise
        except Exception as e:
            errors.append(f"{TOOL_LABEL.get(name, name)}: {type(e).__name__}: {e}")
            continue
        parts, acc, truncated = [], 0, partial
        for no, t in page_list:
            t = (t or "").strip()
            chunk = f"[第 {no} 页]\n{t}" if total > 1 else t
            if acc + len(chunk) > max_chars:
                chunk = chunk[: max(0, max_chars - acc)]
                truncated = True
            if chunk:
                parts.append(chunk)
                acc += len(chunk) + 2
            if truncated:
                break
        text = "\n\n".join(parts)
        hints = []
        if not text.strip():
            hints.append("未提取到文本：可能是扫描件/图片型 PDF（没有文本层）。可自行 OCR 后再读"
                         "（如 brew install tesseract-lang ocrmypdf），或换用可复制文字的版本。")
        nos = [no for no, _ in page_list]
        detail = _span_text(nos, total, "页")
        text, info = _finish(text, max_chars, "PDF", TOOL_LABEL.get(name, name), detail, hints)
        info["truncated"] = info["truncated"] or truncated
        return text, info
    if errors:
        raise DocError("PDF 解析失败：" + "；".join(errors[:3])
                       + f"（可尝试安装 PyMuPDF：{INSTALL_HINTS['fitz']}）")
    raise DocError("没有可用的 PDF 解析工具，请安装其一：\n  "
                   + "\n  ".join(INSTALL_HINTS[x] for x in ("fitz", "pdftotext", "pdfplumber")))


# ---------------------------------------------------------------- Word (.docx)

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _w_para_text(p_el):
    out = []
    for node in p_el.iter():
        if node.tag == _W + "t":
            out.append(node.text or "")
        elif node.tag == _W + "tab":
            out.append("\t")
        elif node.tag in (_W + "br", _W + "cr"):
            out.append("\n")
    return "".join(out)


def _docx_python_docx(p):
    import docx
    d = docx.Document(p)
    parts = []
    if hasattr(d, "iter_inner_content"):
        items = list(d.iter_inner_content())
    else:
        items = list(d.paragraphs) + list(d.tables)
    for it in items:
        if hasattr(it, "rows"):                      # 表格
            for row in it.rows:
                cells = [" ".join((c.text or "").split()) for c in row.cells]
                if any(cells):
                    parts.append(" | ".join(cells))
            continue
        t = (it.text or "").strip()
        if not t:
            continue
        style = (getattr(getattr(it, "style", None), "name", "") or "")
        m = re.match(r"(?i)heading\s*(\d)", style)
        if m:
            parts.append("#" * min(6, max(1, int(m.group(1)))) + " " + t)
        else:
            parts.append(t)
    return "\n".join(parts)


def _docx_zip(p):
    with zipfile.ZipFile(p) as z:
        if "word/document.xml" not in z.namelist():
            raise DocError("不是有效的 .docx（缺少 word/document.xml）")
        root = ET.fromstring(z.read("word/document.xml"))
    body = root.find(_W + "body")
    if body is None:
        return ""
    parts = []
    for el in list(body):
        if el.tag == _W + "p":
            parts.append(_w_para_text(el))
        elif el.tag == _W + "tbl":
            for tr in el.findall(_W + "tr"):
                cells = []
                for tc in tr.findall(_W + "tc"):
                    cells.append(" ".join(" ".join(_w_para_text(pp) for pp in tc.findall(_W + "p")).split()))
                if any(cells):
                    parts.append(" | ".join(cells))
    return "\n".join(x for x in parts if x is not None)


def _textutil(p):
    r = _run(["textutil", "-convert", "txt", "-stdout", p])
    if r.returncode != 0:
        raise DocError(f"textutil 转换失败：{(r.stderr or '').strip()[:200]}")
    return r.stdout


def _extract_docx(p, max_chars):
    errors = []
    if _has_mod("docx"):
        try:
            return _finish(_docx_python_docx(p), max_chars, "Word", "python-docx", "段落与表格")
        except DocError:
            raise
        except Exception as e:
            errors.append(f"python-docx: {type(e).__name__}: {e}")
    try:
        text = _docx_zip(p)
        hint = (f"未安装 python-docx，已用内置 zip/XML 解析兜底（批注、文本框等可能缺失）；"
                f"安装后更完整：{INSTALL_HINTS['docx']}")
        return _finish(text, max_chars, "Word", "内置 zip/XML 解析", "段落与表格（兜底）", [hint])
    except DocError:
        raise
    except Exception as e:
        errors.append(f"zip/XML: {type(e).__name__}: {e}")
    if _has_bin("textutil"):
        try:
            return _finish(_textutil(p), max_chars, "Word", "textutil", "macOS 自带转换")
        except DocError:
            raise
        except Exception as e:
            errors.append(f"textutil: {type(e).__name__}: {e}")
    raise DocError("无法解析 .docx：" + "；".join(errors) + f"。可安装：{INSTALL_HINTS['docx']}")


# ---------------------------------------------------------------- Excel (.xlsx)

_SS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKGREL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _pick_sheets(names, spec):
    """按名称或 1 起序号挑选工作表，返回名字列表。"""
    s = str(spec or "").strip()
    if not s or s.lower() in ("all", "*", "全部"):
        return list(names)
    out = []
    for tok in re.split(r"[,，\s]+", s):
        if not tok:
            continue
        if tok in names:
            if tok not in out:
                out.append(tok)
            continue
        if re.match(r"^\d+$", tok):
            i = int(tok) - 1
            if 0 <= i < len(names):
                if names[i] not in out:
                    out.append(names[i])
                continue
        raise DocError(f"找不到工作表 {tok!r}（可用：{'、'.join(names)}）")
    return out or list(names)


def _cell_str(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return " ".join(str(v).split())


def _xlsx_openpyxl(p, sheets_spec, max_chars):
    import openpyxl
    wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    try:
        names = list(wb.sheetnames)
        chosen = _pick_sheets(names, sheets_spec)
        parts, acc, truncated = [], 0, False
        for name in chosen:
            ws = wb[name]
            rows = []
            for n, row in enumerate(ws.iter_rows(values_only=True), 1):
                if n > MAX_SHEET_ROWS:
                    rows.append(f"…（超过 {MAX_SHEET_ROWS} 行，已截断）")
                    truncated = True
                    break
                cells = [_cell_str(v) for v in list(row)[:MAX_SHEET_COLS]]
                while cells and cells[-1] == "":
                    cells.pop()
                if not cells:
                    continue
                line = " | ".join(cells)
                rows.append(line)
                acc += len(line) + 1
                if acc >= max_chars:
                    truncated = True
                    break
            dim = f"{getattr(ws, 'max_row', None) or '?'} 行 × {getattr(ws, 'max_column', None) or '?'} 列"
            parts.append(f"## 工作表：{name}（{dim}）\n" + "\n".join(rows))
            if acc >= max_chars:
                break
        detail = f"{len(names)} 个工作表" + ("" if len(chosen) == len(names) else f"，已读：{'、'.join(chosen)}")
        text, info = _finish("\n\n".join(parts), max_chars, "Excel", "openpyxl", detail)
        info["truncated"] = info["truncated"] or truncated
        return text, info
    finally:
        wb.close()


def _col_index(ref):
    """'BC12' → 54（0 起的列号）。"""
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return max(0, n - 1)


def _xlsx_zip(p, sheets_spec, max_chars):
    with zipfile.ZipFile(p) as z:
        names = set(z.namelist())
        if "xl/workbook.xml" not in names:
            raise DocError("不是有效的 .xlsx（缺少 xl/workbook.xml）")
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall(_SS + "si"):
                shared.append("".join(t.text or "" for t in si.iter(_SS + "t")))
        rel_map = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            for rel in rels.findall(_PKGREL + "Relationship"):
                rel_map[rel.get("Id")] = rel.get("Target") or ""
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        sheets = []
        for sh in wb.iter(_SS + "sheet"):
            rid = sh.get(_REL + "id")
            target = rel_map.get(rid, "")
            if target.startswith("/"):
                path = target.lstrip("/")
            elif target:
                path = "xl/" + target
            else:
                path = ""
            sheets.append((sh.get("name") or f"Sheet{len(sheets) + 1}", path))
        all_names = [n for n, _ in sheets]
        chosen = _pick_sheets(all_names, sheets_spec)
        parts, acc, truncated = [], 0, False
        for name, path in sheets:
            if name not in chosen:
                continue
            if not path or path not in names:
                parts.append(f"## 工作表：{name}\n（无法定位工作表数据 {path}）")
                continue
            root = ET.fromstring(z.read(path))
            rows, total_rows = [], 0
            for row in root.iter(_SS + "row"):
                total_rows += 1
                if total_rows > MAX_SHEET_ROWS:
                    rows.append(f"…（超过 {MAX_SHEET_ROWS} 行，已截断）")
                    truncated = True
                    break
                cells = {}
                for c in row.findall(_SS + "c"):
                    col = _col_index(c.get("r") or "")
                    if col >= MAX_SHEET_COLS:
                        continue
                    t = c.get("t")
                    v = c.find(_SS + "v")
                    if t == "s":
                        try:
                            val = shared[int(v.text)] if v is not None and v.text else ""
                        except (ValueError, IndexError):
                            val = ""
                    elif t == "inlineStr":
                        val = "".join(x.text or "" for x in c.iter(_SS + "t"))
                    elif t == "b":
                        val = "TRUE" if (v is not None and v.text == "1") else "FALSE"
                    else:
                        val = v.text if v is not None and v.text else ""
                    cells[col] = " ".join(str(val).split())
                if not cells:
                    continue
                width = max(cells) + 1
                line = " | ".join(cells.get(i, "") for i in range(width))
                rows.append(line)
                acc += len(line) + 1
                if acc >= max_chars:
                    truncated = True
                    break
            parts.append(f"## 工作表：{name}（{total_rows} 行）\n" + "\n".join(rows))
            if acc >= max_chars:
                break
        detail = f"{len(all_names)} 个工作表" + ("" if len(chosen) == len(all_names) else f"，已读：{'、'.join(chosen)}")
        text = "\n\n".join(parts)
        hint = (f"未安装 openpyxl，已用内置 zip/XML 解析兜底（合并单元格、公式计算值、日期格式等可能不完整）；"
                f"安装后更完整：{INSTALL_HINTS['openpyxl']}")
        text, info = _finish(text, max_chars, "Excel", "内置 zip/XML 解析", detail, [hint])
        info["truncated"] = info["truncated"] or truncated
        return text, info


def _extract_xlsx(p, max_chars, sheets_spec):
    errors = []
    if _has_mod("openpyxl"):
        try:
            return _xlsx_openpyxl(p, sheets_spec, max_chars)
        except DocError:
            raise
        except Exception as e:
            errors.append(f"openpyxl: {type(e).__name__}: {e}")
    try:
        return _xlsx_zip(p, sheets_spec, max_chars)
    except DocError:
        raise
    except Exception as e:
        errors.append(f"zip/XML: {type(e).__name__}: {e}")
    raise DocError("无法解析 .xlsx：" + "；".join(errors) + f"。可安装：{INSTALL_HINTS['openpyxl']}")


# ---------------------------------------------------------------- PPT (.pptx)

_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def _pptx_python_pptx(p, slides_spec, max_chars):
    from pptx import Presentation
    prs = Presentation(p)
    slides = list(prs.slides)
    total = len(slides)
    idx = _parse_range(slides_spec, total, "页")
    parts = []
    for i in idx:
        slide = slides[i]
        lines = [f"## 幻灯片 {i + 1}"]
        for shape in slide.shapes:
            if getattr(shape, "has_table", False) and shape.has_table:
                for row in shape.table.rows:
                    cells = [" ".join(cell.text.split()) for cell in row.cells]
                    if any(cells):
                        lines.append(" | ".join(cells))
            elif getattr(shape, "has_text_frame", False) and shape.has_text_frame:
                t = (shape.text_frame.text or "").strip()
                if t:
                    lines.append(t)
        try:
            notes = (slide.notes_slide.notes_text_frame.text or "").strip()
            if notes:
                lines.append("备注：" + notes)
        except Exception:
            pass
        parts.append("\n".join(lines))
    detail = _span_text([i + 1 for i in idx], total, "页")
    return _finish("\n\n".join(parts), max_chars, "PPT", "python-pptx", detail)


def _pptx_zip(p, slides_spec, max_chars):
    with zipfile.ZipFile(p) as z:
        names = [n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)]
        if not names:
            raise DocError("不是有效的 .pptx（没有 ppt/slides/slideN.xml）")
        names.sort(key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
        total = len(names)
        idx = _parse_range(slides_spec, total, "页")
        parts = []
        for i in idx[:MAX_SLIDES_FALLBACK]:
            root = ET.fromstring(z.read(names[i]))
            paras = []
            for para in root.iter(_A + "p"):
                txt = "".join(t.text or "" for t in para.iter(_A + "t"))
                if txt.strip():
                    paras.append(txt)
            # 用文件名里的幻灯片编号（slideN.xml 的 N），与 PowerPoint 显示的页码一致
            num = int(re.search(r"(\d+)\.xml$", names[i]).group(1))
            parts.append(f"## 幻灯片 {num}\n" + "\n".join(paras))
        detail = _span_text([i + 1 for i in idx], total, "页")
        hint = (f"未安装 python-pptx，已用内置 zip/XML 解析兜底（备注页、表格结构等可能缺失）；"
                f"安装后更完整：{INSTALL_HINTS['pptx']}")
        return _finish("\n\n".join(parts), max_chars, "PPT", "内置 zip/XML 解析", detail, [hint])


def _extract_pptx(p, max_chars, slides_spec):
    errors = []
    if _has_mod("pptx"):
        try:
            return _pptx_python_pptx(p, slides_spec, max_chars)
        except DocError:
            raise
        except Exception as e:
            errors.append(f"python-pptx: {type(e).__name__}: {e}")
    try:
        return _pptx_zip(p, slides_spec, max_chars)
    except DocError:
        raise
    except Exception as e:
        errors.append(f"zip/XML: {type(e).__name__}: {e}")
    raise DocError("无法解析 .pptx：" + "；".join(errors) + f"。可安装：{INSTALL_HINTS['pptx']}")


# ---------------------------------------------------------------- 旧格式（.doc/.rtf/.odt/.xls/.ppt）

def _libreoffice_convert(p, target, out_ext):
    """用 libreoffice 无头转换，返回输出文件路径（在临时目录里，调用方负责清理）。"""
    tmp = tempfile.mkdtemp(prefix="q4doc-")
    try:
        r = _run(["soffice", "--headless", "--convert-to", target, "--outdir", tmp, p])
        if r.returncode != 0:
            raise DocError(f"libreoffice 转换失败：{(r.stderr or '').strip()[:200]}")
        stem = os.path.splitext(os.path.basename(p))[0]
        out = os.path.join(tmp, stem + out_ext)
        if not os.path.isfile(out):
            cands = [f for f in os.listdir(tmp) if f.lower().endswith(out_ext)]
            if not cands:
                raise DocError("libreoffice 没有生成输出文件")
            out = os.path.join(tmp, cands[0])
        return out, tmp
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def _extract_legacy_text(p, ext, max_chars):
    errors = []
    label = {".doc": "Word(旧)", ".rtf": "RTF", ".odt": "ODT"}.get(ext, ext)
    if _has_bin("textutil"):
        try:
            return _finish(_textutil(p), max_chars, label, "textutil", "macOS 自带转换")
        except DocError:
            raise
        except Exception as e:
            errors.append(f"textutil: {type(e).__name__}: {e}")
    if _has_bin("libreoffice") or _has_bin("soffice"):
        out, tmp = _libreoffice_convert(p, "txt:Text", ".txt")
        try:
            with open(out, encoding="utf-8", errors="replace") as f:
                text = f.read()
            return _finish(text, max_chars, label, "libreoffice", "libreoffice 无头转换")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    raise DocError(f"无法读取 {ext}：需要 macOS 自带的 textutil 或 libreoffice。"
                   f"安装：{INSTALL_HINTS['libreoffice']}" + ("；" + "；".join(errors) if errors else ""))


def _extract_legacy_sheet(p, ext, max_chars):
    label = {".xls": "Excel(旧)", ".ods": "ODS"}.get(ext, ext)
    if not (_has_bin("libreoffice") or _has_bin("soffice")):
        raise DocError(f"无法读取 {ext}：需要 libreoffice（或先用 Excel 另存为 .xlsx）。"
                       f"安装：{INSTALL_HINTS['libreoffice']}")
    out, tmp = _libreoffice_convert(p, "csv", ".csv")
    try:
        with open(out, encoding="utf-8", errors="replace") as f:
            text = f.read()
        text, info = _finish(text, max_chars, label, "libreoffice", "仅第一个工作表（csv）")
        info["hints"].append("旧格式 .xls/.ods 经 libreoffice 转 csv 只取第一个工作表；需要全部工作表可先另存为 .xlsx")
        return text, info
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _extract_legacy_slides(p, ext, max_chars):
    label = {".ppt": "PPT(旧)", ".odp": "ODP"}.get(ext, ext)
    if not (_has_bin("libreoffice") or _has_bin("soffice")):
        raise DocError(f"无法读取 {ext}：需要 libreoffice（或先另存为 .pptx）。"
                       f"安装：{INSTALL_HINTS['libreoffice']}")
    out, tmp = _libreoffice_convert(p, "pdf", ".pdf")
    try:
        text, info = _extract_pdf(out, max_chars, None)
        info["format"] = label
        info["tool"] = "libreoffice → " + info["tool"]
        info["hints"] = list(info.get("hints") or []) + ["旧格式经 libreoffice 转 PDF 后再提取文本"]
        return text, info
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 入口

def extract(path, max_chars=20000, pages=None, sheets=None, slides=None):
    """把文档转成纯文本。返回 (text, info)；无法读取时抛 DocError（消息含安装建议）。
    info: {"format","tool","detail","truncated","hints"}"""
    p = os.path.expanduser(str(path or ""))
    if not p:
        raise DocError("path 不能为空")
    if os.path.isdir(p):
        raise DocError(f"这是目录不是文件：{p}")
    if not os.path.isfile(p):
        raise DocError(f"文件不存在：{path}")
    ext = os.path.splitext(p)[1].lower()
    if ext not in DOC_EXTS:
        raise DocError(f"不支持的文档类型：{ext or '（无扩展名）'}；支持：{' '.join(DOC_EXTS)}")
    size = os.path.getsize(p)
    if size == 0:
        raise DocError("文件为空（0 字节）")
    if size > MAX_DOC_BYTES:
        raise DocError(f"文件过大（{size / 1048576:.1f}MB，上限 {MAX_DOC_BYTES // 1048576}MB）")
    try:
        max_chars = max(200, int(max_chars))
    except (TypeError, ValueError):
        max_chars = 20000
    if ext == ".pdf":
        return _extract_pdf(p, max_chars, pages)
    if ext == ".docx":
        return _extract_docx(p, max_chars)
    if ext == ".xlsx":
        return _extract_xlsx(p, max_chars, sheets)
    if ext == ".pptx":
        return _extract_pptx(p, max_chars, slides)
    if ext in (".doc", ".rtf", ".odt"):
        return _extract_legacy_text(p, ext, max_chars)
    if ext in (".xls", ".ods"):
        return _extract_legacy_sheet(p, ext, max_chars)
    if ext in (".ppt", ".odp"):
        return _extract_legacy_slides(p, ext, max_chars)
    raise DocError(f"不支持的文档类型：{ext}")
