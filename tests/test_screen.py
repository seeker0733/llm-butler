"""滚动区（DECSTBM）与底部状态栏测试：单元 + pty + VT 模拟。"""
import unittest
from unittest import mock

from helpers import (MockServer, PtyTestMixin, ScreenWatcher, VTScreen, set_base, strip_ansi)
from qwen4chat import ui

UNREACHABLE = "http://127.0.0.1:9/v1"

SETUP_24 = "\x1b7\x1b[r\x1b[1;23r\x1b8\x1b[1A\x1b[1B\x1b7\x1b[24;1H\x1b[K\x1b8"
SYNC_30 = "\x1b7\x1b[r\x1b[1;29r\x1b8\x1b[1A\x1b[1B\x1b7\x1b[30;1H\x1b[K\x1b8"
TEARDOWN_30 = "\x1b7\x1b[30;1H\x1b[K\x1b8\x1b7\x1b[r\x1b8"


class FakeTTY:
    def __init__(self):
        self.chunks = []

    def isatty(self):
        return True

    def write(self, s):
        self.chunks.append(s)

    def flush(self):
        pass

    def text(self):
        return "".join(self.chunks)


class ScreenUnitTest(unittest.TestCase):
    def setUp(self):
        ui._SCREEN.update(active=False, rows=0, cols=0)

    def tearDown(self):
        ui._SCREEN.update(active=False, rows=0, cols=0)

    def _setup(self, size=(80, 24)):
        out, inp = FakeTTY(), FakeTTY()
        p1 = mock.patch.object(ui.sys, "stdout", out)
        p2 = mock.patch.object(ui.sys, "stdin", inp)
        p3 = mock.patch.object(ui, "_term_size", return_value=size)
        p1.start(); p2.start(); p3.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop); self.addCleanup(p3.stop)
        return out

    def test_setup_sync_teardown(self):
        out = self._setup((80, 24))
        self.assertTrue(ui.screen_setup())
        self.assertEqual(out.text(), SETUP_24)
        self.assertTrue(ui._SCREEN["active"])
        self.assertFalse(ui.screen_setup())          # 已激活不重复设置
        self.assertFalse(ui.screen_sync())           # 尺寸未变
        out.chunks.clear()
        with mock.patch.object(ui, "_term_size", return_value=(100, 30)):
            self.assertTrue(ui.screen_sync())
            self.assertEqual(out.text(), SYNC_30)
            self.assertEqual((ui._SCREEN["rows"], ui._SCREEN["cols"]), (30, 100))
            out.chunks.clear()
            ui.screen_teardown()
            self.assertEqual(out.text(), TEARDOWN_30)
        self.assertFalse(ui._SCREEN["active"])
        out.chunks.clear()
        ui.screen_teardown()                         # 未激活时无输出
        self.assertEqual(out.text(), "")

    def test_small_terminal_not_activated(self):
        out = self._setup((80, 7))
        self.assertFalse(ui.screen_setup())
        self.assertFalse(ui._SCREEN["active"])
        self.assertEqual(out.text(), "")

    def test_status_draw_and_clear(self):
        out = self._setup((80, 24))
        err = FakeTTY()
        ui.screen_setup()
        with mock.patch.object(ui.sys, "stderr", err):
            ui.show_status(12, 34.5)
            self.assertEqual(err.text(), "\x1b7\x1b[24;1H\x1b[K  ⚡ 12 tok · 34.5 tok/s\x1b8")
            err.chunks.clear()
            ui.clear_status()
            self.assertEqual(err.text(), "\x1b7\x1b[24;1H\x1b[K\x1b8")
            err.chunks.clear()
            ui.screen_teardown()
            ui.show_status(1, 1.0)                   # 未激活时不画状态栏
            ui.clear_status()
            self.assertEqual(err.text(), "")


class CursorClampTest(unittest.TestCase):
    """回归：光标落在滚动区之外（最后一行）时，输出会一直叠在最后一行，结束时又被状态栏擦掉。
    用迷你 VT 模拟器复现 Ghostty 的语义：光标在区域外时换行不滚动（index 只在区域内滚动）。"""

    def setUp(self):
        ui._SCREEN.update(active=False, rows=0, cols=0)

    def tearDown(self):
        ui._SCREEN.update(active=False, rows=0, cols=0)

    def _setup(self, size=(80, 24)):
        out, inp = FakeTTY(), FakeTTY()
        p1 = mock.patch.object(ui.sys, "stdout", out)
        p2 = mock.patch.object(ui.sys, "stdin", inp)
        p3 = mock.patch.object(ui, "_term_size", return_value=size)
        p1.start(); p2.start(); p3.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop); self.addCleanup(p3.stop)
        return out

    def test_old_sequence_sticks_on_last_row(self):
        """对照：只做 DECSC/DECSTBM/DECRC 时，最后一行上的光标会卡住（这就是原来的 bug）。"""
        vt = VTScreen(24, 80)
        vt.row, vt.col = 23, 0
        vt.feed("\x1b7\x1b[1;23r\x1b8")
        self.assertEqual(vt.row, 23)
        for i in range(1, 4):
            vt.feed(f"回答{i}\r\n")
        vt.feed("\x1b7\x1b[24;1H\x1b[K\x1b8")
        self.assertNotIn("回答1", vt.text())         # 全叠在最后一行又被清掉

    def test_setup_clamps_cursor_from_last_row(self):
        """启动时 shell 提示符停在最后一行：设置滚动区后光标要落回区域内，回答正常滚动。"""
        out = self._setup((80, 24))
        vt = VTScreen(24, 80)
        vt.row, vt.col = 23, 0                       # 模拟 shell 提示符在最后一行
        vt.feed("$ python3 qwen4-chat.py\r\n")
        self.assertEqual(vt.row, 23)
        ui.screen_setup()
        vt.feed(out.text())
        self.assertEqual((vt.top, vt.bottom), (0, 22))
        self.assertEqual(vt.row, 22)                 # 夹回区域底行
        for i in range(1, 6):
            vt.feed(f"回答第 {i} 行\r\n")
        vt.feed("\x1b7\x1b[24;1H\x1b[K\x1b8")       # 回答结束清状态栏
        text = vt.text()
        for i in range(1, 6):
            self.assertIn(f"回答第 {i} 行", text)
        self.assertEqual(text.split("\n")[-1].strip(), "")

    def test_setup_keeps_cursor_inside_region(self):
        """光标本来就在区域内时，建立滚动区不应改变它的位置。"""
        out = self._setup((80, 24))
        vt = VTScreen(24, 80)
        vt.row, vt.col = 10, 3
        ui.screen_setup()
        vt.feed(out.text())
        self.assertEqual((vt.top, vt.bottom), (0, 22))
        self.assertEqual((vt.row, vt.col), (10, 3))

    def test_sync_clamps_cursor_after_resize(self):
        """缩放后终端把滚动区重置为整屏、光标可能重排到最后一行；重建滚动区要夹回区域。"""
        out = self._setup((80, 24))
        ui.screen_setup()
        vt = VTScreen(24, 80)
        vt.feed(out.text())
        out.chunks.clear()
        vt.resize(18, 80)                            # 缩小到 18 行：整屏滚动区，光标在最后一行
        self.assertEqual(vt.row, 17)
        with mock.patch.object(ui, "_term_size", return_value=(80, 18)):
            self.assertTrue(ui.screen_sync())
        vt.feed(out.text())
        self.assertEqual((vt.top, vt.bottom), (0, 16))
        self.assertEqual(vt.row, 16)
        for i in range(1, 4):
            vt.feed(f"新回答 {i}\r\n")
        vt.feed("\x1b7\x1b[18;1H\x1b[K\x1b8")
        for i in range(1, 4):
            self.assertIn(f"新回答 {i}", vt.text())
        self.assertEqual(vt.text().split("\n")[-1].strip(), "")

    def test_teardown_keeps_cursor_position(self):
        """退出恢复整屏滚动时，光标留在原处，不跳到左上角。"""
        out = self._setup((80, 24))
        ui.screen_setup()
        vt = VTScreen(24, 80)
        vt.row, vt.col = 10, 0
        vt.feed(out.text())
        out.chunks.clear()
        vt.feed("bye\r\n")
        self.assertEqual(vt.row, 11)
        ui.screen_teardown()
        vt.feed(out.text())
        self.assertEqual((vt.top, vt.bottom), (0, 23))
        self.assertEqual(vt.row, 11)
        self.assertEqual(vt.text().split("\n")[-1].strip(), "")


class ScreenPtyTest(unittest.TestCase, PtyTestMixin):
    def setUp(self):
        self.srv = MockServer([{"chunks": [("content", "好的")]}])
        set_base(self.srv.base_url)

    def tearDown(self):
        self.srv.close()
        set_base(UNREACHABLE)

    def test_scroll_region_setup_and_restore(self):
        s = self.start(rows=24, cols=80, url=self.srv.base_url)
        self.assertIn(SETUP_24, s.buf)
        s.send("/exit\r")
        self.wait(s, "bye")
        self.assertTrue(s.until(lambda b: s.proc.poll() is not None, 5))
        self.assertIn("\x1b7\x1b[24;1H\x1b[K\x1b8\x1b7\x1b[r\x1b8", s.buf)
        # 滚动区恢复整屏（\x1b[r 后立刻恢复光标，随后是 shell 的输入回显）
        self.assertIn("\x1b7\x1b[r\x1b8", s.buf)

    def test_small_terminal_no_scroll_region(self):
        s = self.start(rows=6, cols=80, url=self.srv.base_url)
        self.assertNotIn("\x1b[1;5r", s.buf)
        self.assertNotIn("\x1b[24;1H", s.buf)
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_long_answer_scrolls_without_status_residue(self):
        lines = [f"行{i:02d}" for i in range(1, 33)]
        srv = MockServer([{"chunks": [("content", "\n".join(lines))]}])
        set_base(srv.base_url)
        self.addCleanup(srv.close)
        s = self.start(rows=24, cols=80, url=srv.base_url)
        w = ScreenWatcher(rows=24, cols=80)
        s.send("讲个长故事\r")
        self.wait(s, "prefill", 10)
        s.read(0.2)
        w.pump(s)
        text = w.vt.all_text()
        for ln in lines:
            self.assertIn(ln, text)
        self.assertNotIn("⚡", text)
        self.assertEqual(w.vt.text().split("\n")[-1].strip(), "")
        s.send("/exit\r")
        self.wait(s, "bye")
        self.assertTrue(s.until(lambda b: s.proc.poll() is not None, 5))
        w.pump(s)
        self.assertEqual(w.vt.text().split("\n")[-1].strip(), "")

    def test_status_bar_shown_during_slow_stream(self):
        srv = MockServer([{"chunks": [("content", "第一段"), ("content", "第二段")], "delay": 0.7}])
        set_base(srv.base_url)
        self.addCleanup(srv.close)
        s = self.start(rows=24, cols=80, url=srv.base_url)
        w = ScreenWatcher(rows=24, cols=80)
        s.send("慢一点\r")
        self.wait(s, "prefill", 12)
        s.read(0.2)
        raw = s.buf
        self.assertIn("⚡", raw)
        self.assertIn("\x1b[24;1H", raw)
        self.assertRegex(strip_ansi(raw), r"⚡ 2 tok · [\d.]+ tok/s")
        w.pump(s)
        self.assertIn("第一段第二段", w.vt.all_text())
        # 回答结束后状态栏已清除，最后一行（状态栏行）为空
        self.assertEqual(w.vt.text().split("\n")[-1].strip(), "")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_resize_during_chat_keeps_output_visible(self):
        """缩放终端（滚动区被终端重置、光标重排到最后一行）后，新回答应正常滚动可见，
        而不是全叠在最后一行、结束时又被状态栏擦掉。"""
        lines = [f"缩放后回答 {i:02d}" for i in range(1, 9)]
        srv = MockServer([{"chunks": [("content", "\n".join(lines))], "delay": 0.05}])
        set_base(srv.base_url)
        self.addCleanup(srv.close)
        s = self.start(rows=24, cols=80, url=srv.base_url)
        w = ScreenWatcher(rows=24, cols=80)
        w.pump(s)
        s.resize(18, 80)
        w.vt.resize(18, 80)                          # 终端缩小后光标在最后一行
        s.read(0.2)
        w.pump(s)
        s.send("缩放后提问\r")
        self.wait(s, "缩放后回答 08", 10)
        s.read(0.3)
        w.pump(s)
        text = w.vt.text()
        for ln in lines:
            self.assertIn(ln, text)
        self.assertEqual(text.split("\n")[-1].strip(), "")
        self.assertIn("❯", text)


if __name__ == "__main__":
    unittest.main()
