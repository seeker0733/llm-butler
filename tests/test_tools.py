"""工具实现与执行入口（run_tool_call）的单元测试。"""
import json
import os
import sys
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from helpers import MockServer, cleanup, config, fresh_env, set_base, tools


class ToolFuncTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()

    def tearDown(self):
        cleanup(self.dir)

    def _write(self, name, content, mode="w"):
        p = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, mode) as f:
            f.write(content)
        return p

    def test_as_int_bool(self):
        self.assertEqual(tools._as_int("5", 1, 1, 3), 3)
        self.assertEqual(tools._as_int("x", 7), 7)
        self.assertEqual(tools._as_int("bad", -5, 0), 0)
        self.assertEqual(tools._as_int(None, 2, 0), 2)
        self.assertTrue(tools._as_bool(True))
        self.assertTrue(tools._as_bool("YES"))
        self.assertFalse(tools._as_bool("0"))
        self.assertFalse(tools._as_bool(None))

    def test_read_file_lines(self):
        p = self._write("a.txt", "alpha\nbeta\ngamma\n")
        r = tools._tool_read_file(p, 2, 3)
        self.assertIn("第 2-3 行 / 共 3 行", r)
        self.assertIn("2: beta", r)
        self.assertIn("3: gamma", r)
        self.assertNotIn("1: alpha", r)
        # end < start 自动交换
        r = tools._tool_read_file(p, 3, 1)
        self.assertIn("1: alpha", r)
        self.assertIn("3: gamma", r)
        # 默认读全部
        self.assertIn("1: alpha", tools._tool_read_file(p))

    def test_read_file_errors(self):
        self.assertIn("不能为空", tools._tool_read_file(""))
        self.assertIn("不存在", tools._tool_read_file(os.path.join(self.dir, "nope")))
        self.assertIn("这是目录", tools._tool_read_file(self.dir))
        p = self._write("bin.dat", b"abc\x00def", "wb")
        self.assertIn("二进制文件", tools._tool_read_file(p))
        empty = self._write("empty.txt", "")
        self.assertIn("空文件", tools._tool_read_file(empty))

    def test_read_file_truncate(self):
        p = self._write("big.txt", "\n".join(f"line {i} " + "x" * 50 for i in range(100)))
        r = tools._tool_read_file(p, max_chars=500)
        self.assertIn("输出已截断到 500 字符", r)
        self.assertIn("start_line/end_line", r)

    def test_list_dir(self):
        self._write("b.txt", "b")
        self._write("a.txt", "a")
        self._write(".hidden", "h")
        os.makedirs(os.path.join(self.dir, "sub"))
        r = tools._tool_list_dir(self.dir)
        lines = r.splitlines()
        self.assertIn("3 项", lines[0])
        self.assertEqual(lines[1].split()[0], "sub/")
        self.assertTrue(lines[2].startswith("a.txt"))
        self.assertTrue(lines[3].startswith("b.txt"))
        self.assertNotIn(".hidden", r)
        r2 = tools._tool_list_dir(self.dir, show_hidden=True)
        self.assertIn(".hidden", r2)
        self.assertIn("目录不存在", tools._tool_list_dir(os.path.join(self.dir, "zz")))

    def test_search_text(self):
        self._write("code.py", "def Hello():\n    return 'world'\n")
        self._write("notes.md", "hello there\n")
        self._write("bin.dat", b"hello\x00", "wb")
        r = tools._tool_search_text("hello", self.dir)
        self.assertIn("匹配 2 条", r)
        self.assertIn("code.py:1:", r)
        self.assertIn("notes.md:1:", r)
        self.assertNotIn("bin.dat", r)
        # 区分大小写
        r = tools._tool_search_text("hello", self.dir, case_sensitive=True)
        self.assertIn("notes.md", r)
        self.assertNotIn("code.py", r)
        # 正则
        r = tools._tool_search_text(r"def\s+Hello", self.dir, regex=True)
        self.assertIn("code.py:1:", r)
        # 正则无效
        self.assertIn("正则表达式无效", tools._tool_search_text("(", self.dir, regex=True))
        self.assertIn("未找到匹配", tools._tool_search_text("zzz", self.dir))
        self.assertIn("不能为空", tools._tool_search_text("  ", self.dir))
        self.assertIn("路径不存在", tools._tool_search_text("x", os.path.join(self.dir, "no")))
        # 单文件
        r = tools._tool_search_text("world", os.path.join(self.dir, "code.py"))
        self.assertIn("code.py:2:", r)
        # max_results 截断
        self._write("many.txt", "\n".join("hit" for _ in range(10)))
        r = tools._tool_search_text("hit", self.dir, max_results=3)
        self.assertIn("匹配 3 条", r)

    def test_write_file(self):
        p = os.path.join(self.dir, "sub", "new.txt")
        r = tools._tool_write_file(p, "你好")
        self.assertIn("[已写入文件]", r)
        self.assertIn("6 字节", r)
        with open(p, encoding="utf-8") as f:
            self.assertEqual(f.read(), "你好")
        r = tools._tool_write_file(p, "over")
        self.assertIn("[已覆盖文件]", r)
        self.assertIn("不能为空", tools._tool_write_file("", "x"))
        self.assertIn("目标是目录", tools._tool_write_file(self.dir, "x"))

    def test_run_command(self):
        r = tools._tool_run_command("echo hi")
        self.assertIn("[退出码 0]", r)
        self.assertIn("hi", r)
        r = tools._tool_run_command("echo oops >&2; exit 3")
        self.assertIn("[退出码 3]", r)
        self.assertIn("[stderr]", r)
        self.assertIn("oops", r)
        r = tools._tool_run_command("true")
        self.assertIn("（无输出）", r)
        self.assertIn("不能为空", tools._tool_run_command("  "))
        t0 = time.time()
        r = tools._tool_run_command("sleep 5", timeout=1)
        self.assertIn("命令超时 1s", r)
        self.assertLess(time.time() - t0, 4)
        r = tools._tool_run_command("python3 -c \"print('x'*9000)\"")
        self.assertIn("输出已截断", r)


class FetchUrlTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()
        self.srv = MockServer()
        set_base(self.srv.base_url)

    def tearDown(self):
        set_base("http://127.0.0.1:9/v1")
        self.srv.close()
        cleanup(self.dir)

    def test_fetch_ok(self):
        r = tools._tool_fetch_url(self.srv.root_url + "/doc")
        self.assertIn("hello fetch", r)
        self.assertIn("[GET ", r)
        self.assertIn("text/html", r)

    def test_fetch_truncate(self):
        r = tools._tool_fetch_url(self.srv.root_url + "/doc", max_chars=500)
        self.assertNotIn("已截断", r)  # 内容不足 500 不截断

    def test_fetch_errors(self):
        self.assertIn("只支持 http/https", tools._tool_fetch_url("ftp://x"))
        self.assertIn("只支持 http/https", tools._tool_fetch_url(""))
        r = tools._tool_fetch_url(self.srv.root_url + "/missing")
        self.assertIn("请求失败", r)


class RunToolCallTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()

    def tearDown(self):
        cleanup(self.dir)

    def _run(self, tc):
        with redirect_stdout(StringIO()):
            return tools.run_tool_call(tc)

    def test_invalid_json(self):
        r = self._run({"name": "read_file", "arguments": "{bad"})
        self.assertIn("工具参数错误", r)
        r = self._run({"name": "read_file", "arguments": "[1,2]"})
        self.assertIn("参数必须是 JSON 对象", r)

    def test_unknown_tool(self):
        r = self._run({"name": "nope", "arguments": "{}"})
        self.assertIn("未知工具", r)
        self.assertIn("read_file", r)

    def test_missing_param(self):
        r = self._run({"name": "read_file", "arguments": "{}"})
        self.assertIn("工具参数错误", r)

    def test_read_file_no_confirm(self):
        p = os.path.join(self.dir, "x.txt")
        with open(p, "w") as f:
            f.write("one\ntwo\n")
        r = self._run({"name": "read_file", "arguments": '{"path": "%s"}' % p})
        self.assertIn("1: one", r)

    def test_non_tty_denies_write_and_command(self):
        p = os.path.join(self.dir, "w.txt")
        r = self._run({"name": "write_file", "arguments": '{"path": "%s", "content": "x"}' % p})
        self.assertIn("用户拒绝", r)
        self.assertFalse(os.path.exists(p))
        r = self._run({"name": "run_command", "arguments": '{"command": "echo hi"}'})
        self.assertIn("用户拒绝", r)

    def test_tool_allow_bypasses_confirm(self):
        config.state["tool_allow"].add("run_command")
        r = self._run({"name": "run_command", "arguments": '{"command": "echo allowed"}'})
        self.assertIn("allowed", r)

    def test_interrupt_sets_flag(self):
        def boom(**kw):
            raise KeyboardInterrupt
        with mock.patch.dict(tools.TOOLS, {"read_file": dict(tools.TOOLS["read_file"], run=boom)}):
            r = self._run({"name": "read_file", "arguments": '{"path": "x"}'})
        self.assertIn("中断", r)
        self.assertTrue(config.state.get("_tool_interrupted"))

    def test_unexpected_exception_caught(self):
        def boom(**kw):
            raise RuntimeError("kaboom")
        with mock.patch.dict(tools.TOOLS, {"read_file": dict(tools.TOOLS["read_file"], run=boom)}):
            r = self._run({"name": "read_file", "arguments": '{"path": "x"}'})
        self.assertIn("工具执行失败", r)
        self.assertIn("kaboom", r)

    def test_schemas(self):
        names = [s["function"]["name"] for s in tools.tool_schemas()]
        self.assertEqual(set(names), {"read_file", "read_document", "table", "list_dir", "search_text",
                                      "fetch_url", "ask_user", "write_file", "run_command"})
        self.assertEqual(len(tools.TOOLS), 9)
        for spec in tools.TOOLS.values():
            self.assertIn("description", spec["schema"]["function"])
            self.assertIn("parameters", spec["schema"]["function"])
        for name in ("write_file", "run_command"):
            props = tools.TOOLS[name]["schema"]["function"]["parameters"]["properties"]
            self.assertIn("purpose", props)
            self.assertIn("目的", props["purpose"]["description"])
        ask = tools.TOOLS["ask_user"]
        self.assertFalse(ask["confirm"])
        props = ask["schema"]["function"]["parameters"]["properties"]
        self.assertIn("question", props)
        self.assertIn("options", props)
        self.assertEqual(ask["schema"]["function"]["parameters"]["required"], ["question", "options"])

    def test_install_command_detection(self):
        yes = [
            "pip install openpyxl",
            "pip3 install python-pptx",
            "/Users/seeker/miniforge3/bin/python3 -m pip install openpyxl",
            "python3.13 -m pip install pymupdf",
            "~/miniforge3/bin/pip install pdfplumber",
            "sudo pip install pypdf",
            "brew install poppler",
            "brew install --cask libreoffice",
            "npm install -g foo",
            "conda install -y openpyxl",
            "uv pip install python-pptx",
            "ls && pip install openpyxl",
        ]
        no = [
            "ls -la",
            "echo pip install openpyxl",
            "cat requirements.txt",
            "python3 -m pip list",
            "pip show openpyxl",
            "brew list",
            "rm -rf build",
        ]
        for c in yes:
            self.assertTrue(tools._is_install_command(c), c)
        for c in no:
            self.assertFalse(tools._is_install_command(c), c)

    def test_command_preview_warns_install(self):
        title, content = tools._command_preview({"command": "pip install openpyxl", "timeout": 60})
        self.assertEqual(title, "执行命令")
        self.assertEqual(content[0], ("meta", "目的：（未说明）"))
        self.assertIn(("cmd", "pip install openpyxl"), content)
        warns = [t for k, t in content if k == "warn"]
        self.assertEqual(len(warns), 1)
        self.assertIn("疑似安装软件包", warns[0])
        text = "\n".join(tools._box_lines(title, content))
        self.assertIn("疑似安装软件包", text)
        _, content2 = tools._command_preview({"command": "ls -la"})
        self.assertNotIn("warn", [k for k, _ in content2])
        self.assertNotIn("疑似安装软件包", "\n".join(tools._box_lines("执行命令", content2)))

    def test_command_preview_purpose(self):
        _, content = tools._command_preview({"command": "ls -la",
                                             "purpose": "查看当前目录有哪些文件"})
        self.assertEqual(content[0], ("meta", "目的：查看当前目录有哪些文件"))
        text = "\n".join(tools._box_lines("执行命令", content))
        self.assertIn("目的：查看当前目录有哪些文件", text)
        # 多行/超长 purpose 压成单行并截断
        _, content2 = tools._command_preview({"command": "ls", "purpose": "第一行\n第二行"})
        self.assertEqual(content2[0], ("meta", "目的：第一行 第二行"))
        _, content3 = tools._command_preview({"command": "ls", "purpose": "长" * 300})
        self.assertTrue(content3[0][1].endswith("…"))
        self.assertLessEqual(len(content3[0][1]), 170)

    def test_long_command_warning(self):
        self.assertEqual(tools._is_long_command("ls -la"), (False, 0))
        long_plain = "echo " + "x" * 250
        self.assertEqual(tools._is_long_command(long_plain), (True, 0))
        multi = "echo a; echo b; echo c"
        self.assertEqual(tools._is_long_command(multi), (True, 2))
        self.assertEqual(tools._is_long_command("echo a && echo b || echo c"), (True, 2))
        self.assertEqual(tools._is_long_command("echo a; echo b"), (False, 1))
        _, content = tools._command_preview({"command": long_plain})
        warns = [t for k, t in content if k == "warn"]
        self.assertEqual(len(warns), 1)
        self.assertIn("命令较长", warns[0])
        self.assertNotIn("子命令", warns[0])
        _, content = tools._command_preview({"command": multi})
        warns = [t for k, t in content if k == "warn"]
        self.assertIn("3 个子命令", warns[0])
        self.assertIn("建议拆成小步", warns[0])
        # 短命令不加长命令警告
        _, content = tools._command_preview({"command": "ls -la"})
        self.assertEqual([k for k, _ in content if k == "warn"], [])

    def test_long_output_hint(self):
        r = tools._tool_run_command("python3 -c \"print('x' * 2500)\"")
        self.assertIn("输出较长，请先提炼要点", r)
        r2 = tools._tool_run_command("python3 -c \"print('x' * 9000)\"")
        self.assertIn("输出已截断", r2)
        self.assertIn("输出较长，请先提炼要点", r2)
        r3 = tools._tool_run_command("echo hi")
        self.assertNotIn("输出较长", r3)

    def test_reject_message_guides_alternative(self):
        config.state["tool_allow"] = set()
        with mock.patch.object(tools, "_confirm_tool", return_value=("no", "太长了看不懂")):
            with redirect_stdout(StringIO()):
                r = self._run({"name": "run_command", "arguments": '{"command": "echo hi"}'})
        self.assertIn("用户拒绝", r)
        self.assertIn("不要立即换一条命令重试同一目的", r)
        self.assertIn("解释原因", r)
        self.assertIn("用户说明：太长了看不懂", r)

    def test_ask_user_non_tty_and_validation(self):
        with redirect_stdout(StringIO()):
            r = tools._tool_ask_user("选哪个？", ["甲", "乙"])
        self.assertIn("非交互环境", r)
        self.assertIn("最保守方案", r)
        self.assertIn("不能为空", tools._tool_ask_user("", ["a", "b"]))
        self.assertIn("字符串数组", tools._tool_ask_user("q", "a,b"))
        self.assertIn("至少需要 2 个", tools._tool_ask_user("q", ["a"]))
        self.assertIn("至少需要 2 个", tools._tool_ask_user("q", ["a", " "]))
        self.assertIn("最多 4 个", tools._tool_ask_user("q", ["a", "b", "c", "d", "e"]))
        # 非 TTY 环境下走 run_tool_call 也不报错
        with redirect_stdout(StringIO()):
            r = self._run({"name": "ask_user",
                           "arguments": json.dumps({"question": "选哪个？", "options": ["甲", "乙"]})})
        self.assertIn("非交互环境", r)

    def test_purpose_in_write_preview(self):
        title, content = tools._write_preview({
            "path": os.path.join(self.dir, "p.txt"), "content": "hi",
            "purpose": "新建说明文件"})
        self.assertEqual(title, "写入文件")
        self.assertEqual(content[0], ("meta", "目的：新建说明文件"))
        _, content2 = tools._write_preview({"path": os.path.join(self.dir, "q.txt"), "content": "hi"})
        self.assertEqual(content2[0], ("meta", "目的：（未说明）"))


if __name__ == "__main__":
    unittest.main()
