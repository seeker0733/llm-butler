"""多行输入与 kitty 键盘协议测试（pty）：Shift/Alt/Ctrl+Enter、续行、跨行退格、历史、管道。"""
import os
import subprocess
import sys
import tempfile
import shutil
import unittest

from helpers import (ENTRY, MockServer, PtyTestMixin, REPO_ROOT, ScreenWatcher, set_base,
                     strip_ansi)

UNREACHABLE = "http://127.0.0.1:9/v1"
SHIFT_ENTER = "\x1b[13;2u"
ALT_ENTER = "\x1b[13;3u"
CTRL_ENTER = "\x1b[13;5u"


class MultilineTest(unittest.TestCase, PtyTestMixin):
    def setUp(self):
        self.srv = MockServer([{"chunks": [("content", "收到")]}])
        set_base(self.srv.base_url)

    def tearDown(self):
        self.srv.close()
        set_base(UNREACHABLE)

    def _wait_req(self, s, n=1, timeout=8):
        ok = s.until(lambda b: len(self.srv.requests) >= n, timeout)
        self.assertTrue(ok, "等待请求超时：" + strip_ansi(s.buf)[-400:])

    def test_csi_u_newline_variants(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("第一行" + SHIFT_ENTER + "第二行" + ALT_ENTER + "第三行" + CTRL_ENTER + "第四行")
        s.read(0.4)
        screen = w.text(s)
        self.assertIn("❯ 第一行", screen)
        self.assertRegex(screen, r"│\s+第二行")
        self.assertRegex(screen, r"│\s+第三行")
        self.assertRegex(screen, r"│\s+第四行")
        s.send("\r")
        self._wait_req(s)
        self.assertEqual(self.srv.last_user(), "第一行\n第二行\n第三行\n第四行")
        self.wait(s, "收到")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_csi_u_plain_enter_submits(self):
        s = self.start(url=self.srv.base_url)
        s.send("abc" + "\x1b[13u")
        self._wait_req(s)
        self.assertEqual(self.srv.last_user(), "abc")
        self.wait(s, "收到")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_esc_cr_and_lf(self):
        s = self.start(url=self.srv.base_url)
        s.send("a\x1b\rb\nc\r")
        self._wait_req(s)
        self.assertEqual(self.srv.last_user(), "a\nb\nc")
        self.wait(s, "收到")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_modify_other_keys(self):
        s = self.start(url=self.srv.base_url)
        s.send("x\x1b[27;2;13~y\x1b[27;1;13~")
        self._wait_req(s)
        self.assertEqual(self.srv.last_user(), "x\ny")
        self.wait(s, "收到")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_legacy_csi_tilde_enter(self):
        s = self.start(url=self.srv.base_url)
        s.send("m\x1b[13;2~n\x1b[13;5~o\r")
        self._wait_req(s)
        self.assertEqual(self.srv.last_user(), "m\nn\no")
        self.wait(s, "收到")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_backslash_continuation(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("line1\\\r")
        s.read(0.3)
        self.assertNotIn("收到", w.text(s))  # 未提交
        self.assertIn("❯ line1", w.text(s))
        s.send("line2\r")
        self._wait_req(s)
        self.assertEqual(self.srv.last_user(), "line1\nline2")
        self.wait(s, "收到")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_backspace_across_lines(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("ab" + SHIFT_ENTER + "cd")
        s.read(0.3)
        self.assertRegex(w.text(s), r"│\s+cd")
        s.send("\x7f\x7f")   # 删掉 c、d
        s.read(0.3)
        screen = w.text(s)
        self.assertNotIn("cd", screen.split("❯")[-1])
        s.send("\x7f")       # 再删换行符
        s.read(0.3)
        screen = w.text(s)
        self.assertIn("❯ ab", screen)
        self.assertNotIn("│", screen.split("❯")[-1])
        s.send("X\r")
        self._wait_req(s)
        self.assertEqual(self.srv.last_user(), "abX")
        self.wait(s, "收到")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_paste_multiline_and_crlf(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("\x1b[200~l1\r\nl2\r\nl3\x1b[201~")
        s.read(0.4)
        screen = w.text(s)
        self.assertIn("❯ l1", screen)
        self.assertRegex(screen, r"│\s+l2")
        self.assertRegex(screen, r"│\s+l3")
        s.send("\r")
        self._wait_req(s)
        self.assertEqual(self.srv.last_user(), "l1\nl2\nl3")
        self.wait(s, "收到")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_csi_u_ctrl_keys(self):
        s = self.start(url=self.srv.base_url)
        w = ScreenWatcher()
        s.send("hello world\x1b[119;5u")  # Ctrl+W 删词
        s.read(0.3)
        self.assertIn("❯ hello", w.text(s))
        s.send("there")
        s.read(0.3)
        self.assertIn("❯ hello there", w.text(s))
        s.send("\x1b[127;3u")             # Alt+Backspace 删词
        s.read(0.3)
        self.assertIn("❯ hello", w.text(s))
        s.send("you")
        s.read(0.3)
        self.assertIn("❯ hello you", w.text(s))
        s.send("\x1b[97;5u")              # Ctrl+A → 行首
        s.read(0.2)
        s.send("\x1b[107;5u")             # Ctrl+K → 删到行尾
        s.read(0.3)
        self.assertNotIn("hello", w.text(s).split("❯")[-1])
        s.send("final\r")
        self._wait_req(s)
        self.assertEqual(self.srv.last_user(), "final")
        self.wait(s, "收到")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_csi_u_esc_ctrl_c_ctrl_d(self):
        s = self.start(url=self.srv.base_url)
        s.send("/he")
        s.read(0.3)
        s.send("\x1b[B")
        s.read(0.3)
        s.send("\x1b[27u")   # CSI u 的 Esc：取消菜单选中
        s.read(0.3)
        s.send("\r")
        self.wait(s, "未知命令：/he")
        s.send("abc\x1b[99;5u")  # CSI u 的 Ctrl+C
        self.wait(s, "^C")
        s.send("\x1b[100;5u")    # CSI u 的 Ctrl+D（空输入退出）
        self.wait(s, "bye")
        self.assertTrue(s.until(lambda b: s.proc.poll() is not None, 5))

    def test_multiline_history_reload(self):
        d = tempfile.mkdtemp(prefix="q4mhist-")
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        s1 = self.start(chat_dir=d, hist="1", url=self.srv.base_url)
        s1.send("l1" + SHIFT_ENTER + "l2\r")
        self._wait_req(s1, 1)
        self.wait(s1, "收到")
        s1.send("/exit\r")
        self.wait(s1, "bye")
        s1.proc.wait(timeout=5)
        # 新会话：↑ 取回 /exit，再 ↑ 取回多行输入
        s2 = self.start(chat_dir=d, hist="1", url=self.srv.base_url)
        w = ScreenWatcher()
        s2.send("\x1b[A")
        s2.read(0.3)
        self.assertIn("❯ /exit", w.text(s2))
        s2.send("\x1b[A")
        s2.read(0.4)
        screen = w.text(s2)
        self.assertIn("❯ l1", screen)
        self.assertRegex(screen, r"│\s+l2")
        s2.send("\r")
        self._wait_req(s2, 2)
        self.assertEqual(self.srv.last_user(), "l1\nl2")
        self.wait(s2, "收到")
        s2.send("/exit\r")
        self.wait(s2, "bye")


class PipeModeTest(unittest.TestCase):
    def setUp(self):
        self.srv = MockServer([{"chunks": [("content", "管道回复")]}])
        self.dir = tempfile.mkdtemp(prefix="q4pipe-")

    def tearDown(self):
        self.srv.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, stdin):
        env = dict(os.environ, QWEN4_CHAT_DIR=self.dir, QWEN4_URL=self.srv.base_url,
                   QWEN4_INPUT_HIST="0", QWEN4_MODEL="test-model", TERM="dumb")
        return subprocess.run([sys.executable, ENTRY], input=stdin, capture_output=True,
                              text=True, env=env, cwd=REPO_ROOT, timeout=20)

    def test_pipe_no_escape_and_chat(self):
        r = self._run("hello\n/exit\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("\x1b[", r.stdout)
        self.assertIn("bye", r.stdout)
        self.assertIn("管道回复", r.stdout)
        self.assertEqual(self.srv.last_user(), "hello")

    def test_pipe_eof_exits(self):
        r = self._run("")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("bye", r.stdout)


if __name__ == "__main__":
    unittest.main()
