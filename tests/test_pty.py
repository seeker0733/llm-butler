"""TTY 行编辑器交互测试（pty）：命令菜单、补全、历史、编辑键、退出。"""
import re
import unittest

from helpers import MockServer, PtyTestMixin, ScreenWatcher, set_base

UNREACHABLE = "http://127.0.0.1:9/v1"


class PtyMenuTest(unittest.TestCase, PtyTestMixin):
    def setUp(self):
        self.srv = MockServer([{"chunks": [("content", "好的")]}])
        set_base(self.srv.base_url)

    def tearDown(self):
        self.srv.close()
        set_base(UNREACHABLE)

    def test_boot_protocol_and_exit(self):
        s = self.start(url=self.srv.base_url)
        self.wait_plain(s, "\x1b[?2004h")
        self.wait_plain(s, "\x1b[>1u")
        s.send("/exit\r")
        self.wait(s, "bye")
        self.assertTrue(s.until(lambda b: not s.proc.poll() is None, 5) or s.proc.poll() is not None)
        self.assertIn("\x1b[<u", s.buf)
        self.assertIn("\x1b[?2004l", s.buf)

    def test_menu_lists_all_commands(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("/")
        s.read(0.4)
        screen = w.text(s)
        cmds = re.findall(r"/([a-z]+)[ \t]{2,}", screen)
        self.assertEqual(len(cmds), 21, screen)
        for c in ("new", "save", "compact", "ctx", "docs", "tools", "exit", "retry", "undo"):
            self.assertIn(c, cmds)
        # 菜单打开时 ↑ 选中最后一项（exit），并高亮显示
        s.send("\x1b[A")
        s.read(0.3)
        screen = w.text(s)
        self.assertRegex(screen, r"❯ /exit\s+退出")
        # 再 ↓ 回到第一项
        s.send("\x1b[B")
        s.read(0.3)
        self.assertRegex(w.text(s), r"❯ /new\s+新会话")
        s.send("\x1b")
        s.read(0.2)
        s.send("\x15")  # Ctrl+U 清空
        s.read(0.2)
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_menu_filter_and_no_match(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("/s")
        s.read(0.4)
        screen = w.text(s)
        cmds = re.findall(r"/([a-z]+)[ \t]{2,}", screen)
        self.assertEqual(sorted(cmds), ["save", "system"], screen)
        s.send("zz")
        s.read(0.3)
        self.assertIn("（没有匹配的命令）", w.text(s))
        s.send("\x15")
        s.read(0.2)
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_menu_enter_arg_command_fills_placeholder(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("/sys")
        s.read(0.3)
        s.send("\x1b[B")  # 选中 system
        s.read(0.3)
        self.assertRegex(w.text(s), r"❯ /system\s+查看")
        s.send("\r")      # 回车：填入 "/system " 但不执行
        s.read(0.3)
        self.assertIn("❯ /system", w.text(s))
        self.assertNotIn("已设置系统提示", w.text(s))
        s.send("你是测试助手\r")
        self.wait(s, "已设置系统提示")
        s.send("/system\r")
        self.wait(s, "系统提示：你是测试助手")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_menu_enter_direct_command(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("/th")
        s.read(0.3)
        s.send("\x1b[B")
        s.read(0.2)
        s.send("\r")
        self.wait(s, "思考 关")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_menu_esc_cancels_selection(self):
        s = self.start(url=self.srv.base_url)
        s.send("/he")
        s.read(0.3)
        s.send("\x1b[B")
        s.read(0.3)
        s.send("\x1b")
        s.read(0.25)
        s.send("\r")
        self.wait(s, "未知命令：/he")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_tab_completion_single_and_multi(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("/pre")
        s.read(0.2)
        s.send("\t")
        s.read(0.3)
        self.assertIn("❯ /preset", w.text(s))
        s.send("co")
        s.read(0.2)
        s.send("\t")
        s.read(0.3)
        self.assertRegex(w.text(s), r"❯ /preset code\s")
        s.send("\r")
        self.wait(s, "已应用预设 code")
        # 多候选：Tab 列出菜单
        s.send("/")
        s.read(0.2)
        s.send("\t")
        s.read(0.3)
        self.assertIn("…还有 6 项", w.text(s))
        s.send("\x1b")
        s.read(0.2)
        s.send("\x15")
        s.read(0.2)
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_ctrl_c_and_ctrl_d(self):
        s = self.start(url=self.srv.base_url)
        s.send("abc")
        s.read(0.2)
        s.send("\x03")
        self.wait(s, "^C")
        # Ctrl+C 后编辑器重新开始，输入仍可用
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_ctrl_d_on_empty_exits(self):
        s = self.start(url=self.srv.base_url)
        s.send("\x04")
        self.wait(s, "bye")
        self.assertTrue(s.until(lambda b: s.proc.poll() is not None, 5))

    def test_cursor_editing_and_kill(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("abcd\x1b[D\x1b[D")  # 光标移到 b|c
        s.read(0.3)
        s.send("\x7f")              # 退格删 b → acd
        s.read(0.2)
        self.assertIn("❯ acd", w.text(s))
        s.send("\x1b[3~")           # Delete 删 c → ad
        s.read(0.2)
        self.assertIn("❯ ad", w.text(s))
        s.send("\x01\x05X")         # Home/End 后追加 X → adX
        s.read(0.2)
        self.assertIn("❯ adX", w.text(s))
        s.send("\x17")              # Ctrl+W 删整词 → 空
        s.read(0.2)
        s.send("hello world\x01\x0b")  # Home + Ctrl+K 删到行尾 → 空
        s.read(0.3)
        self.assertNotIn("hello", w.text(s).split("❯")[-1])
        s.send("ok\r")
        self.wait(s, "好的")
        self.assertEqual(self.srv.last_user(), "ok")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_wide_chars_display(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("你好世界")
        s.read(0.3)
        self.assertIn("❯ 你好世界", w.text(s))
        s.send("\x7f")
        s.read(0.2)
        self.assertIn("❯ 你好世", w.text(s))
        s.send("\r")
        self.wait(s, "好的")
        self.assertEqual(self.srv.last_user(), "你好世")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_narrow_terminal_menu_truncated(self):
        s = self.start(rows=14, cols=64, url=self.srv.base_url)
        w = ScreenWatcher(rows=14, cols=64)
        s.send("/")
        s.read(0.4)
        screen = w.text(s)
        cmds = re.findall(r"/([a-z]+)[ \t]{2,}", screen)
        # rows=14 → 菜单最多 rows-2=12 条；cols=64 时描述不换行
        self.assertEqual(len(cmds), 12, screen)
        self.assertIn("new", cmds)
        self.assertIn("docs", cmds)
        self.assertIn("compact", cmds)
        self.assertNotIn("ctx", cmds)
        self.assertNotIn("args", cmds)
        self.assertNotIn("exit", cmds)
        s.send("\x15")
        s.read(0.2)
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_history_persist_across_sessions(self):
        import tempfile
        d = tempfile.mkdtemp(prefix="q4hist-")
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        s1 = self.start(chat_dir=d, hist="1", url=self.srv.base_url)
        s1.send("/think\r")
        self.wait(s1, "思考 关")
        s1.send("/exit\r")
        self.wait(s1, "bye")
        s1.proc.wait(timeout=5)
        s2 = self.start(chat_dir=d, hist="1", url=self.srv.base_url)
        w = ScreenWatcher()
        s2.send("\x1b[A")  # 最近一条是 /exit
        s2.read(0.4)
        self.assertIn("❯ /exit", w.text(s2))
        s2.send("\x1b[A")  # 再上一条是 /think
        s2.read(0.4)
        self.assertIn("❯ /think", w.text(s2))
        s2.send("\x1b[A")  # 到最旧后保持
        s2.read(0.3)
        self.assertIn("❯ /think", w.text(s2))
        s2.send("\x1b[B")  # 向下回到 /exit
        s2.read(0.3)
        self.assertIn("❯ /exit", w.text(s2))
        s2.send("\x1b[B")  # 回到空草稿
        s2.read(0.3)
        self.assertNotIn("❯ /exit", w.text(s2))
        # 历史取回的 /exit 会带出菜单候选，但 ↑↓ 仍应翻历史而不是移动菜单
        s2.send("\x1b[A")
        s2.read(0.3)
        s2.send("\x1b[A")
        s2.read(0.4)
        self.assertIn("❯ /think", w.text(s2))
        s2.send("\r")
        self.wait(s2, "思考 关")
        s2.send("/exit\r")
        self.wait(s2, "bye")


if __name__ == "__main__":
    unittest.main()
