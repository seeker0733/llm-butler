"""斜杠命令、CLI 解析与压缩/撤销/重试的测试。"""
import os
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from helpers import MockServer, cleanup, config, fresh_env, set_base, store
from qwen4chat import app, commands


class CmdTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()
        self.st = config.state

    def tearDown(self):
        cleanup(self.dir)

    def _run(self, line):
        out = StringIO()
        with redirect_stdout(out):
            rv = commands.handle_command(line)
        return rv, out.getvalue()

    def test_exit(self):
        self.assertEqual(self._run("/exit")[0], "exit")
        self.assertEqual(self._run("/quit")[0], "exit")

    def test_unknown(self):
        rv, out = self._run("/zzz")
        self.assertEqual(rv, "handled")
        self.assertIn("未知命令：/zzz", out)

    def test_help(self):
        _, out = self._run("/help")
        for kw in ("多行输入", "kitty", "Shift+Enter", "/compact", "/tools", "QWEN4_URL"):
            self.assertIn(kw, out)

    def test_think_toggle(self):
        self.assertTrue(self.st["thinking"])
        _, out = self._run("/think")
        self.assertFalse(self.st["thinking"])
        self.assertIn("思考 关", out)
        self._run("/think")
        self.assertTrue(self.st["thinking"])

    def test_system(self):
        _, out = self._run("/system")
        self.assertIn("(空)", out)
        self._run("/system 你是助手")
        self.assertEqual(self.st["system"], "你是助手")
        _, out = self._run("/system")
        self.assertIn("你是助手", out)
        self._run("/system clear")
        self.assertEqual(self.st["system"], "")

    def test_preset(self):
        _, out = self._run("/preset")
        self.assertIn("code", out)
        _, out = self._run("/preset nope")
        self.assertIn("预设：", out)
        self._run("/preset code")
        self.assertEqual(self.st["system"], config.PRESETS["code"])

    def test_model(self):
        _, out = self._run("/model")
        self.assertIn("test-model", out)
        self._run("/model foo")
        self.assertEqual(self.st["model"], "foo")
        self.st["model"] = "test-model"

    def test_tools(self):
        _, out = self._run("/tools")
        self.assertIn("write_file", out)
        self.assertIn("需确认", out)
        self.assertIn("免确认", out)
        self._run("/tools off")
        self.assertFalse(self.st["tools"])
        self._run("/tools on")
        self.assertTrue(self.st["tools"])
        _, out = self._run("/tools bogus")
        self.assertIn("用法", out)

    def test_new(self):
        self.st["history"] = [{"role": "user", "content": "x"}]
        self.st["summary"] = "s"
        self._run("/new 会话A")
        self.assertEqual(self.st["history"], [])
        self.assertEqual(self.st["summary"], "")
        self.assertEqual(self.st["session"], "会话A")

    def test_save_load_list(self):
        self.st["history"] = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
        _, out = self._run("/save demo")
        self.assertIn("已保存", out)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "demo.json")))
        self._run("/new")
        self._run("/load demo")
        self.assertEqual(len(self.st["history"]), 2)
        _, out = self._run("/list")
        self.assertIn("demo", out)
        _, out = self._run("/load")
        self.assertIn("demo", out)

    def test_export(self):
        self.st["history"] = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
        out_path = os.path.join(self.dir, "e.md")
        with redirect_stdout(StringIO()):
            commands.handle_command("/export " + out_path)
        self.assertTrue(os.path.exists(out_path))

    def test_undo(self):
        self.st["history"] = [
            {"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"}, {"role": "assistant", "content": "a2"},
        ]
        _, out = self._run("/undo")
        self.assertIn("已撤销 2 条消息，剩余 2 条", out)
        self.assertEqual(len(self.st["history"]), 2)
        self._run("/undo")
        self._run("/undo")
        _, out = self._run("/undo")
        self.assertIn("没有可撤销", out)

    def test_ctx(self):
        self.st["history"] = [{"role": "user", "content": "hello"}]
        _, out = self._run("/ctx")
        self.assertIn("上下文：", out)
        self.assertIn("消息数：1", out)
        self.assertIn("工具：开", out)

    def test_file_usage(self):
        _, out = self._run("/file")
        self.assertIn("用法", out)

    def test_file_sends_content(self):
        p = os.path.join(self.dir, "f.txt")
        with open(p, "w") as f:
            f.write("file body")
        srv = MockServer([{"chunks": [("content", "收到")]}])
        set_base(srv.base_url)
        try:
            with redirect_stdout(StringIO()):
                commands.handle_command(f"/file {p} 看看这个")
            self.assertIn("file body", srv.last_user())
            self.assertIn("看看这个", srv.last_user())
        finally:
            set_base("http://127.0.0.1:9/v1")
            srv.close()

    def test_paste(self):
        self.st["history"] = []
        sent = []
        with mock.patch.object(commands, "send", side_effect=lambda t: sent.append(t)), \
                mock.patch("builtins.input", side_effect=["line1", "line2", ".end"]):
            with redirect_stdout(StringIO()):
                commands.handle_command("/paste")
        self.assertEqual(sent, ["line1\nline2"])


class CompactRetryTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()
        self.st = config.state

    def tearDown(self):
        cleanup(self.dir)

    def test_compact_too_short(self):
        self.st["history"] = [{"role": "user", "content": "only"}]
        out = StringIO()
        with redirect_stdout(out):
            commands.compact()
        self.assertIn("历史太短", out.getvalue())

    def test_compact_ok(self):
        self.st["history"] = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
        srv = MockServer([{"chunks": [("content", "摘要一\n摘要二")]}])
        set_base(srv.base_url)
        try:
            out = StringIO()
            with redirect_stdout(out):
                commands.compact()
            self.assertEqual(self.st["summary"], "摘要一\n摘要二")
            self.assertEqual(self.st["history"], [])
            self.assertIn("已压缩为摘要", out.getvalue())
            # 发给摘要模型的提示包含原始对话
            self.assertIn("用户: q", srv.requests[0]["messages"][0]["content"])
            self.assertIn("助手: a", srv.requests[0]["messages"][0]["content"])
        finally:
            set_base("http://127.0.0.1:9/v1")
            srv.close()

    def test_compact_error_keeps_history(self):
        self.st["history"] = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
        srv = MockServer([{"error": {"code": 500, "message": "Compute error."}}])
        set_base(srv.base_url)
        try:
            out = StringIO()
            with redirect_stdout(out):
                commands.compact()
            self.assertIn("压缩失败", out.getvalue())
            self.assertEqual(len(self.st["history"]), 2)
            self.assertEqual(self.st["summary"], "")
        finally:
            set_base("http://127.0.0.1:9/v1")
            srv.close()

    def test_retry_nothing(self):
        out = StringIO()
        with redirect_stdout(out):
            commands.do_retry()
        self.assertIn("没有可重试", out.getvalue())

    def test_retry_pending_content(self):
        self.st["retry_content"] = "重发我"
        sent = []
        with mock.patch.object(commands, "_dispatch", side_effect=lambda c: sent.append(c)):
            with redirect_stdout(StringIO()):
                commands.do_retry()
        self.assertEqual(sent, ["重发我"])
        self.assertIsNone(self.st.get("retry_content"))

    def test_retry_last_user(self):
        self.st["history"] = [{"role": "user", "content": "last q"}]
        sent = []
        with mock.patch.object(commands, "_dispatch", side_effect=lambda c: sent.append(c)):
            with redirect_stdout(StringIO()):
                commands.do_retry()
        self.assertEqual(sent, ["last q"])
        self.assertEqual(self.st["history"], [])

    def test_retry_after_failed_answer(self):
        self.st["history"] = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
        sent = []
        with mock.patch.object(commands, "_dispatch", side_effect=lambda c: sent.append(c)):
            with redirect_stdout(StringIO()):
                commands.do_retry()
        self.assertEqual(sent, ["q"])
        self.assertEqual(self.st["history"], [])


class CliTest(unittest.TestCase):
    def test_parse_cli_defaults(self):
        o = app.parse_cli([])
        self.assertEqual(o, {"load": None, "thinking": True, "tools": True, "preset": None,
                             "system": None, "model": None, "bind": None, "endpoint": None})

    def test_parse_cli_bind_and_endpoint(self):
        o = app.parse_cli(["--bind", "llmbutler://connect?host=10.0.0.1&port=8090&token=abc",
                           "--endpoint", "local"])
        self.assertEqual(o["bind"], "llmbutler://connect?host=10.0.0.1&port=8090&token=abc")
        self.assertEqual(o["endpoint"], "local")

    def test_parse_cli_all(self):
        o = app.parse_cli(["--load", "s", "--no-think", "--no-tools", "--preset", "code",
                           "--system", "hi", "--model", "m"])
        self.assertEqual(o["load"], "s")
        self.assertFalse(o["thinking"])
        self.assertFalse(o["tools"])
        self.assertEqual(o["preset"], "code")
        self.assertEqual(o["system"], "hi")
        self.assertEqual(o["model"], "m")

    def test_parse_cli_unknown_exits_2(self):
        with redirect_stdout(StringIO()), self.assertRaises(SystemExit) as cm:
            app.parse_cli(["--bogus"])
        self.assertEqual(cm.exception.code, 2)

    def test_parse_cli_help_exits_0(self):
        out = StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            app.parse_cli(["--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("多行输入", out.getvalue())


if __name__ == "__main__":
    unittest.main()
