"""表格汇总：CSV / TSV / XLSX / XLSM / ODS / XLS 读取、筛选分组统计与导出新 .xlsx / .csv。

设计原则：
- 只读分析（overview / query）免确认；导出（export）只写尚不存在的新文件，绝不覆盖原表；
- .xlsx/.xlsm 读优先 openpyxl，缺库时用内置 zip/XML 兜底；.ods 用内置 zip/XML 直读；
  .xls 为旧二进制格式，借本机 LibreOffice 无头转 .xlsx 后读取（与 docs.py 一致）；
- .xlsx 写用内置最小 OOXML 生成器（inlineStr + 数值单元格），零第三方依赖；
- 只写单元格值，不含样式、公式、合并单元格与多工作表。
"""
import csv
import io
import os
import re
import shutil
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

from . import docs


MAX_ROWS = 100_000           # 单个工作表最多读取的数据行
MAX_COLS = 200               # 单个工作表最多读取的列
MAX_EXPORT_ROWS = 20_000     # 导出结果最多行数
MAX_OUTPUT_CHARS = 12_000    # 单次返回文本上限
PREVIEW_ROWS = 5             # overview 与确认框预览行数
PREVIEW_SCAN_ROWS = 2_000    # 确认框预览最多扫描的源数据行（避免大表确认前卡顿）

FILTER_OPS = ("=", "!=", ">", ">=", "<", "<=", "contains", "empty", "not_empty")
AGGS = ("sum", "count", "avg", "min", "max")
OP_ALIAS = {"==": "=", "eq": "=", "ne": "!=", "包含": "contains", "为空": "empty", "非空": "not_empty"}

_SS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_PKGREL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_ODS_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
_ODS_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
_ODS_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
_NUM_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")
_FILTER_STR_RE = re.compile(r"^\s*(.+?)\s*(>=|<=|!=|==|=|>|<|contains|为空|非空|包含)\s*(.*?)\s*$")


class TableError(Exception):
    """表格读取 / 计算 / 导出失败（消息可直接回传给模型）。"""


class Sheet:
    """一张二维表：表头 + 字符串化的行。"""

    def __init__(self, name, headers, rows):
        self.name = name
        self.headers = list(headers)
        self.rows = [list(r) for r in rows]

    @property
    def width(self):
        return len(self.headers)

    @property
    def height(self):
        return len(self.rows)

    def index(self):
        return {h: i for i, h in enumerate(self.headers)}


def _cell_str(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _col_letter(i):
    """0 起列号 → Excel 列字母（0→A, 26→AA）。"""
    s, i = "", i + 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _num(v):
    """把单元格转成数值；非数值返回 None。"""
    s = str(v if v is not None else "").strip()
    if not s or s.startswith(("=", "+", "@")):
        return None
    s = s.replace(",", "").replace("¥", "").replace("￥", "").replace("%", "")
    try:
        return float(s)
    except ValueError:
        return None


def _unique_headers(raw):
    """把首行整理成非空、不重复的表头。"""
    seen, out = {}, []
    for i, h in enumerate(raw):
        name = " ".join(str(h or "").split()) or f"列{i + 1}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        out.append(name)
    return out


def _pad_rows(rows, width):
    out = []
    for r in rows:
        r = list(r[:width])
        if len(r) < width:
            r += [""] * (width - len(r))
        out.append(r)
    return out


def _drop_trailing_blanks(rows):
    """去掉末尾整行皆空的行（Excel 格式化尾随空行 / CSV 末尾空行），保留中间空行。"""
    out = list(rows)
    while out and not any(str(v).strip() for v in out[-1]):
        out.pop()
    return out


def _read_delimited(path, delim, max_rows=MAX_ROWS):
    with open(path, "rb") as f:
        raw = f.read()
    if b"\x00" in raw[:8192]:
        raise TableError("这是二进制文件，不是 CSV/TSV")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("gbk")
        except UnicodeDecodeError as e:
            raise TableError(f"无法识别文本编码（已尝试 UTF-8 / GBK）：{e}")
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    try:
        head = next(reader)
    except StopIteration:
        raise TableError("表格为空（没有表头）")
    headers = _unique_headers(head[:MAX_COLS])
    rows = []
    for row in reader:
        if len(rows) >= max_rows:
            break
        rows.append([_cell_str(x).strip() for x in row[:len(headers)]])
    return Sheet(os.path.basename(path), headers, _drop_trailing_blanks(_pad_rows(rows, len(headers))))


def _xlsx_sheet_list(z):
    """从 .xlsx zip 中读出 [(工作表名, zip 内路径)] 与 sharedStrings。"""
    names = set(z.namelist())
    if "xl/workbook.xml" not in names:
        raise TableError("不是有效的 .xlsx（缺少 xl/workbook.xml）")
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
        target = rel_map.get(sh.get(_REL + "id"), "")
        if target.startswith("/"):
            path = target.lstrip("/")
        elif target:
            path = "xl/" + target
        else:
            path = ""
        sheets.append((sh.get("name") or f"Sheet{len(sheets) + 1}", path))
    return sheets, shared, names


def _read_xlsx_zip(path, sheet=None, max_rows=MAX_ROWS):
    with zipfile.ZipFile(path) as z:
        sheets, shared, names = _xlsx_sheet_list(z)
        chosen = _pick_sheet([n for n, _ in sheets], sheet)
        target = dict(sheets)[chosen]
        if not target or target not in names:
            raise TableError(f"无法定位工作表 {chosen} 的数据：{target}")
        root = ET.fromstring(z.read(target))
        grid, data_rows = [], 0
        for row in root.iter(_SS + "row"):
            if data_rows >= max_rows + 1:
                break
            cells = {}
            col = 0
            for c in row.findall(_SS + "c"):
                ref = c.get("r") or ""
                m = re.match(r"([A-Za-z]+)", ref)
                col = docs._col_index(ref) if m else col
                if col >= MAX_COLS:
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
                cells[col] = " ".join(_cell_str(val).split())
                col += 1
            if cells:
                grid.append([cells.get(i, "") for i in range(max(cells) + 1)])
            else:
                grid.append([])
            data_rows += 1
        if not grid:
            raise TableError(f"工作表 {chosen} 为空")
        headers = _unique_headers(grid[0][:MAX_COLS])
        rows = _drop_trailing_blanks(_pad_rows(grid[1:], len(headers)))
        return Sheet(chosen, headers, rows)


def _read_xlsx_openpyxl(path, sheet=None, max_rows=MAX_ROWS):
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        names = wb.sheetnames
        chosen = _pick_sheet(names, sheet)
        ws = wb[chosen]
        grid = []
        for row in ws.iter_rows(max_row=max_rows + 1, max_col=MAX_COLS, values_only=True):
            grid.append([_cell_str(v).strip() for v in row])
            if len(grid) > max_rows:
                break
        if not grid:
            raise TableError(f"工作表 {chosen} 为空")
        headers = _unique_headers(grid[0])
        return Sheet(chosen, headers, _drop_trailing_blanks(_pad_rows(grid[1:], len(headers))))
    finally:
        wb.close()


def _pick_sheet(names, spec):
    if not names:
        raise TableError("文件里没有工作表")
    if spec is None or str(spec).strip() == "":
        return names[0]
    s = str(spec).strip()
    if s.isdigit():
        idx = int(s) - 1
        if 0 <= idx < len(names):
            return names[idx]
        raise TableError(f"工作表序号 {spec} 越界（共 {len(names)} 个：{'、'.join(names)}）")
    if s in names:
        return s
    raise TableError(f"找不到工作表 {spec}（可用：{'、'.join(names)}）")


def _ods_repeat(el, name):
    try:
        return max(1, int(el.get(_ODS_TABLE + name) or 1))
    except ValueError:
        return 1


def _ods_cell_str(cell):
    """从 ODS 单元格取文本/数值；优先原始数值，避免千分位等显示格式影响计算。"""
    vtype = cell.get(_ODS_OFFICE + "value-type")
    if vtype in ("float", "percentage", "currency"):
        v = cell.get(_ODS_OFFICE + "value")
        if v is not None:
            return _cell_str(v)
    elif vtype == "boolean":
        v = cell.get(_ODS_OFFICE + "boolean-value")
        if v is not None:
            return "TRUE" if v in ("true", "1") else "FALSE"
    elif vtype == "date":
        v = cell.get(_ODS_OFFICE + "date-value")
        if v:
            return v
    elif vtype == "string":
        v = cell.get(_ODS_OFFICE + "string-value")
        if v is not None:
            return v
    return "\n".join("".join(p.itertext()) for p in cell.findall(_ODS_TEXT + "p"))


def _read_ods_zip(path, sheet=None, max_rows=MAX_ROWS):
    """纯标准库读取 ODS（OpenDocument 表格）：多工作表、重复行/列展开、数值原文。"""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        if "content.xml" not in names:
            raise TableError("不是有效的 .ods（缺少 content.xml）")
        root = ET.fromstring(z.read("content.xml"))
    tables = list(root.iter(_ODS_TABLE + "table"))
    if not tables:
        raise TableError("文件里没有工作表")
    sheet_names = [t.get(_ODS_TABLE + "name") or f"Sheet{i + 1}" for i, t in enumerate(tables)]
    chosen = _pick_sheet(sheet_names, sheet)
    tbl = tables[sheet_names.index(chosen)]
    grid = []
    for row in tbl.findall(_ODS_TABLE + "table-row"):
        rep = _ods_repeat(row, "number-rows-repeated")
        cells = []
        for c in row:
            if c.tag not in (_ODS_TABLE + "table-cell", _ODS_TABLE + "covered-table-cell"):
                continue
            crep = _ods_repeat(c, "number-columns-repeated")
            val = (" ".join(_ods_cell_str(c).split())
                   if c.tag == _ODS_TABLE + "table-cell" else "")
            cells.extend([val] * min(crep, max(0, MAX_COLS - len(cells))))
            if len(cells) >= MAX_COLS:
                break
        while cells and not cells[-1]:
            cells.pop()
        if not cells:
            rep = 1  # ODS 常用巨大重复空行占位，折叠成 1 行避免拖慢与虚增行数
        for _ in range(rep):
            grid.append(list(cells))
            if len(grid) > max_rows:
                break
        if len(grid) > max_rows:
            break
    if not grid:
        raise TableError(f"工作表 {chosen} 为空")
    headers = _unique_headers(grid[0][:MAX_COLS])
    rows = _drop_trailing_blanks(_pad_rows(grid[1:], len(headers)))
    return Sheet(chosen, headers, rows)


def _read_xlsx_any(path, sheet=None, max_rows=MAX_ROWS):
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        return _read_xlsx_zip(path, sheet, max_rows)
    try:
        return _read_xlsx_openpyxl(path, sheet, max_rows)
    except TableError:
        raise
    except Exception:
        return _read_xlsx_zip(path, sheet, max_rows)


def _read_xls_via_libreoffice(path, sheet=None, max_rows=MAX_ROWS):
    """.xls 为 OLE2/BIFF 二进制：借本机 LibreOffice 无头转 .xlsx 后按常规读取。"""
    if not (docs._has_bin("soffice") or docs._has_bin("libreoffice")):
        raise TableError(f"暂不支持直接解析 .xls（旧二进制格式，需 LibreOffice 转换）；"
                         f"请安装 {docs.INSTALL_HINTS['libreoffice']}，"
                         f"或先用 Excel / WPS / LibreOffice 另存为 .xlsx / .csv 后再汇总")
    try:
        out, tmp = docs._libreoffice_convert(path, "xlsx", ".xlsx")
    except Exception as e:
        raise TableError(f".xls 转换失败：{e}；也可先另存为 .xlsx / .csv 后再汇总")
    try:
        return _read_xlsx_any(out, sheet, max_rows)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def load(path, sheet=None, max_rows=MAX_ROWS):
    """读取单个工作表；支持 .csv / .tsv / .xlsx / .xlsm / .ods / .xls，max_rows 限制最多读取的数据行。"""
    p = os.path.expanduser(str(path or ""))
    if not p:
        raise TableError("path 不能为空")
    if os.path.isdir(p):
        raise TableError(f"这是目录不是表格：{p}")
    if not os.path.isfile(p):
        raise TableError(f"文件不存在：{p}")
    try:
        max_rows = int(max_rows)
    except (TypeError, ValueError):
        raise TableError("max_rows 必须是正整数")
    if max_rows < 1:
        raise TableError("max_rows 必须是正整数")
    ext = os.path.splitext(p)[1].lower()
    if ext in (".csv", ".tsv"):
        return _read_delimited(p, "\t" if ext == ".tsv" else ",", max_rows)
    if ext in (".xlsx", ".xlsm"):
        return _read_xlsx_any(p, sheet, max_rows)
    if ext == ".ods":
        return _read_ods_zip(p, sheet, max_rows)
    if ext == ".xls":
        return _read_xls_via_libreoffice(p, sheet, max_rows)
    raise TableError(f"不是表格文件（{ext or '无扩展名'}）：仅支持 .csv / .tsv / .xlsx / .xlsm / .ods / .xls")


def _check_columns(headers, names, what):
    out = []
    for name in names or []:
        n = str(name).strip()
        if n not in headers:
            raise TableError(f"{what} 列名不存在：{n}（可用列：{'、'.join(headers)}）")
        out.append(n)
    return out


def _parse_filters(filters, headers):
    """返回 [(列, 运算符, 值)]；支持对象数组、[列, 运算符, 值] 数组或 '列=值;列2>10' 简写。"""
    if not filters:
        return []
    if isinstance(filters, str):
        parts = [s for s in re.split(r"[;；\n]+", filters) if s.strip()]
        result = []
        for part in parts:
            m = _FILTER_STR_RE.match(part)
            if not m:
                raise TableError(f"无法理解筛选条件：{part}（示例：'金额>1000; 月份=1月'）")
            col, op, val = m.group(1).strip(), m.group(2), m.group(3).strip()
            result.append((col, OP_ALIAS.get(op, op), val))
    elif isinstance(filters, (list, tuple)):
        result = []
        for item in filters:
            if isinstance(item, dict):
                col = str(item.get("column") or item.get("col") or "").strip()
                op = str(item.get("op") or "=").strip()
                val = item.get("value", "")
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                col = str(item[0]).strip()
                op = str(item[1]).strip() if len(item) >= 3 else "="
                val = item[2] if len(item) >= 3 else ""
            else:
                raise TableError(f"筛选条件格式不对：{item}")
            result.append((col, OP_ALIAS.get(op, op), val))
    else:
        raise TableError("filters 必须是字符串或条件数组")
    out = []
    for col, op, val in result:
        _check_columns(headers, [col], "筛选")
        if op not in FILTER_OPS:
            raise TableError(f"不支持的筛选运算符：{op}（可用：{'、'.join(FILTER_OPS)}）")
        out.append((col, op, _cell_str(val)))
    return out


def _match(row, idx, conds):
    for col, op, val in conds:
        cell = row[idx[col]]
        if op == "empty":
            if cell.strip():
                return False
            continue
        if op == "not_empty":
            if not cell.strip():
                return False
            continue
        if op == "contains":
            if val.casefold() not in cell.casefold():
                return False
            continue
        a, b = _num(cell), _num(val)
        if op in (">", ">=", "<", "<="):
            if a is None or b is None:
                return False
            left, right = a, b
        elif a is not None and b is not None:
            left, right = a, b
        else:
            left, right = cell.casefold(), val.casefold()
        if op == "=" and not (left == right):
            return False
        if op == "!=" and not (left != right):
            return False
        if op == ">" and not (left > right):
            return False
        if op == ">=" and not (left >= right):
            return False
        if op == "<" and not (left < right):
            return False
        if op == "<=" and not (left <= right):
            return False
    return True


def _parse_agg(agg, headers):
    """agg: {列名: 'sum'|'count'|'avg'|'min'|'max' 或数组}；列名 '*' 表示行数。"""
    if not agg:
        return []
    if not isinstance(agg, dict):
        raise TableError("agg 必须是对象，如 {'金额': 'sum'} 或 {'金额': ['sum', 'avg']}")
    out = []
    for col, ops in agg.items():
        name = str(col).strip()
        if name != "*":
            _check_columns(headers, [name], "聚合")
        choices = ops if isinstance(ops, (list, tuple)) else [ops]
        for op in choices:
            op = str(op).strip().lower()
            if op not in AGGS:
                raise TableError(f"不支持的聚合方式：{op}（可用：{'、'.join(AGGS)}）")
            out.append((name, op))
    return out


def _sort_key(value, desc=False):
    """数值排在文本前；desc 时数值降序、文本仍在后。"""
    n = _num(value)
    if n is not None:
        return (0, -n if desc else n, "")
    return (1, 0.0, str(value).casefold())


def query(sheet, filters=None, group_by=None, agg=None, columns=None,
          sort_by=None, desc=False, limit=20, include_all=False):
    """筛选 + 分组汇总；返回 (表头, 行, 说明列表, 命中行数)。"""
    idx = sheet.index()
    conds = _parse_filters(filters, sheet.headers)
    groups = _check_columns(sheet.headers, _as_list(group_by), "分组")
    aggs = _parse_agg(agg, sheet.headers)
    cols = _check_columns(sheet.headers, _as_list(columns), "输出") if columns else []
    sort_col = str(sort_by).strip() if sort_by else None
    matched = [r for r in sheet.rows if _match(r, idx, conds)]
    notes = []
    if not matched:
        return (cols or sheet.headers), [], ["没有符合筛选条件的行"], 0

    if groups or aggs:
        if not aggs:
            aggs = [("*", "count")]
        out_headers = list(groups) + [("行数" if c == "*" else f"{c}_{op}") for c, op in aggs]
        buckets = {}
        for r in matched:
            key = tuple(r[idx[c]] for c in groups)
            buckets.setdefault(key, []).append(r)
        result_rows, skipped = [], 0
        for key, items in buckets.items():
            row = list(key)
            for col, op in aggs:
                if op == "count":
                    if col == "*":
                        row.append(str(len(items)))
                    else:
                        row.append(str(sum(1 for r in items if r[idx[col]].strip())))
                    continue
                nums = [_num(r[idx[col]]) for r in items]
                nums = [n for n in nums if n is not None]
                skipped += len(items) - len(nums)
                if op == "sum":
                    row.append(_fmt_num(sum(nums)) if nums else "")
                elif op == "avg":
                    row.append(_fmt_num(sum(nums) / len(nums)) if nums else "")
                elif op == "min":
                    row.append(_fmt_num(min(nums)) if nums else "")
                elif op == "max":
                    row.append(_fmt_num(max(nums)) if nums else "")
            result_rows.append(row)
        if skipped:
            notes.append(f"聚合时有 {skipped} 个非数值单元格被忽略")
        if not groups:
            notes.append("未指定 group_by，已对全部命中行做整体汇总")
    else:
        out_headers = cols or list(sheet.headers)
        chosen = [idx[c] for c in out_headers]
        result_rows = [[r[i] for i in chosen] for r in matched]
    if sort_col:
        if sort_col not in out_headers:
            raise TableError(f"排序列不存在于结果中：{sort_col}（结果列：{'、'.join(out_headers)}）")
        si = out_headers.index(sort_col)
        result_rows.sort(key=lambda r: _sort_key(r[si], bool(desc)))
    total = len(result_rows)
    if not include_all and limit and limit < total:
        result_rows = result_rows[:limit]
        notes.append(f"仅显示前 {limit} / {total} 行；可加大 limit 或加筛选条件")
    return out_headers, result_rows, notes, len(matched)


def _as_list(v):
    if v is None or v == "":
        return []
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v]
    return [str(v)]


def _fmt_num(n):
    if abs(n - round(n)) < 1e-9:
        return str(int(round(n)))
    return f"{n:.6f}".rstrip("0").rstrip(".")


def format_table(headers, rows, max_chars=MAX_OUTPUT_CHARS):
    """紧凑 Markdown 表格（单元格宽度与输出长度都受限）。"""
    def cell(v):
        s = " ".join(str(v if v is not None else "").split()).replace("|", "\\|")
        return s if len(s) <= 60 else s[:57] + "…"
    lines = ["| " + " | ".join(cell(h) for h in headers) + " |",
             "| " + " | ".join("---" for _ in headers) + " |"]
    for r in rows:
        lines.append("| " + " | ".join(cell(x) for x in r) + " |")
        if sum(len(x) + 3 for x in lines) > max_chars:
            lines.pop()
            lines.append(f"…（输出已截断到 {max_chars} 字符，请加筛选条件或减小 limit）")
            break
    return "\n".join(lines)


def overview_text(sheet, source):
    """表头 + 前几行 + 每列空值/唯一值概况，帮模型先做最小探测。"""
    idx = sheet.index()
    lines = [f"[表格概览 {source}｜工作表 {sheet.name}｜{sheet.height:,} 行 × {sheet.width} 列]",
             f"表头：{'、'.join(sheet.headers)}"]
    if sheet.rows:
        lines.append("前几行：")
        lines.append(format_table(sheet.headers, sheet.rows[:PREVIEW_ROWS]))
    else:
        lines.append("（没有数据行）")
    stats = []
    for h in sheet.headers:
        vals = [r[idx[h]] for r in sheet.rows]
        empty = sum(1 for v in vals if not v.strip())
        unique = len(set(vals)) - (1 if "" in vals else 0)
        numeric = sum(1 for v in vals if _num(v) is not None) - empty
        tag = "，数值列" if numeric >= max(1, len(vals) - empty) * 0.7 else ""
        stats.append(f"  {h}：空值 {empty} / 唯一 {unique}{tag}")
    lines.append("列概况：\n" + "\n".join(stats))
    lines.append("下一步（模型内部）：用 operation=query 做筛选/分组汇总，或用 operation=export 导出新文件；"
                 "用中文向用户说明，不要把参数语法展示给用户。")
    return "\n".join(lines)


def _col_letter_xml(headers, rows):
    """生成最小 OOXML 单工作表 XML（inlineStr + 数值单元格）。"""
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
           '<sheetData>']
    for ri, row in enumerate([headers] + list(rows), 1):
        out.append(f'<row r="{ri}">')
        for ci, val in enumerate(row):
            s = str(val if val is not None else "")
            if not s:
                continue
            ref = f"{_col_letter(ci)}{ri}"
            if _NUM_RE.match(s):
                out.append(f'<c r="{ref}"><v>{s}</v></c>')
            else:
                out.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escape(s)}</t></is></c>')
        out.append("</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out).encode("utf-8")


def _xlsx_bytes(headers, rows):
    """生成一个可被 Excel / WPS / Numbers 打开的最小 .xlsx（单工作表「汇总」）。"""
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>')
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>')
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="汇总" sheetId="1" r:id="rId1"/></sheets></workbook>')
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>')
    styles = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
        '<borders count="1"><border/></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
        '</styleSheet>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        z.writestr("xl/styles.xml", styles)
        z.writestr("xl/worksheets/sheet1.xml", _col_letter_xml(headers, rows))
    return buf.getvalue()


def _csv_bytes(headers, rows):
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(headers)
    w.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def _atomic_write(path, data):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".table-", dir=parent or ".")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def export_preview(args, preview=False):
    """导出前的校验与预览（不写文件）；返回 (path, data, headers, rows, notes)。

    preview=True 供确认框调用：最多扫描 PREVIEW_SCAN_ROWS 行源数据、仅保留前
    PREVIEW_ROWS 行结果，且不生成完整导出字节（data 为 b""），与大表规模解耦；
    实际写入仍在确认后由 execute 重新按全表计算。
    """
    raw = str(args.get("output") or "").strip()
    if not raw:
        raise TableError("导出必须提供 output 目标路径（新文件名）")
    out = os.path.expanduser(raw)
    ext = os.path.splitext(out)[1].lower()
    if ext not in (".xlsx", ".csv"):
        raise TableError(f"导出仅支持 .xlsx 或 .csv（收到：{ext or '无扩展名'}）")
    if os.path.exists(out):
        raise TableError(f"目标文件已存在，拒绝覆盖：{out}（请换一个新文件名；原表不会被修改）")
    src = str(args.get("source") or args.get("path") or "").strip()
    if not src:
        raise TableError("导出必须提供 source 源表格路径")
    scan_rows = (PREVIEW_SCAN_ROWS + 1) if preview else MAX_ROWS
    sheet = load(src, args.get("sheet"), max_rows=scan_rows)
    truncated = preview and len(sheet.rows) > PREVIEW_SCAN_ROWS
    if truncated:
        sheet.rows = sheet.rows[:PREVIEW_SCAN_ROWS]
    headers, rows, notes, matched = query(
        sheet, filters=args.get("filters"), group_by=args.get("group_by"),
        agg=args.get("agg"), columns=args.get("columns"),
        sort_by=args.get("sort_by"), desc=args.get("desc"),
        limit=None, include_all=True)
    if preview:
        # 部分扫描下的聚合/忽略统计不是全表口径，避免误导用户
        preview_notes = [
            (f"预览仅扫描前 {PREVIEW_SCAN_ROWS:,} 行源数据；确认后按全表计算并写入，实际结果可能更多"
             if truncated else f"预览结果共 {len(rows):,} 行；确认后按同样口径写入")
        ]
        return out, b"", headers, rows[:PREVIEW_ROWS], preview_notes
    if len(rows) > MAX_EXPORT_ROWS:
        rows = rows[:MAX_EXPORT_ROWS]
        notes.append(f"导出已截断到 {MAX_EXPORT_ROWS} 行（结果共 {matched} 行）")
    data = _xlsx_bytes(headers, rows) if ext == ".xlsx" else _csv_bytes(headers, rows)
    return out, data, headers, rows, notes


def execute(args):
    """执行 table 工具并返回给模型的文本结果。"""
    a = args if isinstance(args, dict) else {}
    op = str(a.get("operation") or "overview").strip().lower()
    if op == "export":
        try:
            out, data, headers, rows, notes = export_preview(a)
            _atomic_write(out, data)
        except TableError as e:
            return f"[表格导出失败] {e}"
        except OSError as e:
            return f"[表格导出失败] 写入失败：{e}"
        lines = [f"[已导出表格] {out}（{len(rows)} 行 × {len(headers)} 列，{len(data):,} 字节，"
                 f"{'xlsx' if out.lower().endswith('.xlsx') else 'csv'}）",
                 "列：" + "、".join(headers)]
        if rows:
            lines.append("前几行：\n" + format_table(headers, rows[:PREVIEW_ROWS]))
        if notes:
            lines.append("；".join(notes))
        lines.append("说明：导出为不含样式/公式/合并单元格的单工作表新文件，原始表格未改动。")
        return "\n".join(lines)
    src = str(a.get("path") or a.get("source") or "").strip()
    if not src:
        return "[错误] path 不能为空"
    try:
        sheet = load(src, a.get("sheet"))
    except TableError as e:
        return f"[表格读取失败] {e}"
    if op == "overview":
        return overview_text(sheet, src)
    if op != "query":
        return f"[错误] 未知 operation：{op}（可用：overview / query / export）"
    lim = a.get("limit")
    try:
        limit = int(lim) if lim is not None else 20
    except (TypeError, ValueError):
        return "[错误] limit 必须是整数"
    limit = max(1, min(limit, 200))
    try:
        headers, rows, notes, matched = query(
            sheet, filters=a.get("filters"), group_by=a.get("group_by"),
            agg=a.get("agg"), columns=a.get("columns"), sort_by=a.get("sort_by"),
            desc=a.get("desc"), limit=limit, include_all=False)
    except TableError as e:
        return f"[表格计算失败] {e}"
    lines = [f"[表格汇总 {src}｜工作表 {sheet.name}｜命中 {matched:,} / {sheet.height:,} 行]"]
    if notes:
        lines.append("；".join(notes))
    if rows:
        lines.append(format_table(headers, rows))
    else:
        lines.append("（没有可显示的结果行）")
    return "\n".join(lines)
