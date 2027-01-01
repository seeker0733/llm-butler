"""流式请求、错误处理、工具循环与 /retry 相关测试（基于 mock llama-server）。"""
import json
import os
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from helpers import MockServer, cleanup, config, fresh_env, set_base
from qwen4chat import app, client, store, tools

UNREACHABLE = "http://127.0.0.1:9/v1"


class ChatBase(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()
        self.st = config.state

    def tearDown(self):
        set_base(UNREACHABLE)
        cleanup(self.dir)

    def _start(self, script):
        srv = MockServer(script)
        set_base(srv.base_url)
        self.addCleanup(srv.close)
        return srv

    def _stream(self, srv_script=None, thinking=True, **kw):
        srv = self._start(srv_script or [])
        out = StringIO()
        with redirect_stdout(out):
            c, r, info = client.stream([{"role": "user", "content": "hi"}], thinking, **kw)
        return srv, c, r, info, out.getvalue()

    def _dispatch(self, content):
        out = StringIO()
        with redirect_stdout(out):
            app._dispatch(content)
        return out.getvalue()


class StreamTest(ChatBase):
    def test_basic_content(self):
        srv, c, r, info, out = self._stream([{"chunks": [("content", "你好"), ("content", "世界")]}])
        self.assertEqual(c, "你好世界")
        self.assertEqual(r, "")
        self.assertIsNone(info["error"])
        self.assertFalse(info["aborted"])
        self.assertEqual(info["gen_n"], 2)
        self.assertEqual(info["prompt_n"], 10)
        self.assertAlmostEqual(info["decode_tps"], 40.0)
        self.assertIn("你好世界", out)
        body = srv.requests[0]
        self.assertTrue(body["stream"])
        self.assertNotIn("tools", body)
        self.assertNotIn("chat_template_kwargs", body)

    def test_thinking_flag_and_tools(self):
        srv, c, r, info, out = self._stream([{"chunks": [("content", "ok")]}], thinking=False, tools=True)
        body = srv.requests[0]
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(len(body["tools"]), 9)

    def test_reasoning_separated_from_content(self):
        srv, c, r, info, out = self._stream([{"chunks": [("reasoning", "先想"), ("reasoning", "一下"),
                                                           ("content", "答案")]}])
        self.assertEqual(r, "先想一下")
        self.assertEqual(c, "答案")
        self.assertIn("先想一下\n答案", out)

    def test_quiet_suppresses_output(self):
        srv, c, r, info, out = self._stream([{"chunks": [("content", "隐藏")]}], quiet=True)
        self.assertEqual(c, "隐藏")
        self.assertEqual(out, "")

    def test_error_payload_compute(self):
        srv, c, r, info, out = self._stream([{"error": {"code": 500, "message": "Compute error."}}])
        self.assertIn("服务端错误：Compute error.", info["error"])
        self.assertIn("重启服务", info["error"])
        self.assertEqual(c, "")

    def test_error_payload_context(self):
        srv, c, r, info, out = self._stream([{"error": {
            "code": 400, "message": "the request exceeds the available context size"}}])
        self.assertIn("上下文超限", info["error"])

    def test_http_error(self):
        srv, c, r, info, out = self._stream([{"http_error": (503, '{"error": {"message": "Loading model"}}')}])
        self.assertEqual(info["error"], "HTTP 503 Loading model")

    def test_http_error_plain_body(self):
        srv, c, r, info, out = self._stream([{"http_error": (500, "plain failure")}])
        self.assertIn("HTTP 500", info["error"])
        self.assertIn("plain failure", info["error"])

    def test_connection_error(self):
        set_base(UNREACHABLE)
        out = StringIO()
        with redirect_stdout(out):
            c, r, info = client.stream([{"role": "user", "content": "hi"}], True)
        self.assertIn("无法连接服务", info["error"])
        self.assertIn("qwen4-start.sh", info["error"])
        self.assertEqual(c, "")

    def test_tool_calls_assembled(self):
        srv, c, r, info, out = self._stream([{"tool_calls": [
            {"id": "call_a", "name": "read_file", "arguments": '{"path": "x.py"}'},
            {"id": "call_b", "name": "list_dir", "arguments": '{"path": "."}'},
        ]}])
        tcs = info["tool_calls"]
        self.assertEqual(len(tcs), 2)
        self.assertEqual(tcs[0]["id"], "call_a")
        self.assertEqual(tcs[0]["name"], "read_file")
        self.assertEqual(json.loads(tcs[0]["arguments"]), {"path": "x.py"})
        self.assertEqual(tcs[1]["name"], "list_dir")
        self.assertEqual(json.loads(tcs[1]["arguments"]), {"path": "."})

    def test_tool_call_without_id_gets_generated(self):
        srv = self._start([])
        # 手工构造没有 id 的 tool_calls 流
        srv.script = [{"tool_calls": [{"id": "", "name": "list_dir", "arguments": "{}"}]}]
        # MockServer 对空 id 会写入 ""，而 stream 对空 id 补默认值
        out = StringIO()
        with redirect_stdout(out):
            c, r, info = client.stream([{"role": "user", "content": "hi"}], True)
        self.assertTrue(info["tool_calls"][0]["id"].startswith("call_"))


class DispatchTest(ChatBase):
    def test_send_appends_history_and_saves(self):
        srv = self._start([{"chunks": [("content", "回答")]}])
        out = self._dispatch("问题")
        self.assertEqual(len(self.st["history"]), 2)
        self.assertEqual(self.st["history"][0], {"role": "user", "content": "问题"})
        self.assertEqual(self.st["history"][1]["content"], "回答")
        self.assertIsNone(self.st.get("retry_content"))
        self.assertTrue(os.path.exists(os.path.join(self.dir, "last.json")))
        self.assertIn("回答", out)
        # 第二轮请求应带上历史
        srv.script = [{"chunks": [("content", "第二轮")]}]
        self._dispatch("再问")
        msgs = srv.requests[1]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["system", "user", "assistant", "user"])
        self.assertIn("read_document", msgs[0]["content"])
        self.assertEqual(msgs[3]["content"], "再问")

    def test_send_blank_noop(self):
        srv = self._start([])
        app.send("   ")
        app.send("")
        self.assertEqual(srv.requests, [])

    def test_error_rolls_back_and_sets_retry(self):
        srv = self._start([{"error": {"code": 500, "message": "Compute error."}}])
        out = self._dispatch("会失败")
        self.assertEqual(self.st["history"], [])
        self.assertEqual(self.st["retry_content"], "会失败")
        self.assertIn("请求失败", out)
        self.assertIn("/retry", out)
        # /retry 重发成功
        srv.script = [{"chunks": [("content", "这次成功")]}]
        out = StringIO()
        with redirect_stdout(out):
            from qwen4chat import commands
            commands.do_retry()
        self.assertEqual(self.st["history"][0]["content"], "会失败")
        self.assertEqual(self.st["history"][1]["content"], "这次成功")
        self.assertIsNone(self.st.get("retry_content"))

    def test_aborted_with_content_marks_interrupted(self):
        fake = ("半截回答", "", {"aborted": True, "total_s": 0.1, "gen_n": 1, "error": None,
                                "tool_calls": [], "finish_reason": None})
        with mock.patch.object(app, "stream", return_value=fake):
            self._dispatch("问")
        self.assertEqual(self.st["history"][1]["content"], "半截回答\n…[回复被中断]")
        self.assertIsNone(self.st.get("retry_content"))

    def test_aborted_without_content_rolls_back(self):
        fake = ("", "", {"aborted": True, "total_s": 0.1, "gen_n": 0, "error": None,
                         "tool_calls": [], "finish_reason": None})
        with mock.patch.object(app, "stream", return_value=fake):
            out = self._dispatch("问")
        self.assertEqual(self.st["history"], [])
        self.assertEqual(self.st["retry_content"], "问")
        self.assertIn("已中断", out)

    def test_aborted_tool_calls_dropped(self):
        fake = ("", "", {"aborted": True, "total_s": 0.1, "gen_n": 0, "error": None,
                         "finish_reason": None,
                         "tool_calls": [{"id": "c1", "name": "run_command", "arguments": '{"command":"rm -rf /"}'}]})
        with mock.patch.object(app, "stream", return_value=fake):
            out = self._dispatch("问")
        self.assertEqual(self.st["history"], [])
        self.assertEqual(self.st["retry_content"], "问")

    def test_tool_loop(self):
        target = os.path.join(self.dir, "hello.txt")
        with open(target, "w") as f:
            f.write("line-one\nline-two\n")
        srv = self._start([
            {"tool_calls": [{"id": "call_1", "name": "read_file",
                             "arguments": json.dumps({"path": target})}]},
            {"chunks": [("content", "读到了 line-one")]},
        ])
        out = self._dispatch("读文件")
        self.assertEqual(len(srv.requests), 2)
        self.assertIn("tools", srv.requests[0])
        msgs = srv.requests[1]["messages"]
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles, ["system", "user", "assistant", "tool"])
        self.assertEqual(msgs[2]["tool_calls"][0]["function"]["name"], "read_file")
        self.assertEqual(msgs[3]["tool_call_id"], "call_1")
        self.assertEqual(msgs[3]["name"], "read_file")
        self.assertIn("line-one", msgs[3]["content"])
        self.assertEqual(self.st["history"][-1]["content"], "读到了 line-one")
        self.assertEqual(self.st["history"][-1]["role"], "assistant")
        self.assertIn("读到了 line-one", out)

    def test_tool_write_denied_in_non_tty(self):
        target = os.path.join(self.dir, "denied.txt")
        srv = self._start([
            {"tool_calls": [{"id": "call_w", "name": "write_file",
                             "arguments": json.dumps({"path": target, "content": "x"})}]},
            {"chunks": [("content", "好吧")]},
        ])
        out = self._dispatch("写文件")
        self.assertFalse(os.path.exists(target))
        tool_msg = [m for m in self.st["history"] if m["role"] == "tool"][0]
        self.assertIn("用户拒绝", tool_msg["content"])
        self.assertEqual(self.st["history"][-1]["content"], "好吧")

    def test_tool_loop_capped(self):
        srv = self._start([{"tool_calls": [{"id": "c", "name": "list_dir", "arguments": '{"path": "."}'}]}])
        out = self._dispatch("一直调工具")
        self.assertEqual(len(srv.requests), tools.MAX_TOOL_ROUNDS + 1)
        self.assertNotIn("tools", srv.requests[-1])
        self.assertEqual(self.st["history"][-1]["role"], "assistant")
        self.assertIn("已达上限", self.st["history"][-1]["content"])

    def test_tools_disabled(self):
        srv = self._start([{"tool_calls": [{"id": "c", "name": "list_dir", "arguments": '{"path": "."}'}]}])
        self.st["tools"] = False
        out = self._dispatch("关工具")
        self.assertEqual(len(srv.requests), 1)
        self.assertNotIn("tools", srv.requests[0])
        self.assertIn("已达上限", self.st["history"][-1]["content"])

    def test_tools_off_but_content_returned(self):
        srv = self._start([{"chunks": [("content", "直接回答")],
                            "tool_calls": [{"id": "c", "name": "list_dir", "arguments": "{}"}]}])
        self.st["tools"] = False
        self._dispatch("关工具")
        self.assertEqual(self.st["history"][-1]["content"], "直接回答")

    def test_tool_interrupted_stops_remaining(self):
        srv = self._start([
            {"tool_calls": [{"id": "c1", "name": "list_dir", "arguments": '{"path": "."}'},
                            {"id": "c2", "name": "list_dir", "arguments": '{"path": "."}'}]},
        ])
        real_run = tools.run_tool_call

        def fake_run(tc):
            if tc["id"] == "c1":
                self.st["_tool_interrupted"] = True
                return "[用户中断了该工具的执行]"
            return real_run(tc)

        with mock.patch.object(app, "run_tool_call", side_effect=fake_run):
            out = self._dispatch("中断工具")
        tool_msgs = [m for m in self.st["history"] if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 2)
        self.assertIn("前一个工具被用户中断", tool_msgs[1]["content"])
        self.assertEqual(self.st["history"][-1]["content"], "…[回复被中断]")
        self.assertIsNone(self.st.get("retry_content"))

    def test_send_with_files(self):
        p = os.path.join(self.dir, "doc.txt")
        with open(p, "w") as f:
            f.write("文件内容ABC\n")
        srv = self._start([{"chunks": [("content", "看到了")]}])
        with redirect_stdout(StringIO()):
            app.send("总结一下", files=[p])
        u = srv.last_user()
        self.assertIn("文件内容ABC", u)
        self.assertIn("总结一下", u)
        self.assertIn("[文件: " + p + "]", u)

    def test_send_with_files_default_question(self):
        p = os.path.join(self.dir, "doc.txt")
        with open(p, "w") as f:
            f.write("body")
        srv = self._start([{"chunks": [("content", "ok")]}])
        with redirect_stdout(StringIO()):
            app.send("", files=[p])
        self.assertIn("请阅读以上文件", srv.last_user())

    def test_context_warning_near_limit(self):
        srv = self._start([{"chunks": [("content", "ok")]}])
        self.st["n_ctx"] = 100
        self.st["history"] = [{"role": "user", "content": "x" * 400}]
        out = self._dispatch("再来")
        self.assertIn("接近上限", out)


class HelperTest(ChatBase):
    def test_est_tokens(self):
        self.assertEqual(client.est_tokens("abcd"), 1)
        self.assertEqual(client.est_tokens("中文"), 2)
        self.assertEqual(client.est_tokens("a中"), 1)
        parts = [{"type": "text", "text": "abcd"},
                 {"type": "image_url", "image_url": {"url": "data:image/png;base64,xx"}}]
        self.assertEqual(client.est_tokens(parts), 1 + client.IMAGE_TOKEN_EST)
        self.assertEqual(client.est_tokens(None), 0)

    def test_content_text_and_images(self):
        parts = [{"type": "text", "text": "看图"},
                 {"type": "image_url", "image_url": {"url": "data:..."}},
                 {"type": "image", "image": {}}]
        self.assertEqual(client.content_text(parts), "看图\n[图片]\n[图片]")
        self.assertEqual(client.content_images(parts), 2)
        self.assertEqual(client.content_text("abc"), "abc")
        self.assertEqual(client.content_images("abc"), 0)

    def test_history_tokens(self):
        self.st["system"] = "abcd"
        self.st["summary"] = "中"
        self.st["history"] = [{"role": "user", "content": "abcd"},
                              {"role": "assistant", "content": "", "tool_calls": [
                                  {"id": "1", "type": "function",
                                   "function": {"name": "list_dir", "arguments": "{}"}}]}]
        t = client.history_tokens()
        # 内置文档规则 + 1(system)+1(summary)+8 + (1+4) + (0+4 + 2+0+8)；est_tokens("{}") 取整为 0
        self.assertEqual(t, client.est_tokens(config.BASE_SYSTEM) + 1 + 1 + 8 + 5 + 14)

    def test_build_messages(self):
        self.st["system"] = "S"
        self.st["summary"] = "SUM"
        self.st["history"] = [{"role": "user", "content": "q"}]
        msgs = client.build_messages()
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn(config.BASE_SYSTEM, msgs[0]["content"])
        self.assertIn("S", msgs[0]["content"])
        self.assertIn(config.SUMMARY_PREFIX + "SUM", msgs[0]["content"])
        self.assertEqual(msgs[1]["content"], "q")
        # 关闭工具后不再附带内置文档规则
        self.st["tools"] = False
        msgs = client.build_messages()
        self.assertNotIn(config.BASE_SYSTEM, msgs[0]["content"])
        self.assertIn("S", msgs[0]["content"])
        self.st["system"] = ""
        self.st["summary"] = ""
        self.assertEqual(client.build_messages()[0]["role"], "user")
        # 系统提示为空但工具开启时仍有内置规则
        self.st["tools"] = True
        msgs = client.build_messages()
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("read_document", msgs[0]["content"])

    def test_truncate_to_tokens(self):
        cut, tr = client._truncate_to_tokens("abcdefgh", 1)
        self.assertTrue(tr)
        self.assertEqual(cut, "abcd")
        cut, tr = client._truncate_to_tokens("abc", 10)
        self.assertFalse(tr)
        self.assertEqual(cut, "abc")

    def test_read_file_block(self):
        self.assertIn("文件不存在", client.read_file_block(os.path.join(self.dir, "none")))
        p = os.path.join(self.dir, "t.txt")
        with open(p, "w") as f:
            f.write("hello\n" + "x" * 3000)
        r = client.read_file_block(p)
        self.assertIn("[文件: " + p + "]", r)
        self.assertIn("hello", r)
        r = client.read_file_block(p, token_budget=200)
        self.assertIn("已截断", r)
        b = os.path.join(self.dir, "b.bin")
        with open(b, "wb") as f:
            f.write(b"x\x00y")
        self.assertIn("跳过二进制文件", client.read_file_block(b))

    def test_print_stats(self):
        out = StringIO()
        with redirect_stdout(out):
            client.print_stats({"prompt_n": 1000, "prompt_ms": 2000, "prefill_tps": 500.0,
                                "gen_n": 100, "decode_ms": 4000, "decode_tps": 25.0,
                                "total_s": 6.0, "aborted": True})
        s = out.getvalue()
        self.assertIn("prefill 1,000 tok / 2.0s", s)
        self.assertIn("decode 100 tok / 4.0s", s)
        self.assertIn("已中断", s)
        out = StringIO()
        with redirect_stdout(out):
            client.print_stats({"prompt_tokens": 50, "gen_n": 2, "total_s": 1.0})
        self.assertIn("输入 50 tok", out.getvalue())
        self.assertIn("输出 2 tok", out.getvalue())

    def test_decorate_error(self):
        self.assertIn("重启服务", client._decorate_error("out of memory"))
        self.assertIn("上下文超限", client._decorate_error("context too long"))
        self.assertEqual(client._decorate_error("other"), "other")
        self.assertEqual(client._decorate_error(None), None)

    def test_content_blank(self):
        self.assertTrue(client._content_blank("   "))
        self.assertFalse(client._content_blank("x"))
        self.assertFalse(client._content_blank([{"type": "image_url", "image_url": {}}]))
        self.assertTrue(client._content_blank([{"type": "text", "text": " "}]))


class SendImagesTest(ChatBase):
    def test_text_tier_rejects(self):
        srv = self._start([])
        out = StringIO()
        with redirect_stdout(out):
            app.send_images([], "q", clipboard=True)
        self.assertIn("文本档", out.getvalue())
        self.assertEqual(self.st["history"], [])

    def test_clipboard_image_sent(self):
        srv = self._start([{"chunks": [("content", "看到了图")]}])
        with mock.patch.object(app, "vision_enabled", return_value=True), \
                mock.patch.object(app, "read_clipboard_image", return_value=(b"\x89PNGdata", "png")):
            with redirect_stdout(StringIO()):
                app.send_images([], "这是什么", clipboard=True)
        content = self.st["history"][0]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(content[0]["type"], "image_url")
        self.assertTrue(content[0]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(content[1], {"type": "text", "text": "这是什么"})
        sent = srv.requests[0]["messages"][-1]["content"]
        self.assertIsInstance(sent, list)

    def test_file_image_default_question(self):
        img = os.path.join(self.dir, "a.png")
        with open(img, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nfake")
        srv = self._start([{"chunks": [("content", "ok")]}])
        with mock.patch.object(app, "vision_enabled", return_value=True):
            with redirect_stdout(StringIO()):
                app.send_images([img], "", clipboard=False)
        content = self.st["history"][0]["content"]
        self.assertEqual(content[-1]["text"], "请描述这张图片。")
        self.assertTrue(content[0]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_missing_image_aborts(self):
        srv = self._start([])
        with mock.patch.object(app, "vision_enabled", return_value=True):
            out = StringIO()
            with redirect_stdout(out):
                app.send_images([os.path.join(self.dir, "none.png")], "q")
        self.assertIn("图片不可用", out.getvalue())
        self.assertEqual(self.st["history"], [])


if __name__ == "__main__":
    unittest.main()
