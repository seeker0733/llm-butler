"""表格汇总（table.py）：读取、概览、筛选分组统计、导出新 xlsx/csv 与工具接入测试。"""
import csv
import io
import json
import os
import sys
import unittest
import zipfile
from xml.sax.saxutils import escape
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from helpers import cleanup, config, fresh_env, strip_ansi, tools
from qwen4chat import commands, docs, table


def make_xlsx(path, sheets):
    """构造最小 .xlsx：sheets 为 [(名称, 表头, 数据行, 是否用 sharedStrings)]。"""
    shared, shared_idx = [], {}

    def sref(s):
        if s not in shared_idx:
            shared_idx[s] = len(shared)
            shared.append(s)
        return shared_idx[s]

    def sheet_xml(headers, rows, use_shared):
        out = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
        for ri, row in enumerate([headers] + list(rows), 1):
            out.append(f'<row r="{ri}">')
            for ci, v in enumerate(row):
                s = str(v)
                if not s:
                    continue
                ref = f"{table._col_letter(ci)}{ri}"
                if use_shared:
                    out.append(f'<c r="{ref}" t="s"><v>{sref(s)}</v></c>')
                else:
                    out.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(s)}</t></is></c>')
            out.append("</row>")
        out.append("</sheetData></worksheet>")
        return "".join(out)

    sheet_parts = [sheet_xml(h, r, sh) for _, h, r, sh in sheets]
    ss_xml = ('<?xml version="1.0" encoding="UTF-8"?>'
              '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              + "".join(f'<si><t>{escape(s)}</t></si>' for s in shared) + '</sst>')
    wb_sheets = "".join(
        f'<sheet name="{escape(name)}" sheetId="{i}" r:id="rId{i}"/>' for i, (name, _, _, _) in enumerate(sheets, 1))
    wb_rels = "".join(
        f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheets) + 1))
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '</Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                   '</Relationships>')
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                   f'<sheets>{wb_sheets}</sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   f'{wb_rels}</Relationships>')
        z.writestr("xl/sharedStrings.xml", ss_xml)
        for i, xml in enumerate(sheet_parts, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", xml)


def make_ods(path, sheets):
    """构造最小 .ods：sheets 为 [(名称, 表头, 数据行)]，支持数值与文本单元格。"""
    def cell_xml(v):
        if v == "" or v is None:
            return '<table:table-cell/>'
        if isinstance(v, (int, float)):
            return (f'<table:table-cell office:value-type="float" office:value="{v}">'
                    f'<text:p>{v}</text:p></table:table-cell>')
        return (f'<table:table-cell office:value-type="string">'
                f'<text:p>{escape(str(v))}</text:p></table:table-cell>')

    def sheet_xml(name, headers, rows):
        parts = [f'<table:table table:name="{escape(name)}">']
        for r in [headers] + list(rows):
            parts.append('<table:table-row>' + "".join(cell_xml(v) for v in r) + '</table:table-row>')
        parts.append('</table:table>')
        return "".join(parts)

    content = ('<?xml version="1.0" encoding="UTF-8"?>'
               '<office:document-content '
               'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
               'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
               'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
               '<office:body><office:spreadsheet>'
               + "".join(sheet_xml(*s) for s in sheets)
               + '</office:spreadsheet></office:body></office:document-content>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet")
        z.writestr("content.xml", content)


class TableLoadTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()

    def tearDown(self):
        cleanup(self.dir)

    def _csv(self, text, name="a.csv"):
        p = os.path.join(self.dir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def test_load_csv(self):
        p = self._csv("月份,地区,金额\n1月,北京,100\n2月,上海,200\n")
        sh = table.load(p)
        self.assertEqual(sh.headers, ["月份", "地区", "金额"])
        self.assertEqual(sh.height, 2)
        self.assertEqual(sh.rows[1], ["2月", "上海", "200"])

    def test_load_csv_utf8_bom_and_gbk(self):
        p = os.path.join(self.dir, "bom.csv")
        with open(p, "wb") as f:
            f.write("列,值\n甲,1\n".encode("utf-8-sig"))
        self.assertEqual(table.load(p).headers, ["列", "值"])
        g = os.path.join(self.dir, "gbk.csv")
        with open(g, "wb") as f:
            f.write("列,值\n甲,1\n".encode("gbk"))
        self.assertEqual(table.load(g).rows[0], ["甲", "1"])

    def test_load_tsv(self):
        p = self._csv("a\tb\n1\t2\n", "a.tsv")
        sh = table.load(p)
        self.assertEqual(sh.headers, ["a", "b"])
        self.assertEqual(sh.rows, [["1", "2"]])

    def test_duplicate_and_empty_headers(self):
        sh = table.load(self._csv(",,金额,金额\n1,2,3,4\n"))
        self.assertEqual(sh.headers, ["列1", "列2", "金额", "金额_2"])

    def test_ragged_rows_padded_and_truncated(self):
        sh = table.load(self._csv("a,b,c\n1,2,3,4\n5\n"))
        self.assertEqual(sh.rows, [["1", "2", "3"], ["5", "", ""]])

    def test_load_xlsx_shared_and_inline(self):
        p = os.path.join(self.dir, "a.xlsx")
        make_xlsx(p, [
            ("销售", ["月份", "金额"], [["1月", "100"], ["2月", "200"]], True),
            ("明细", ["编号", "备注"], [["A1", "<&>"]], False),
        ])
        sh = table.load(p)
        self.assertEqual(sh.name, "销售")
        self.assertEqual(sh.rows, [["1月", "100"], ["2月", "200"]])
        sh2 = table.load(p, "明细")
        self.assertEqual(sh2.rows, [["A1", "<&>"]])
        self.assertEqual(table.load(p, "2").name, "明细")

    def test_load_ods_multi_sheet_and_repeats(self):
        p = os.path.join(self.dir, "a.ods")
        make_ods(p, [
            ("销售", ["月份", "金额"], [["1月", 100], ["2月", 200]]),
            ("备注", ["项目", "说明"], [["A", "<&>"]]),
        ])
        sh = table.load(p)
        self.assertEqual(sh.name, "销售")
        self.assertEqual(sh.rows, [["1月", "100"], ["2月", "200"]])
        self.assertEqual(table.load(p, "2").name, "备注")
        self.assertEqual(table.load(p, "备注").rows, [["A", "<&>"]])
        r = table.execute({"path": p, "operation": "query", "group_by": "月份", "agg": {"金额": "sum"}})
        self.assertIn("| 1月 | 100 |", r)
        self.assertIn("| 2月 | 200 |", r)

        # 重复列 / 巨大重复空行：折叠空行且不撑爆行数
        with zipfile.ZipFile(p) as z:
            entries = {n: z.read(n) for n in z.namelist()}
        xml = entries["content.xml"].decode()
        xml = xml.replace(
            "</table:table>",
            '<table:table-row table:number-rows-repeated="1000000"><table:table-cell/></table:table-row>'
            '</table:table>', 1)
        xml = xml.replace(
            '<table:table-cell office:value-type="string"><text:p>月份</text:p>',
            '<table:table-cell office:value-type="string" table:number-columns-repeated="2">'
            '<text:p>月份</text:p>', 1)
        xml = xml.replace(
            '<table:table-cell office:value-type="string"><text:p>1月</text:p>',
            '<table:table-cell office:value-type="string" table:number-columns-repeated="2">'
            '<text:p>1月</text:p>', 1)
        entries["content.xml"] = xml.encode()
        with zipfile.ZipFile(p, "w") as z:
            for n, data in entries.items():
                z.writestr(n, data)
        sh2 = table.load(p)
        self.assertEqual(sh2.height, 2)
        self.assertEqual(sh2.rows[0], ["1月", "1月", "100"])

    def test_load_ods_errors(self):
        p = os.path.join(self.dir, "bad.ods")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet")
        with self.assertRaisesRegex(table.TableError, "content.xml"):
            table.load(p)
        good = os.path.join(self.dir, "good.ods")
        make_ods(good, [("S", ["a"], [["1"]])])
        with self.assertRaisesRegex(table.TableError, "找不到工作表"):
            table.load(good, "不存在")

    def test_load_xls_via_libreoffice(self):
        xls = os.path.join(self.dir, "old.xls")
        with open(xls, "wb") as f:
            f.write(b"fake-biff")
        tmp = os.path.join(self.dir, "lo-tmp")
        os.makedirs(tmp)
        converted = os.path.join(tmp, "old.xlsx")
        make_xlsx(converted, [("Sheet1", ["月份", "金额"], [["1月", "100"]], False)])
        with mock.patch.object(docs, "_has_bin", return_value=True), \
             mock.patch.object(docs, "_libreoffice_convert", return_value=(converted, tmp)) as cv:
            sh = table.load(xls)
        cv.assert_called_once_with(xls, "xlsx", ".xlsx")
        self.assertEqual(sh.headers, ["月份", "金额"])
        self.assertEqual(sh.rows, [["1月", "100"]])
        self.assertFalse(os.path.exists(tmp))   # 临时目录已清理

    def test_load_xlsm(self):
        p = os.path.join(self.dir, "macro.xlsm")
        make_xlsx(p, [("S", ["a", "b"], [["1", "2"]], False)])
        self.assertEqual(table.load(p).rows, [["1", "2"]])

    def test_xlsx_missing_r_attribute(self):
        p = os.path.join(self.dir, "nr.xlsx")
        make_xlsx(p, [("S", ["a", "b"], [["1", "2"]], False)])
        with zipfile.ZipFile(p) as z:
            entries = {n: z.read(n) for n in z.namelist()}
        xml = entries["xl/worksheets/sheet1.xml"].decode()
        xml = xml.replace('<c r="A1"', "<c").replace('<c r="B1"', "<c")
        xml = xml.replace('<c r="A2"', "<c").replace('<c r="B2"', "<c")
        entries["xl/worksheets/sheet1.xml"] = xml.encode()
        with zipfile.ZipFile(p, "w") as z:
            for n, data in entries.items():
                z.writestr(n, data)
        self.assertEqual(table.load(p).rows, [["1", "2"]])

    def test_load_errors(self):
        with self.assertRaises(table.TableError):
            table.load("")
        with self.assertRaises(table.TableError):
            table.load(self.dir)
        with self.assertRaises(table.TableError):
            table.load(os.path.join(self.dir, "不存在.csv"))
        with self.assertRaises(table.TableError):
            table.load(self._csv(""))
        with self.assertRaises(table.TableError):
            table.load(self._csv("a,b\n1,2\n", "a.json"))
        xls = os.path.join(self.dir, "old.xls")
        with open(xls, "wb") as f:
            f.write(b"x")
        with self.assertRaisesRegex(table.TableError, "另存为"):
            table.load(xls)
        p = os.path.join(self.dir, "s.xlsx")
        make_xlsx(p, [("销售", ["a"], [["1"]], True)])
        with self.assertRaisesRegex(table.TableError, "找不到工作表"):
            table.load(p, "不存在")
        with self.assertRaisesRegex(table.TableError, "越界"):
            table.load(p, "9")

    def test_trailing_blank_rows_trimmed_csv_and_xlsx(self):
        p = self._csv("月份,金额\n1月,100\n\n2月,200\n\n\n")
        sh = table.load(p)
        self.assertEqual(sh.height, 3)          # 中间空行保留，末尾空行裁掉
        self.assertEqual(sh.rows[1], ["", ""])
        self.assertIn("3 行 × 2 列", table.execute({"path": p}))

        x = os.path.join(self.dir, "blank.xlsx")
        make_xlsx(x, [("S", ["月份", "金额"], [["1月", "100"], ["", ""], ["2月", "200"]], False)])
        with zipfile.ZipFile(x) as z:
            entries = {n: z.read(n) for n in z.namelist()}
        xml = entries["xl/worksheets/sheet1.xml"].decode().replace(
            "</sheetData>", '<row r="5"/><row r="6"><c r="A6" s="1"/></row></sheetData>')
        entries["xl/worksheets/sheet1.xml"] = xml.encode()
        with zipfile.ZipFile(x, "w") as z:
            for n, data in entries.items():
                z.writestr(n, data)
        sh2 = table.load(x)
        self.assertEqual(sh2.height, 3)
        self.assertEqual(sh2.rows[1], ["", ""])
        self.assertEqual(sh2.rows[2], ["2月", "200"])
        self.assertIn("3 行 × 2 列", table.execute({"path": x}))

    def test_load_xlsx_openpyxl_drops_trailing_blanks(self):
        ws = mock.Mock()
        ws.iter_rows.return_value = [
            ("月份", "金额"), ("1月", "100"), (None, None), ("2月", "200"), (None, None),
        ]
        wb = mock.MagicMock()
        wb.sheetnames = ["销售"]
        wb.__getitem__.return_value = ws
        fake = mock.Mock()
        fake.load_workbook.return_value = wb
        p = os.path.join(self.dir, "any.xlsx")
        with open(p, "wb"):
            pass
        with mock.patch.dict(sys.modules, {"openpyxl": fake}):
            sh = table.load(p, max_rows=10)
        self.assertEqual(sh.rows, [["1月", "100"], ["", ""], ["2月", "200"]])

    def test_load_max_rows(self):
        p = self._csv("a,b\n1,2\n3,4\n5,6\n")
        self.assertEqual(table.load(p, max_rows=2).rows, [["1", "2"], ["3", "4"]])
        x = os.path.join(self.dir, "m.xlsx")
        make_xlsx(x, [("S", ["a", "b"], [["1", "2"], ["3", "4"], ["5", "6"]], False)])
        self.assertEqual(table.load(x, max_rows=2).rows, [["1", "2"], ["3", "4"]])
        with self.assertRaisesRegex(table.TableError, "正整数"):
            table.load(p, max_rows=0)

    @unittest.skipUnless(table.docs is not None, "docs 模块可用")
    def test_xlsx_roundtrip_with_docs_extract(self):
        p = os.path.join(self.dir, "out.xlsx")
        data = table._xlsx_bytes(["月份", "金额"], [["1月", "300"], ["2月", "<&>"]])
        with open(p, "wb") as f:
            f.write(data)
        text, info = docs.extract(p)
        self.assertIn("1月 | 300", text)
        self.assertIn("2月 | <&>", text)
        self.assertEqual(info["format"], "Excel")


class OverviewAndQueryTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()
        self.p = os.path.join(self.dir, "sales.csv")
        with open(self.p, "w", encoding="utf-8") as f:
            f.write("月份,地区,金额,备注\n"
                    "1月,北京,100,好\n"
                    "1月,上海,200,\n"
                    "2月,北京,300,好\n"
                    "2月,北京,abc,坏\n")
        self.sh = table.load(self.p)

    def tearDown(self):
        cleanup(self.dir)

    def test_overview(self):
        r = table.execute({"path": self.p})
        self.assertIn("4 行 × 4 列", r)
        self.assertIn("月份、地区、金额、备注", r)
        self.assertIn("金额：空值 0 / 唯一 4，数值列", r)
        self.assertIn("备注：空值 1 / 唯一 2", r)
        self.assertIn("operation=query", r)

    def test_query_group_sum_avg_count(self):
        r = table.execute({"path": self.p, "operation": "query",
                           "group_by": "月份", "agg": {"金额": ["sum", "avg"], "*": "count"}})
        self.assertIn("| 月份 | 金额_sum | 金额_avg | 行数 |", r)
        self.assertIn("| 1月 | 300 | 150 | 2 |", r)
        self.assertIn("| 2月 | 300 | 300 | 2 |", r)
        self.assertIn("非数值单元格被忽略", r)

    def test_query_default_group_count(self):
        r = table.execute({"path": self.p, "operation": "query", "group_by": "地区"})
        self.assertIn("| 地区 | 行数 |", r)
        self.assertIn("| 北京 | 3 |", r)
        self.assertIn("| 上海 | 1 |", r)

    def test_query_overall_without_group(self):
        r = table.execute({"path": self.p, "operation": "query", "agg": {"金额": "max", "*": "count"}})
        self.assertIn("整体汇总", r)
        self.assertIn("| 300 | 4 |", r)

    def test_filters_string(self):
        r = table.execute({"path": self.p, "operation": "query",
                           "filters": "地区=北京; 金额>=100", "columns": ["月份", "金额"]})
        self.assertIn("命中 2 / 4 行", r)
        self.assertIn("| 1月 | 100 |", r)
        self.assertIn("| 2月 | 300 |", r)
        self.assertNotIn("| 1月 | 200 |", r)

    def test_filters_array_and_ops(self):
        conds = [{"column": "备注", "op": "empty"}, ["金额", ">", "150"]]
        r = table.execute({"path": self.p, "operation": "query", "filters": conds, "columns": ["月份"]})
        self.assertIn("命中 1 / 4 行", r)
        self.assertIn("| 1月 |", r)
        conds2 = [{"column": "备注", "op": "contains", "value": "好"},
                  {"column": "月份", "op": "!=", "value": "2月"}]
        r2 = table.execute({"path": self.p, "operation": "query", "filters": conds2})
        self.assertIn("命中 1 / 4 行", r2)
        self.assertIn("100", r2)
        r3 = table.execute({"path": self.p, "operation": "query",
                            "filters": [{"column": "备注", "op": "not_empty"}]})
        self.assertIn("命中 3 / 4 行", r3)

    def test_query_sort_and_limit(self):
        r = table.execute({"path": self.p, "operation": "query",
                           "columns": ["金额"], "sort_by": "金额", "desc": True, "limit": 2})
        self.assertIn("仅显示前 2 / 4 行", r)
        self.assertIn("| 300 |", r)
        self.assertIn("| 200 |", r)
        self.assertNotIn("| 100 |", r)

    def test_query_no_match(self):
        r = table.execute({"path": self.p, "operation": "query", "filters": "金额>99999"})
        self.assertIn("没有符合筛选条件的行", r)

    def test_query_errors(self):
        self.assertIn("列名不存在", table.execute({"path": self.p, "operation": "query", "group_by": "无"}))
        self.assertIn("筛选条件", table.execute(
            {"path": self.p, "operation": "query", "filters": "金额≈100"}))
        self.assertIn("排序列不存在", table.execute(
            {"path": self.p, "operation": "query", "sort_by": "无"}))
        self.assertIn("未知 operation", table.execute({"path": self.p, "operation": "pivot"}))
        self.assertIn("path 不能为空", table.execute({}))

    def test_format_table_escapes_pipe_and_truncates_cells(self):
        s = table.format_table(["a"], [["x|y"], ["z" * 100]])
        self.assertIn(r"x\|y", s)
        self.assertIn("…", s)


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()
        self.src = os.path.join(self.dir, "sales.csv")
        with open(self.src, "w", encoding="utf-8") as f:
            f.write("月份,金额\n1月,100\n2月,200\n")

    def tearDown(self):
        cleanup(self.dir)

    def test_export_xlsx_and_no_overwrite(self):
        out = os.path.join(self.dir, "sub", "汇总.xlsx")
        r = table.execute({"operation": "export", "path": self.src, "output": out,
                           "group_by": "月份", "agg": {"金额": "sum"}, "purpose": "按月汇总"})
        self.assertIn("[已导出表格]", r)
        self.assertTrue(os.path.isfile(out))
        sh = table.load(out)
        self.assertEqual(sh.headers, ["月份", "金额_sum"])
        self.assertEqual(sh.rows, [["1月", "100"], ["2月", "200"]])
        again = table.execute({"operation": "export", "path": self.src, "output": out})
        self.assertIn("拒绝覆盖", again)
        self.assertEqual(table.load(out).rows, [["1月", "100"], ["2月", "200"]])
        self.assertEqual(table.load(self.src).height, 2)

    def test_export_csv_bom(self):
        out = os.path.join(self.dir, "r.csv")
        table.execute({"operation": "export", "source": self.src, "output": out,
                       "filters": "金额>100", "columns": ["月份"]})
        with open(out, "rb") as f:
            raw = f.read()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(rows, [["月份"], ["2月"]])

    def test_export_errors(self):
        self.assertIn("拒绝覆盖", table.execute({"operation": "export", "path": self.src, "output": self.src}))
        self.assertIn("仅支持 .xlsx 或 .csv", table.execute(
            {"operation": "export", "path": self.src, "output": "x.txt"}))
        self.assertIn("必须提供 output", table.execute({"operation": "export", "path": self.src}))
        self.assertIn("必须提供 source", table.execute({"operation": "export", "output": "x.xlsx"}))

    def test_export_max_rows(self):
        out = os.path.join(self.dir, "cap.csv")
        cap = os.path.join(self.dir, "cap-1.csv")
        with mock.patch.object(table, "MAX_EXPORT_ROWS", 1):
            r = table.execute({"operation": "export", "path": self.src, "output": cap})
        self.assertIn("截断到 1 行", r)
        self.assertEqual(table.load(cap).height, 1)

    def test_export_preview_bounded(self):
        big = os.path.join(self.dir, "big.csv")
        with open(big, "w", encoding="utf-8") as f:
            f.write("编号,金额\n" + "".join(f"{i},{i * 10}\n" for i in range(1, 11)))
        args = {"operation": "export", "path": big, "output": os.path.join(self.dir, "out.xlsx")}
        with mock.patch.object(table, "PREVIEW_SCAN_ROWS", 3), \
             mock.patch.object(table, "_xlsx_bytes", side_effect=AssertionError("预览不应序列化全表")):
            out, data, headers, rows, notes = table.export_preview(args, preview=True)
        self.assertEqual(out, args["output"])
        self.assertEqual(data, b"")
        self.assertEqual(headers, ["编号", "金额"])
        self.assertEqual(rows, [["1", "10"], ["2", "20"], ["3", "30"]])
        self.assertTrue(any("预览仅扫描前 3 行" in n for n in notes))
        # 未触发扫描上限时给出精确预览行数
        small = dict(args, path=self.src)
        _, _, _, _, notes_small = table.export_preview(small, preview=True)
        self.assertTrue(any("预览结果共 2 行" in n for n in notes_small))
        # 正常导出仍按全表计算并生成字节
        out2, data2, _, rows2, _ = table.export_preview(args)
        self.assertTrue(data2)
        self.assertEqual(len(rows2), 10)

    def test_table_preview(self):
        args = {"operation": "export", "path": self.src, "output": os.path.join(self.dir, "p.xlsx"),
                "purpose": "导出按月汇总", "group_by": "月份", "agg": {"金额": "sum"}}
        with mock.patch.object(table, "_xlsx_bytes", side_effect=AssertionError("预览不应序列化全表")):
            title, lines = tools._table_preview(args)
        self.assertEqual(title, "导出表格")
        self.assertEqual(lines[0], ("meta", "目的：导出按月汇总"))
        self.assertTrue(any("不覆盖原表" in t for _, t in lines))
        self.assertTrue(any("1月" in t for _, t in lines))
        self.assertTrue(any("确认后按全表计算并写入" in t for _, t in lines))
        dup = dict(args, output=self.src)
        _, lines2 = tools._table_preview(dup)
        self.assertTrue(any("拒绝覆盖" in t for _, t in lines2))


class ToolIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()
        self.src = os.path.join(self.dir, "sales.csv")
        with open(self.src, "w", encoding="utf-8") as f:
            f.write("月份,金额\n1月,100\n2月,200\n")

    def tearDown(self):
        cleanup(self.dir)

    def test_tools_registration_and_schema(self):
        self.assertEqual(len(tools.TOOLS), 9)
        self.assertIn("table", tools.TOOLS)
        spec = tools.TOOLS["table"]
        self.assertFalse(spec["confirm"]({"path": self.src}))
        self.assertFalse(spec["confirm"]({"path": self.src, "operation": "query"}))
        self.assertTrue(spec["confirm"]({"path": self.src, "operation": "export", "output": "x.xlsx"}))
        params = spec["schema"]["function"]["parameters"]
        for k in ("path", "operation", "filters", "group_by", "agg", "output", "source", "purpose"):
            self.assertIn(k, params["properties"])
        # export 允许用 source 代替 path，必填性由 execute / export_preview 校验
        self.assertEqual(params["required"], [])
        self.assertIn("table", config.BASE_SYSTEM)

    def test_system_prompt_tool_selection_and_examples(self):
        sys_msg = config.BASE_SYSTEM
        for phrase in ("【工具选型规则】", "一律用 table", "read_document", "read_file",
                       "overview", "query", "export", ".ods", ".xls", "filters=", "agg=",
                       "用户只用自然语言", "内部调用细节", "绝不要把参数语法",
                       "仅你使用，不展示给用户", "工具参数（JSON、字段名、命令语法）都是内部实现细节"):
            self.assertIn(phrase, sys_msg)
        desc = tools.TOOLS["table"]["schema"]["function"]["description"]
        for phrase in (".ods", ".xls", "用户只用自然语言", "不要向用户展示或要求用户填写参数语法"):
            self.assertIn(phrase, desc)

    def test_user_facing_help_uses_natural_language(self):
        buf = StringIO()
        with redirect_stdout(buf):
            commands.handle_command("/help")
        text = strip_ansi(buf.getvalue())
        self.assertIn("自然语言", text)
        self.assertIn("无需输入代码或字段名", text)
        for internal in ("filters=", "agg=", "overview → query"):
            self.assertNotIn(internal, text)

    def test_run_tool_call_readonly_no_confirm(self):
        with mock.patch.object(tools, "_confirm_tool") as cf:
            out = tools.run_tool_call({"name": "table", "arguments": json.dumps({"path": self.src})})
        cf.assert_not_called()
        self.assertIn("表格概览", out)

    def test_run_tool_call_export_denied_then_allowed(self):
        out_path = os.path.join(self.dir, "new.xlsx")
        args = {"operation": "export", "path": self.src, "output": out_path, "purpose": "另存汇总"}
        tc = {"name": "table", "arguments": json.dumps(args)}
        buf = StringIO()
        with redirect_stdout(buf), mock.patch.object(tools, "_confirm_tool", return_value=("no", "先不导出")):
            res = tools.run_tool_call(tc)
        self.assertIn("用户拒绝", res)
        self.assertIn("先不导出", res)
        self.assertFalse(os.path.exists(out_path))
        buf = StringIO()
        with redirect_stdout(buf), mock.patch.object(tools, "_confirm_tool", return_value=("yes", "")):
            res = tools.run_tool_call(tc)
        self.assertIn("[已导出表格]", res)
        self.assertTrue(os.path.isfile(out_path))

    def test_run_tool_call_source_only_and_missing_source(self):
        out_path = os.path.join(self.dir, "source-only.csv")
        args = {"operation": "export", "source": self.src, "output": out_path}
        tc = {"name": "table", "arguments": json.dumps(args)}
        with redirect_stdout(StringIO()), mock.patch.object(tools, "_confirm_tool", return_value=("yes", "")):
            res = tools.run_tool_call(tc)
        self.assertIn("[已导出表格]", res)
        self.assertTrue(os.path.isfile(out_path))
        missing = {"name": "table", "arguments": json.dumps({"operation": "export", "output": "x.csv"})}
        with redirect_stdout(StringIO()), mock.patch.object(tools, "_confirm_tool", return_value=("yes", "")):
            res2 = tools.run_tool_call(missing)
        self.assertIn("必须提供 source", res2)

    def test_tools_command_lists_table(self):
        buf = StringIO()
        with redirect_stdout(buf):
            commands.handle_command("/tools")
        text = strip_ansi(buf.getvalue())
        self.assertIn("table", text)
        self.assertIn("按需确认", text)


if __name__ == "__main__":
    unittest.main()
