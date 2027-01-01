"""文档读取（docs.py）、read_document 工具、/docs 命令与 /file 文档块测试。"""
import os
import unittest
import zipfile
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from helpers import MockServer, cleanup, config, fresh_env, set_base, strip_ansi, tools
from qwen4chat import app, client, commands, docs


# ---------------------------------------------------------------- 构造最小 OOXML 文档

def make_docx(path):
    body = (
        '<w:p><w:r><w:t>第一段中文</w:t></w:r></w:p>'
        '<w:tbl>'
        '<w:tr><w:tc><w:p><w:r><w:t>甲</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>乙</w:t></w:r></w:p></w:tc></w:tr>'
        '<w:tr><w:tc><w:p><w:r><w:t>1</w:t><w:tab/><w:t>2</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>丙</w:t></w:r></w:p></w:tc></w:tr>'
        '</w:tbl>'
        '<w:p><w:r><w:t>末段</w:t><w:br/><w:t>换行后</w:t></w:r></w:p>'
    )
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           f'<w:body>{body}</w:body></w:document>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", xml)


def make_long_docx(path, n=80):
    """生成正文足够长的 docx，用于测试截断。"""
    body = "".join(f'<w:p><w:r><w:t>第{i}段：{("很长的文字内容" * 3)}</w:t></w:r></w:p>' for i in range(1, n + 1))
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           f'<w:body>{body}</w:body></w:document>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", xml)


def make_xlsx(path):
    ss = ('<?xml version="1.0" encoding="UTF-8"?>'
          '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
          '<si><t>名称</t></si><si><t>数量</t></si></sst>')
    wb = ('<?xml version="1.0" encoding="UTF-8"?>'
          '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
          '<sheets>'
          '<sheet name="销售" sheetId="1" r:id="rId1"/>'
          '<sheet name="汇总" sheetId="2" r:id="rId2"/>'
          '</sheets></workbook>')
    rels = ('<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet2.xml"/>'
            '</Relationships>')
    s1 = ('<?xml version="1.0" encoding="UTF-8"?>'
          '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
          '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
          '<row r="2"><c r="A2"><v>42</v></c><c r="B2" t="b"><v>1</v></c>'
          '<c r="C2" t="inlineStr"><is><t>内联文本</t></is></c></row>'
          '</sheetData></worksheet>')
    s2 = ('<?xml version="1.0" encoding="UTF-8"?>'
          '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
          '<row r="1"><c r="A1" t="inlineStr"><is><t>合计</t></is></c><c r="B1"><v>99</v></c></row>'
          '</sheetData></worksheet>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        z.writestr("xl/sharedStrings.xml", ss)
        z.writestr("xl/worksheets/sheet1.xml", s1)
        z.writestr("xl/worksheets/sheet2.xml", s2)


def _slide_xml(lines):
    paras = "".join(f'<a:p><a:r><a:t>{ln}</a:t></a:r></a:p>' for ln in lines)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            f'<p:cSld><p:spTree><p:sp><p:txBody>{paras}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>')


def make_pptx(path):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("ppt/slides/slide1.xml", _slide_xml(["第一页标题", "第一页正文"]))
        z.writestr("ppt/slides/slide2.xml", _slide_xml(["第二页"]))
        z.writestr("ppt/slides/slide10.xml", _slide_xml(["第十页"]))


def no_libs(*_names):
    """把 docs._has_mod 打成“所有 Python 库都未安装”，强制走 zip/XML 兜底路径。"""
    return mock.patch.object(docs, "_has_mod", return_value=False)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()

    def tearDown(self):
        cleanup(self.dir)

    def _path(self, name):
        return os.path.join(self.dir, name)


class PureHelperTest(unittest.TestCase):
    def test_is_document(self):
        for p in ("a.pdf", "B.DOCX", "x.xlsx", "y.pptx", "/t/z.doc", "a.rtf", "b.ods"):
            self.assertTrue(docs.is_document(p), p)
        for p in ("a.txt", "a.py", "a.md", "noext", "", None, "a.pdf.bak"):
            self.assertFalse(docs.is_document(p), p)

    def test_parse_range(self):
        self.assertEqual(docs._parse_range(None, 3), [0, 1, 2])
        self.assertEqual(docs._parse_range("all", 3), [0, 1, 2])
        self.assertEqual(docs._parse_range("*", 2), [0, 1])
        self.assertEqual(docs._parse_range("1-3,5", 6), [0, 1, 2, 4])
        self.assertEqual(docs._parse_range("3-1", 4), [0, 1, 2])
        self.assertEqual(docs._parse_range("2，4", 4), [1, 3])
        self.assertEqual(docs._parse_range("1", 1), [0])
        self.assertEqual(docs._parse_range("1-9", 3), [0, 1, 2])  # 越界忽略
        with self.assertRaises(docs.DocError):
            docs._parse_range("abc", 3)
        with self.assertRaises(docs.DocError):
            docs._parse_range("9", 3)  # 全部越界
        self.assertEqual(docs._parse_range("1", 0), [])

    def test_span_text(self):
        self.assertEqual(docs._span_text([1, 2, 3], 3, "页"), "共 3 页")
        self.assertEqual(docs._span_text([2], 3, "页"), "共 3 页，已读第 2 页")
        self.assertEqual(docs._span_text([2, 3, 4], 10, "页"), "共 10 页，已读第 2-4 页（3 页）")

    def test_pick_sheets(self):
        names = ["销售", "汇总", "明细"]
        self.assertEqual(docs._pick_sheets(names, None), names)
        self.assertEqual(docs._pick_sheets(names, "all"), names)
        self.assertEqual(docs._pick_sheets(names, "汇总"), ["汇总"])
        self.assertEqual(docs._pick_sheets(names, "1,3"), ["销售", "明细"])
        self.assertEqual(docs._pick_sheets(names, "2 2"), ["汇总"])
        with self.assertRaises(docs.DocError) as cm:
            docs._pick_sheets(names, "不存在")
        self.assertIn("找不到工作表", str(cm.exception))
        self.assertIn("销售", str(cm.exception))

    def test_col_index_and_cell_str(self):
        self.assertEqual(docs._col_index("A1"), 0)
        self.assertEqual(docs._col_index("Z9"), 25)
        self.assertEqual(docs._col_index("AA1"), 26)
        self.assertEqual(docs._col_index("BC12"), 54)
        self.assertEqual(docs._cell_str(None), "")
        self.assertEqual(docs._cell_str(True), "TRUE")
        self.assertEqual(docs._cell_str(3.0), "3")
        self.assertEqual(docs._cell_str(3.5), "3.5")
        self.assertEqual(docs._cell_str(" a \n b "), "a b")


class ProbeTest(unittest.TestCase):
    def _probe(self, mods, bins):
        with mock.patch.object(docs, "_has_mod", side_effect=lambda n: n in mods), \
                mock.patch.object(docs, "_has_bin", side_effect=lambda n: n in bins):
            return {it["key"]: it for it in docs.probe()}

    def test_all_missing(self):
        r = self._probe(set(), set())
        self.assertEqual(r["pdf"]["status"], "missing")
        self.assertTrue(any("pip install pymupdf" in c for c in r["pdf"]["install"]))
        self.assertTrue(any("brew install poppler" in c for c in r["pdf"]["install"]))
        self.assertEqual(r["docx"]["status"], "fallback")
        self.assertEqual(r["docx"]["fallback"], ["内置 zip/XML 解析"])
        self.assertTrue(any("pip install python-docx" in c for c in r["docx"]["install"]))
        self.assertEqual(r["xlsx"]["status"], "fallback")
        self.assertTrue(any("pip install openpyxl" in c for c in r["xlsx"]["install"]))
        self.assertEqual(r["pptx"]["status"], "fallback")
        self.assertTrue(any("pip install python-pptx" in c for c in r["pptx"]["install"]))
        self.assertEqual(r["doc"]["status"], "missing")
        self.assertEqual(r["xls"]["status"], "missing")
        self.assertEqual(r["ppt"]["status"], "missing")
        for k in ("doc", "xls", "ppt"):
            self.assertTrue(any("brew install --cask libreoffice" in c for c in r[k]["install"]))
        for it in r.values():
            self.assertIn("label", it)
            self.assertIn("exts", it)

    def test_all_present(self):
        mods = {"fitz", "pdfplumber", "pypdf", "docx", "openpyxl", "pptx"}
        bins = {"pdftotext", "textutil", "libreoffice"}
        r = self._probe(mods, bins)
        self.assertEqual(r["pdf"]["status"], "ok")
        self.assertEqual(r["pdf"]["best"], "fitz")
        self.assertEqual(r["docx"]["best"], "docx")
        self.assertEqual(r["xlsx"]["best"], "openpyxl")
        self.assertEqual(r["pptx"]["best"], "pptx")
        self.assertEqual(r["doc"]["status"], "ok")
        self.assertEqual(r["doc"]["best"], "textutil")
        self.assertEqual(r["xls"]["status"], "ok")
        self.assertEqual(r["xls"]["best"], "libreoffice")
        self.assertEqual(r["ppt"]["status"], "ok")
        for it in r.values():
            self.assertEqual(it["install"], [])

    def test_textutil_only_leaves_old_office_missing(self):
        r = self._probe(set(), {"textutil"})
        self.assertEqual(r["doc"]["status"], "ok")
        self.assertEqual(r["xls"]["status"], "missing")
        self.assertEqual(r["ppt"]["status"], "missing")

    def test_pip_command_uses_current_interpreter(self):
        r = self._probe(set(), set())
        cmds = r["xlsx"]["install"]
        self.assertTrue(any(docs.INSTALL_HINTS["openpyxl"] in c for c in cmds))
        self.assertIn("-m pip install openpyxl", docs.INSTALL_HINTS["openpyxl"])


class ExtractDocxTest(Base):
    def test_zip_fallback(self):
        p = self._path("a.docx")
        make_docx(p)
        with no_libs("docx"):
            text, info = docs.extract(p)
        self.assertIn("第一段中文", text)
        self.assertIn("甲 | 乙", text)
        self.assertIn("1 2 | 丙", text)
        self.assertIn("末段\n换行后", text)
        self.assertEqual(info["format"], "Word")
        self.assertEqual(info["tool"], "内置 zip/XML 解析")
        self.assertFalse(info["truncated"])
        self.assertTrue(any("python-docx" in h and "pip install python-docx" in h for h in info["hints"]))

    def test_zip_truncated(self):
        p = self._path("long.docx")
        make_long_docx(p)
        with no_libs("docx"):
            text, info = docs.extract(p, max_chars=200)
        self.assertEqual(len(text), 200)
        self.assertTrue(info["truncated"])

    def test_bad_docx(self):
        p = self._path("bad.docx")
        with open(p, "w") as f:
            f.write("not a zip")
        with no_libs("docx"), mock.patch.object(docs, "_has_bin", return_value=False):
            with self.assertRaises(docs.DocError) as cm:
                docs.extract(p)
        self.assertIn("无法解析 .docx", str(cm.exception))
        self.assertIn("pip install python-docx", str(cm.exception))

    def test_python_docx_used_when_available(self):
        try:
            import docx  # noqa: F401
        except Exception:
            self.skipTest("python-docx 未安装")
        # 用 python-docx 生成一个真实文档
        import docx
        p = self._path("real.docx")
        d = docx.Document()
        d.add_heading("标题一", level=1)
        d.add_paragraph("正文内容")
        t = d.add_table(rows=1, cols=2)
        t.cell(0, 0).text = "左"
        t.cell(0, 1).text = "右"
        d.save(p)
        text, info = docs.extract(p)
        self.assertEqual(info["tool"], "python-docx")
        self.assertIn("# 标题一", text)
        self.assertIn("正文内容", text)
        self.assertIn("左 | 右", text)


class ExtractXlsxTest(Base):
    def test_zip_fallback_all_sheets(self):
        p = self._path("a.xlsx")
        make_xlsx(p)
        with no_libs("openpyxl"):
            text, info = docs.extract(p)
        self.assertIn("## 工作表：销售（2 行）", text)
        self.assertIn("名称 | 数量", text)
        self.assertIn("42 | TRUE | 内联文本", text)
        self.assertIn("## 工作表：汇总（1 行）", text)
        self.assertIn("合计 | 99", text)
        self.assertEqual(info["format"], "Excel")
        self.assertEqual(info["detail"], "2 个工作表")
        self.assertTrue(any("openpyxl" in h and "pip install openpyxl" in h for h in info["hints"]))

    def test_zip_fallback_selected_sheet(self):
        p = self._path("a.xlsx")
        make_xlsx(p)
        with no_libs("openpyxl"):
            text, info = docs.extract(p, sheets="汇总")
            self.assertNotIn("销售", text)
            self.assertIn("合计 | 99", text)
            self.assertEqual(info["detail"], "2 个工作表，已读：汇总")
            text2, _ = docs.extract(p, sheets="1")
            self.assertIn("销售", text2)
            self.assertNotIn("汇总", text2)
            with self.assertRaises(docs.DocError):
                docs.extract(p, sheets="没有这个表")

    def test_openpyxl_used_when_available(self):
        try:
            import openpyxl  # noqa: F401
        except Exception:
            self.skipTest("openpyxl 未安装")
        import openpyxl
        p = self._path("real.xlsx")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "数据"
        ws.append(["项目", "金额"])
        ws.append(["A", 12.5])
        ws.append(["B", 3.0])
        wb.save(p)
        text, info = docs.extract(p)
        self.assertEqual(info["tool"], "openpyxl")
        self.assertIn("## 工作表：数据", text)
        self.assertIn("项目 | 金额", text)
        self.assertIn("A | 12.5", text)
        self.assertIn("B | 3", text)
        self.assertEqual(info["hints"], [])


class ExtractPptxTest(Base):
    def test_zip_fallback(self):
        p = self._path("a.pptx")
        make_pptx(p)
        with no_libs("pptx"):
            text, info = docs.extract(p)
        self.assertEqual(info["format"], "PPT")
        self.assertEqual(info["detail"], "共 3 页")
        self.assertTrue(any("python-pptx" in h for h in info["hints"]))
        self.assertLess(text.index("第一页标题"), text.index("第二页"))
        self.assertLess(text.index("第二页"), text.index("第十页"))
        self.assertIn("## 幻灯片 10", text)

    def test_zip_fallback_selected(self):
        p = self._path("a.pptx")
        make_pptx(p)
        with no_libs("pptx"):
            text, info = docs.extract(p, slides="2")
        self.assertIn("第二页", text)
        self.assertNotIn("第一页标题", text)
        self.assertEqual(info["detail"], "共 3 页，已读第 2 页")

    def test_bad_pptx(self):
        p = self._path("bad.pptx")
        with open(p, "w") as f:
            f.write("nope")
        with no_libs("pptx"):
            with self.assertRaises(docs.DocError) as cm:
                docs.extract(p)
        self.assertIn("无法解析 .pptx", str(cm.exception))
        self.assertIn("pip install python-pptx", str(cm.exception))

    def test_python_pptx_used_when_available(self):
        try:
            from pptx import Presentation
            from pptx.util import Inches
        except Exception:
            self.skipTest("python-pptx 未安装")
        p = self._path("real.pptx")
        prs = Presentation()
        s = prs.slides.add_slide(prs.slide_layouts[5])
        tb = s.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
        tb.text_frame.text = "幻灯片文字"
        prs.save(p)
        text, info = docs.extract(p)
        self.assertEqual(info["tool"], "python-pptx")
        self.assertIn("## 幻灯片 1", text)
        self.assertIn("幻灯片文字", text)


class ExtractPdfTest(Base):
    def _fake_pages(self, p, spec, max_chars):
        pages = [(1, "第一页内容"), (2, "第二页内容"), (3, "第三页内容")]
        idx = docs._parse_range(spec, len(pages), "页")
        return [(i + 1, pages[i][1]) for i in idx], len(pages), False

    def test_no_backend_gives_install_hints(self):
        p = self._path("a.pdf")
        with open(p, "wb") as f:
            f.write(b"%PDF-1.4 fake")
        with mock.patch.object(docs, "_has_mod", return_value=False), \
                mock.patch.object(docs, "_has_bin", return_value=False):
            with self.assertRaises(docs.DocError) as cm:
                docs.extract(p)
        msg = str(cm.exception)
        self.assertIn("没有可用的 PDF 解析工具", msg)
        self.assertIn("pip install pymupdf", msg)
        self.assertIn("brew install poppler", msg)

    def test_backend_pages_and_headings(self):
        p = self._path("a.pdf")
        with open(p, "wb") as f:
            f.write(b"%PDF-1.4 fake")
        with mock.patch.object(docs, "_has_mod", side_effect=lambda n: n == "fitz"), \
                mock.patch.object(docs, "_has_bin", return_value=False), \
                mock.patch.object(docs, "_pdf_fitz", side_effect=self._fake_pages):
            text, info = docs.extract(p)
            self.assertIn("[第 1 页]\n第一页内容", text)
            self.assertIn("[第 3 页]\n第三页内容", text)
            self.assertEqual(info["format"], "PDF")
            self.assertEqual(info["tool"], "PyMuPDF (fitz)")
            self.assertEqual(info["detail"], "共 3 页")
            self.assertFalse(info["truncated"])
            text2, info2 = docs.extract(p, pages="2")
            self.assertIn("第二页内容", text2)
            self.assertNotIn("第一页内容", text2)
            self.assertEqual(info2["detail"], "共 3 页，已读第 2 页")

    def test_backend_truncates(self):
        p = self._path("a.pdf")
        with open(p, "wb") as f:
            f.write(b"%PDF-1.4 fake")

        def long_pages(pp, spec, mc):
            return [(1, "长" * 300)], 1, False

        with mock.patch.object(docs, "_has_mod", side_effect=lambda n: n == "fitz"), \
                mock.patch.object(docs, "_has_bin", return_value=False), \
                mock.patch.object(docs, "_pdf_fitz", side_effect=long_pages):
            text, info = docs.extract(p, max_chars=200)
        self.assertEqual(len(text), 200)
        self.assertTrue(info["truncated"])

    def test_backend_docerror_propagates(self):
        p = self._path("enc.pdf")
        with open(p, "wb") as f:
            f.write(b"%PDF-1.4 fake")

        def locked(pp, spec, mc):
            raise docs.DocError("PDF 已加密，需要密码才能读取")

        with mock.patch.object(docs, "_has_mod", side_effect=lambda n: n == "fitz"), \
                mock.patch.object(docs, "_has_bin", return_value=False), \
                mock.patch.object(docs, "_pdf_fitz", side_effect=locked):
            with self.assertRaises(docs.DocError) as cm:
                docs.extract(p)
        self.assertIn("加密", str(cm.exception))

    def test_backend_exception_falls_through(self):
        p = self._path("a.pdf")
        with open(p, "wb") as f:
            f.write(b"%PDF-1.4 fake")
        with mock.patch.object(docs, "_has_mod", side_effect=lambda n: n == "fitz"), \
                mock.patch.object(docs, "_has_bin", return_value=False), \
                mock.patch.object(docs, "_pdf_fitz", side_effect=RuntimeError("boom")):
            with self.assertRaises(docs.DocError) as cm:
                docs.extract(p)
        self.assertIn("PDF 解析失败", str(cm.exception))
        self.assertIn("boom", str(cm.exception))

    def test_real_pdf_if_fitz_available(self):
        try:
            import fitz
        except Exception:
            self.skipTest("PyMuPDF 未安装")
        p = self._path("real.pdf")
        d = fitz.open()
        for txt in ("Alpha page", "Beta page"):
            page = d.new_page()
            page.insert_text((72, 72), txt)
        d.save(p)
        d.close()
        text, info = docs.extract(p)
        self.assertEqual(info["format"], "PDF")
        self.assertIn("Alpha page", text)
        self.assertIn("Beta page", text)
        self.assertEqual(info["detail"], "共 2 页")


class ExtractLegacyAndErrorsTest(Base):
    def test_legacy_text_without_tools(self):
        p = self._path("a.doc")
        with open(p, "wb") as f:
            f.write(b"\xd0\xcf\x11\xe0fake")
        with mock.patch.object(docs, "_has_bin", return_value=False):
            with self.assertRaises(docs.DocError) as cm:
                docs.extract(p)
        self.assertIn("libreoffice", str(cm.exception))
        self.assertIn("brew install --cask libreoffice", str(cm.exception))

    def test_legacy_sheet_without_libreoffice(self):
        p = self._path("a.xls")
        with open(p, "wb") as f:
            f.write(b"fake")
        with mock.patch.object(docs, "_has_bin", return_value=False):
            with self.assertRaises(docs.DocError) as cm:
                docs.extract(p)
        self.assertIn(".xls", str(cm.exception))
        self.assertIn("libreoffice", str(cm.exception))

    def test_legacy_rtf_with_textutil_if_available(self):
        if not docs._has_bin("textutil"):
            self.skipTest("textutil 不可用（非 macOS）")
        p = self._path("a.rtf")
        with open(p, "w") as f:
            f.write(r"{\rtf1\ansi Hello RTF 中文\par}")
        text, info = docs.extract(p)
        self.assertEqual(info["format"], "RTF")
        self.assertEqual(info["tool"], "textutil")
        self.assertIn("Hello RTF", text)

    def test_extract_errors(self):
        with self.assertRaises(docs.DocError) as cm:
            docs.extract(self._path("nope.pdf"))
        self.assertIn("文件不存在", str(cm.exception))
        with self.assertRaises(docs.DocError) as cm:
            docs.extract(self.dir)
        self.assertIn("目录", str(cm.exception))
        txt = self._path("a.txt")
        with open(txt, "w") as f:
            f.write("hi")
        with self.assertRaises(docs.DocError) as cm:
            docs.extract(txt)
        self.assertIn("不支持的文档类型", str(cm.exception))
        empty = self._path("e.docx")
        open(empty, "w").close()
        with self.assertRaises(docs.DocError) as cm:
            docs.extract(empty)
        self.assertIn("0 字节", str(cm.exception))
        big = self._path("big.pdf")
        with open(big, "wb") as f:
            f.write(b"x" * 100)
        with mock.patch.object(docs, "MAX_DOC_BYTES", 10):
            with self.assertRaises(docs.DocError) as cm:
                docs.extract(big)
        self.assertIn("过大", str(cm.exception))
        with self.assertRaises(docs.DocError):
            docs.extract("")


class ReadDocumentToolTest(Base):
    def test_read_document_docx_fallback(self):
        p = self._path("报告.docx")
        make_docx(p)
        with no_libs("docx"):
            r = tools._tool_read_document(p)
        self.assertTrue(r.startswith(f"[文档 {p}｜Word｜"), r[:80])
        self.assertIn("工具 内置 zip/XML 解析", r)
        self.assertIn("字节]", r)
        self.assertIn("第一段中文", r)
        self.assertIn("python-docx", r)  # 兜底提示

    def test_read_document_truncation_note(self):
        p = self._path("long.docx")
        make_long_docx(p)
        with no_libs("docx"):
            r = tools._tool_read_document(p, max_chars=500)
        self.assertIn("内容已截断到 500 字符", r)

    def test_read_document_non_document_falls_back_to_read_file(self):
        p = self._path("a.txt")
        with open(p, "w") as f:
            f.write("hello\nworld\n")
        r = tools._tool_read_document(p)
        self.assertIn("[文件 ", r)
        self.assertIn("1: hello", r)

    def test_read_document_missing_pdf_tools(self):
        p = self._path("a.pdf")
        with open(p, "wb") as f:
            f.write(b"%PDF-1.4 fake")
        with mock.patch.object(docs, "_has_mod", return_value=False), \
                mock.patch.object(docs, "_has_bin", return_value=False):
            r = tools._tool_read_document(p)
        self.assertIn("[无法读取文档]", r)
        self.assertIn("pip install pymupdf", r)
        self.assertIn("brew install poppler", r)

    def test_read_document_errors(self):
        self.assertIn("不能为空", tools._tool_read_document(""))
        self.assertIn("不存在", tools._tool_read_document(self._path("no.pdf")))
        self.assertIn("这是目录", tools._tool_read_document(self.dir))

    def test_read_file_rejects_document(self):
        p = self._path("a.docx")
        make_docx(p)
        r = tools._tool_read_file(p)
        self.assertIn("read_document", r)
        self.assertIn(".docx", r)

    def test_read_document_registered(self):
        spec = tools.TOOLS["read_document"]
        self.assertFalse(spec["confirm"])
        props = spec["schema"]["function"]["parameters"]["properties"]
        for k in ("path", "max_chars", "pages", "sheets", "slides"):
            self.assertIn(k, props)
        self.assertEqual(spec["schema"]["function"]["parameters"]["required"], ["path"])


class CommandsAndClientTest(Base):
    def test_docs_command_listed(self):
        self.assertIn("docs", config.COMMANDS)
        self.assertIn("文档", config.COMMAND_DESC["docs"])

    def test_cmd_docs_output(self):
        fake = [
            {"key": "pdf", "label": "PDF", "exts": ".pdf", "status": "ok", "best": "fitz",
             "fallback": [], "primary_ok": ["fitz"], "install": [], "note": ""},
            {"key": "xlsx", "label": "Excel", "exts": ".xlsx", "status": "fallback", "best": None,
             "fallback": ["内置 zip/XML 解析"], "primary_ok": [],
             "install": ["pip install openpyxl"], "note": "兜底说明"},
            {"key": "ppt", "label": "旧PPT", "exts": ".ppt/.odp", "status": "missing", "best": None,
             "fallback": [], "primary_ok": [],
             "install": ["brew install --cask libreoffice"], "note": ""},
        ]
        out = StringIO()
        with mock.patch.object(docs, "probe", return_value=fake), redirect_stdout(out):
            commands.cmd_docs()
        s = strip_ansi(out.getvalue())
        self.assertIn("文档读取环境", s)
        self.assertIn("✅ 可用", s)
        self.assertIn("PyMuPDF (fitz)", s)
        self.assertIn("⚠️ 兜底", s)
        self.assertIn("内置 zip/XML 解析", s)
        self.assertIn("可选增强：pip install openpyxl", s)
        self.assertIn("❌ 缺失", s)
        self.assertIn("安装命令：brew install --cask libreoffice", s)
        self.assertIn("兜底说明", s)
        self.assertIn("read_document", s)

    def test_docs_command_via_handle(self):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(commands.handle_command("/docs"), "handled")
        self.assertIn("文档读取环境", out.getvalue())

    def test_help_mentions_docs(self):
        out = StringIO()
        with redirect_stdout(out):
            commands.cmd_help()
        s = out.getvalue()
        self.assertIn("/docs", s)
        self.assertIn("read_document", s)
        self.assertIn("安装", s)

    def test_read_file_block_document(self):
        p = self._path("a.docx")
        make_docx(p)
        with no_libs("docx"):
            r = client.read_file_block(p)
        self.assertIn(f"[文档: {p}｜Word｜", r)
        self.assertIn("第一段中文", r)
        self.assertIn("python-docx", r)
        long_p = self._path("long.docx")
        make_long_docx(long_p)
        with no_libs("docx"):
            r2 = client.read_file_block(long_p, token_budget=250)
        self.assertIn("已截断", r2)

    def test_read_file_block_document_error(self):
        p = self._path("a.pdf")
        with open(p, "wb") as f:
            f.write(b"%PDF-1.4 fake")
        with mock.patch.object(docs, "_has_mod", return_value=False), \
                mock.patch.object(docs, "_has_bin", return_value=False):
            r = client.read_file_block(p)
        self.assertIn("[文档读取失败:", r)
        self.assertIn("pip install pymupdf", r)

    def test_send_with_document_file(self):
        p = self._path("a.docx")
        make_docx(p)
        srv = MockServer([{"chunks": [("content", "读到了")]}])
        set_base(srv.base_url)
        self.addCleanup(srv.close)
        with no_libs("docx"), redirect_stdout(StringIO()):
            app.send("总结文档", files=[p])
        u = srv.last_user()
        self.assertIn("第一段中文", u)
        self.assertIn("总结文档", u)
        self.assertIn("[文档: " + p, u)

    def test_base_system_mentions_document_workflow(self):
        self.assertIn("read_document", config.BASE_SYSTEM)
        self.assertIn("run_command", config.BASE_SYSTEM)
        self.assertIn("安装", config.BASE_SYSTEM)
        msgs = client.build_messages()
        self.assertIn(config.BASE_SYSTEM, msgs[0]["content"])


if __name__ == "__main__":
    unittest.main()
