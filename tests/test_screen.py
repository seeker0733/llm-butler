"""滚动区（DECSTBM）与底部状态栏测试：单元 + pty + VT 模拟。"""
import unittest
from unittest import mock

from helpers import (MockServer, PtyTestMixin, ScreenWatcher, set_base, strip_ansi)
from qwen4chat import ui

UNREACHABLE = "http://127.0.0.1:9/v1"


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
        self.assertEqual(out.text(), "\x1b7\x1b[1;23r\x1b8")
        self.assertTrue(ui._SCREEN["active"])
        self.assertFalse(ui.screen_setup())          # 已激活不重复设置
        self.assertFalse(ui.screen_sync())           # 尺寸未变
        out.chunks.clear()
        with mock.patch.object(ui, "_term_size", return_value=(100, 30)):
            self.assertTrue(ui.screen_sync())
            self.assertEqual(out.text(), "\x1b7\x1b[r\x1b[1;29r\x1b8")
            self.assertEqual((ui._SCREEN["rows"], ui._SCREEN["cols"]), (30, 100))
            out.chunks.clear()
            ui.screen_teardown()
            self.assertEqual(out.text(), "\x1b7\x1b[30;1H\x1b[K\x1b8\x1b[r")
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


class ScreenPtyTest(unittest.TestCase, PtyTestMixin):
    def setUp(self):
        self.srv = MockServer([{"chunks": [("content", "好的")]}])
        set_base(self.srv.base_url)

    def tearDown(self):
        self.srv.close()
        set_base(UNREACHABLE)

    def test_scroll_region_setup_and_restore(self):
        s = self.start(rows=24, cols=80, url=self.srv.base_url)
        self.assertIn("\x1b7\x1b[1;23r\x1b8", s.buf)
        s.send("/exit\r")
        self.wait(s, "bye")
        self.assertTrue(s.until(lambda b: s.proc.poll() is not None, 5))
        self.assertIn("\x1b7\x1b[24;1H\x1b[K\x1b8\x1b[r", s.buf)
        # 滚动区恢复整屏（\x1b[r 是最后一条控制序列）
        self.assertTrue(s.buf.rstrip().endswith("\x1b[r"))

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


if __name__ == "__main__":
    unittest.main()
