"""CC 风格确认框的 pty 交互测试：diff 预览、编号选项、↑↓/数字键/Esc、拒绝原因回传。"""
import json
import os
import shutil
import tempfile
import unittest

from helpers import MockServer, PtyTestMixin, ScreenWatcher, set_base, strip_ansi

UNREACHABLE = "http://127.0.0.1:9/v1"


class ConfirmTest(unittest.TestCase, PtyTestMixin):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="q4conf-")
        self.chat = tempfile.mkdtemp(prefix="q4conf-chat-")
        self.addCleanup(lambda: shutil.rmtree(self.work, ignore_errors=True))
        self.addCleanup(lambda: shutil.rmtree(self.chat, ignore_errors=True))
        self.srv = None

    def tearDown(self):
        if self.srv:
            self.srv.close()
        set_base(UNREACHABLE)

    def _srv(self, script):
        self.srv = MockServer(script)
        set_base(self.srv.base_url)
        return self.srv

    def _start(self):
        # 以 work 目录为 cwd 并使用相对路径，避免确认框里的路径过长被折行
        return self.start(chat_dir=self.chat, url=self.srv.base_url, cwd=self.work)

    def _path(self, name):
        return name

    def _abs(self, name):
        return os.path.join(self.work, name)

    def test_write_file_diff_box_and_default_allow(self):
        target = self._path("t.py")
        with open(self._abs(target), "w") as f:
            f.write("a = 1\nb = 2\n")
        srv = self._srv([
            {"tool_calls": [{"id": "c1", "name": "write_file",
                             "arguments": json.dumps({"path": target, "content": "a = 1\nb = 20\n"})}]},
            {"chunks": [("content", "已改好")]},
        ])
        s = self._start()
        s.send("改文件\r")
        self.wait(s, "1. 允许本次")
        plain = strip_ansi(s.buf)
        # 边框与标题
        self.assertIn("╭─ 写入文件 ", plain)
        self.assertIn("覆盖已有文件", plain)
        self.assertIn("改动 +1 -1", plain)
        self.assertIn("-b = 2", plain)
        self.assertIn("+b = 20", plain)
        self.assertIn("2. 本会话总是允许 write_file（仍会备份并做语法检查）", plain)
        self.assertIn("3. 拒绝并说明原因", plain)
        # 着色：+ 绿、- 红、边框青色
        self.assertIn("\x1b[32m+b = 20", s.buf)
        self.assertIn("\x1b[31m-b = 2", s.buf)
        self.assertIn("\x1b[36m╭─", s.buf)
        self.assertIn("\x1b[1;36m❯", s.buf)
        # 默认高亮 1，直接回车 = 允许本次
        self.assertIn("1. 允许本次", strip_ansi(s.buf))
        s.send("\r")
        self.wait(s, "已允许本次")
        self.wait(s, "已改好")
        with open(self._abs(target)) as f:
            self.assertEqual(f.read(), "a = 1\nb = 20\n")
        bdir = os.path.join(self.chat, "backups")
        bs = os.listdir(bdir)
        self.assertEqual(len(bs), 1)
        with open(os.path.join(bdir, bs[0])) as f:
            self.assertEqual(f.read(), "a = 1\nb = 2\n")
        # 第二次请求里带上了工具结果（含备份提示）
        tool_msgs = [m for m in srv.requests[1]["messages"] if m.get("role") == "tool"]
        self.assertIn("[已覆盖文件]", tool_msgs[0]["content"])
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_always_allow_skips_next_prompt(self):
        t2, t3 = self._path("t2.txt"), self._path("t3.txt")
        srv = self._srv([
            {"tool_calls": [{"id": "c1", "name": "write_file",
                             "arguments": json.dumps({"path": t2, "content": "first\n"})}]},
            {"chunks": [("content", "第一次写好")]},
            {"tool_calls": [{"id": "c2", "name": "write_file",
                             "arguments": json.dumps({"path": t3, "content": "second\n"})}]},
            {"chunks": [("content", "第二次写好")]},
        ])
        s = self._start()
        s.send("写第一个\r")
        self.wait(s, "1. 允许本次")
        s.send("2")
        self.wait(s, "本会话将自动允许 write_file")
        self.wait(s, "第一次写好")
        with open(self._abs(t2)) as f:
            self.assertEqual(f.read(), "first\n")
        m = s.mark()
        s.send("写第二个\r")
        self.wait(s, "第二次写好")
        self.assertNotIn("1. 允许本次", strip_ansi(s.since(m)))
        with open(self._abs(t3)) as f:
            self.assertEqual(f.read(), "second\n")
        # 自动允许仍会做语法检查：非法 Python 依然回滚
        self.assertFalse(os.path.exists(self._abs("bad.py")))
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_deny_with_reason_passed_to_model(self):
        marker = self._path("marker")
        srv = self._srv([
            {"tool_calls": [{"id": "c1", "name": "run_command",
                             "arguments": json.dumps({"command": f"touch {marker}",
                                                      "purpose": "创建标记文件验证流程"})}]},
            {"chunks": [("content", "好的，不执行")]},
        ])
        s = self._start()
        s.send("跑命令\r")
        self.wait(s, "1. 允许本次")
        plain = strip_ansi(s.buf)
        self.assertIn("╭─ 执行命令 ", plain)
        self.assertIn("目的：创建标记文件验证流程", plain)
        self.assertIn("$ touch " + marker, plain)
        self.assertIn("超时 30s", plain)
        self.assertIn("本会话总是允许 run_command", plain)
        s.send("3")
        self.wait(s, "已拒绝")
        self.wait(s, "拒绝原因")
        s.send("不要动这个文件\r")
        self.wait(s, "好的，不执行")
        self.assertFalse(os.path.exists(self._abs(marker)))
        tool_msgs = [m for m in srv.requests[1]["messages"] if m.get("role") == "tool"]
        self.assertIn("用户拒绝", tool_msgs[0]["content"])
        self.assertIn("不要立即换一条命令重试同一目的", tool_msgs[0]["content"])
        self.assertIn("不要动这个文件", tool_msgs[0]["content"])
        self.assertIn("✗ 已拒绝", strip_ansi(s.buf))
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_deny_empty_reason(self):
        marker = self._path("marker2")
        srv = self._srv([
            {"tool_calls": [{"id": "c1", "name": "run_command",
                             "arguments": json.dumps({"command": f"touch {marker}"})}]},
            {"chunks": [("content", "明白")]},
        ])
        s = self._start()
        s.send("跑\r")
        self.wait(s, "1. 允许本次")
        s.send("n")  # 快捷键 n = 拒绝
        self.wait(s, "拒绝原因")
        s.send("\r")
        self.wait(s, "明白")
        self.assertFalse(os.path.exists(self._abs(marker)))
        tool_msgs = [m for m in srv.requests[1]["messages"] if m.get("role") == "tool"]
        self.assertIn("用户拒绝", tool_msgs[0]["content"])
        self.assertNotIn("用户说明", tool_msgs[0]["content"])
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_arrow_navigation_and_esc_cancels(self):
        marker = self._path("marker3")
        srv = self._srv([
            {"tool_calls": [{"id": "c1", "name": "run_command",
                             "arguments": json.dumps({"command": f"touch {marker}"})}]},
            {"chunks": [("content", "好")]},
        ])
        s = self._start()
        s.send("跑\r")
        self.wait(s, "1. 允许本次")
        s.send("\x1b[B")
        s.read(0.3)
        self.assertIn("❯ 2. 本会话总是允许 run_command", strip_ansi(s.buf))
        s.send("\x1b[B")
        s.read(0.3)
        self.assertIn("❯ 3. 拒绝并说明原因", strip_ansi(s.buf))
        s.send("\x1b[A")
        s.read(0.3)
        self.assertIn("❯ 2. 本会话总是允许 run_command", strip_ansi(s.buf))
        s.send("\x1b[A")
        s.read(0.3)
        self.assertIn("❯ 1. 允许本次", strip_ansi(s.buf))
        s.send("\x1b")
        self.wait(s, "已取消（视为拒绝）")
        self.wait(s, "好")
        self.assertFalse(os.path.exists(self._abs(marker)))
        tool_msgs = [m for m in srv.requests[1]["messages"] if m.get("role") == "tool"]
        self.assertIn("用户拒绝", tool_msgs[0]["content"])
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_arrow_redraw_keeps_block_in_place(self):
        """上下键重绘选项时，选项块不应逐次上移、提示行不应重复；长命令把选项挤到
        滚动区底行（重绘时触发滚动）也一样。"""
        cmd = "echo " + " ".join(f"part{i}" for i in range(1, 160))
        srv = self._srv([
            {"tool_calls": [{"id": "c1", "name": "run_command",
                             "arguments": json.dumps({"command": cmd})}]},
            {"chunks": [("content", "好")]},
        ])
        s = self._start()
        w = ScreenWatcher(rows=24, cols=80)
        s.send("跑\r")
        self.wait(s, "1. 允许本次")
        s.read(0.2)
        w.pump(s)
        for key in ("\x1b[B", "\x1b[B", "\x1b[A", "\x1b[B", "\x1b[A", "\x1b[A"):
            s.send(key)
            s.read(0.15)
            w.pump(s)
        screen = w.vt.text()
        hint = "↑↓ 选择 · 数字键直选 · Enter 确认 · Esc 取消"
        self.assertEqual(screen.count(hint), 1, screen)
        self.assertEqual(screen.count("1. 允许本次"), 1, screen)
        self.assertEqual(screen.count("2. 本会话总是允许 run_command"), 1, screen)
        self.assertEqual(screen.count("3. 拒绝并说明原因"), 1, screen)
        lines = [ln.rstrip() for ln in screen.split("\n")]
        i = next(k for k, ln in enumerate(lines) if "1. 允许本次" in ln)
        self.assertIn("2. 本会话总是允许 run_command", lines[i + 1])
        self.assertIn("3. 拒绝并说明原因", lines[i + 2])
        self.assertTrue(lines[i + 3].startswith(hint), lines[i + 3])
        # 光标停在提示行，清行后不再有残留
        s.send("\x1b")
        self.wait(s, "已取消（视为拒绝）")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_syntax_error_rollback_end_to_end(self):
        bad = self._path("bad.py")
        srv = self._srv([
            {"tool_calls": [{"id": "c1", "name": "write_file",
                             "arguments": json.dumps({"path": bad, "content": "def f(:\n    pass\n"})}]},
            {"chunks": [("content", "我写错了")]},
        ])
        s = self._start()
        s.send("写个坏文件\r")
        self.wait(s, "1. 允许本次")
        self.assertIn("新建文件", strip_ansi(s.buf))
        s.send("1")
        self.wait(s, "我写错了")
        self.assertFalse(os.path.exists(self._abs(bad)))
        tool_msgs = [m for m in srv.requests[1]["messages"] if m.get("role") == "tool"]
        self.assertIn("[已回滚]", tool_msgs[0]["content"])
        self.assertIn("Python 语法错误", tool_msgs[0]["content"])
        self.assertIn("已删除新写入的文件", strip_ansi(s.buf))
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_ask_user_selects_option(self):
        srv = self._srv([
            {"tool_calls": [{"id": "c1", "name": "ask_user",
                             "arguments": json.dumps({
                                 "question": "想怎么修这张图？",
                                 "options": ["裁剪（输出新文件）", "调色（输出新文件）",
                                             "去背景（输出新文件）", "其他（我来补充）"],
                                 "recommended": 2})}]},
            {"chunks": [("content", "好的，按你的选择来")]},
        ])
        s = self._start()
        s.send("修图\r")
        self.wait(s, "想怎么修这张图")
        self.wait(s, "4. 其他（我来补充）")
        plain = strip_ansi(s.buf)
        self.assertIn("❯ 2. 调色（输出新文件）", plain)   # recommended 默认高亮第 2 项
        self.assertIn("3. 去背景（输出新文件）", plain)
        s.send("4")                                      # 数字键 4 直选（已扩展到 1-4）
        self.wait(s, "已选择：4. 其他（我来补充）")
        self.wait(s, "好的，按你的选择来")
        tool_msgs = [m for m in srv.requests[1]["messages"] if m.get("role") == "tool"]
        self.assertEqual(tool_msgs[0]["content"], "[用户选择] 4. 其他（我来补充）")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_ask_user_esc_cancels_and_arrows(self):
        srv = self._srv([
            {"tool_calls": [{"id": "c1", "name": "ask_user",
                             "arguments": json.dumps({
                                 "question": "用哪个方案？",
                                 "options": ["方案 A", "方案 B", "方案 C"]})}]},
            {"chunks": [("content", "那我先说明方案")]},
            {"tool_calls": [{"id": "c2", "name": "ask_user",
                             "arguments": json.dumps({
                                 "question": "再选一次？",
                                 "options": ["是", "否"]})}]},
            {"chunks": [("content", "收到")]},
        ])
        s = self._start()
        s.send("选一下\r")
        self.wait(s, "用哪个方案")
        self.wait(s, "3. 方案 C")
        s.send("\x1b")                                   # Esc 取消
        self.wait(s, "用户未选择")
        self.wait(s, "那我先说明方案")
        tool_msgs = [m for m in srv.requests[1]["messages"] if m.get("role") == "tool"]
        self.assertIn("[用户取消]", tool_msgs[0]["content"])
        # 第二次：↓ 选中第 2 项后回车
        s.send("再问\r")
        self.wait(s, "再选一次")
        self.wait(s, "2. 否")
        s.send("\x1b[B")
        s.read(0.2)
        self.assertIn("❯ 2. 否", strip_ansi(s.buf))
        s.send("\r")
        self.wait(s, "已选择：2. 否")
        self.wait(s, "收到")
        tool_msgs2 = [m for m in srv.requests[3]["messages"] if m.get("role") == "tool"]
        self.assertEqual(tool_msgs2[-1]["content"], "[用户选择] 2. 否")
        s.send("/exit\r")
        self.wait(s, "bye")

    def test_y_a_shortcuts(self):
        t1, t2 = self._path("y.txt"), self._path("a.txt")
        srv = self._srv([
            {"tool_calls": [{"id": "c1", "name": "write_file",
                             "arguments": json.dumps({"path": t1, "content": "1"})}]},
            {"chunks": [("content", "y 完成")]},
            {"tool_calls": [{"id": "c2", "name": "write_file",
                             "arguments": json.dumps({"path": t2, "content": "2"})}]},
            {"chunks": [("content", "a 完成")]},
        ])
        s = self._start()
        s.send("写\r")
        self.wait(s, "1. 允许本次")
        s.send("y")
        self.wait(s, "已允许本次")
        self.wait(s, "y 完成")
        self.assertTrue(os.path.exists(self._abs(t1)))
        s.send("再写\r")
        self.wait(s, "1. 允许本次")
        s.send("a")
        self.wait(s, "本会话将自动允许 write_file")
        self.wait(s, "a 完成")
        self.assertTrue(os.path.exists(self._abs(t2)))
        s.send("/exit\r")
        self.wait(s, "bye")


if __name__ == "__main__":
    unittest.main()
