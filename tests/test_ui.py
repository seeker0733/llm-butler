import unittest
from io import StringIO

from helpers import strip_ansi, ui


class UITest(unittest.TestCase):
    def test_strip_ansi(self):
        self.assertEqual(strip_ansi("\x1b[1;36m❯\x1b[0m hi"), "❯ hi")

    def test_disp_width(self):
        self.assertEqual(ui._disp_width("abc"), 3)
        self.assertEqual(ui._disp_width("你好"), 4)
        self.assertEqual(ui._disp_width("a你b"), 4)

    def test_mdout_heading_bold_code(self):
        out = StringIO()
        md = ui._MdOut(out)
        md.feed("## 标题\n**粗体** 和 * 号\n`code` 结束\n")
        md.flush()
        self.assertEqual(strip_ansi(out.getvalue()), "标题\n粗体 和 * 号\ncode 结束\n")

    def test_mdout_cross_chunk(self):
        out = StringIO()
        md = ui._MdOut(out)
        md.feed("**粗")
        md.feed("体**")
        md.flush()
        self.assertEqual(strip_ansi(out.getvalue()), "粗体")

    def test_mdout_lone_star_and_hash_flush(self):
        out = StringIO()
        md = ui._MdOut(out)
        md.feed("a*")
        md.flush()
        self.assertEqual(strip_ansi(out.getvalue()), "a*")
        out2 = StringIO()
        md2 = ui._MdOut(out2)
        md2.feed("##")
        md2.flush()
        self.assertEqual(strip_ansi(out2.getvalue()), "##")

    def test_colors_depend_on_tty_flag(self):
        old = ui._TTY_OUT
        try:
            ui._TTY_OUT = False
            self.assertEqual(ui.dim("x"), "x")
            ui._TTY_OUT = True
            self.assertIn("\033[2m", ui.dim("x"))
            self.assertIn("\033[1;36m", ui._c("1;36", "x"))
        finally:
            ui._TTY_OUT = old

    def test_screen_inactive_in_non_tty(self):
        self.assertFalse(ui.screen_setup())
        ui.show_status(1, 1.0)  # 不应抛异常
        ui.clear_status()
        ui.screen_teardown()


if __name__ == "__main__":
    unittest.main()
