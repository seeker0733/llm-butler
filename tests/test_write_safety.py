"""write_file 写入安全测试：diff 预览、备份与保留份数、原子写、语法检查与自动回滚、自改检测。"""
import json
import os
import stat
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from helpers import cleanup, config, fresh_env, tools
from qwen4chat import app


class WriteSafetyTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()
        self.st = config.state

    def tearDown(self):
        cleanup(self.dir)

    def _p(self, name):
        return os.path.join(self.dir, name)

    def _backups(self):
        d = os.path.join(self.dir, "backups")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def _read(self, p):
        with open(p, "rb") as f:
            return f.read()

    def test_backup_and_overwrite(self):
        p = self._p("a.txt")
        with open(p, "w") as f:
            f.write("old\n")
        os.chmod(p, 0o755)
        r = tools._tool_write_file(p, "new\n")
        self.assertIn("[已覆盖文件]", r)
        self.assertIn("原文件已备份", r)
        self.assertEqual(self._read(p), b"new\n")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o755)
        bs = self._backups()
        self.assertEqual(len(bs), 1)
        self.assertTrue(bs[0].startswith("a.txt."))
        self.assertTrue(bs[0].endswith(".bak"))
        self.assertEqual(self._read(os.path.join(self.dir, "backups", bs[0])), b"old\n")

    def test_new_file_no_backup_and_mode(self):
        p = self._p("sub/new.txt")
        r = tools._tool_write_file(p, "hello")
        self.assertIn("[已写入文件]", r)
        self.assertNotIn("备份", r)
        self.assertEqual(self._read(p), b"hello")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o644)
        self.assertEqual(self._backups(), [])

    def test_atomic_write_no_temp_left(self):
        p = self._p("t.txt")
        tools._tool_write_file(p, "x")
        leftovers = [f for f in os.listdir(self.dir) if f.startswith(".q4write-")]
        self.assertEqual(leftovers, [])
        self.assertIn("不能为空", tools._tool_write_file("", "x"))
        self.assertIn("目标是目录", tools._tool_write_file(self.dir, "x"))

    def test_backup_retention(self):
        p = self._p("keep.txt")
        with open(p, "w") as f:
            f.write("v0\n")
        with mock.patch.object(tools, "BACKUP_KEEP", 3):
            for i in range(1, 6):
                tools._tool_write_file(p, f"v{i}\n")
        bs = [b for b in self._backups() if b.startswith("keep.txt.")]
        self.assertEqual(len(bs), 3)
        # 最新一份备份是最后一次写入前的内容 v4
        self.assertEqual(self._read(os.path.join(self.dir, "backups", bs[-1])), b"v4\n")

    def test_backup_separates_same_basename(self):
        a = self._p("d1/same.txt")
        b = self._p("d2/same.txt")
        os.makedirs(os.path.dirname(a))
        os.makedirs(os.path.dirname(b))
        with open(a, "w") as f:
            f.write("A\n")
        with open(b, "w") as f:
            f.write("B\n")
        tools._tool_write_file(a, "A2\n")
        tools._tool_write_file(b, "B2\n")
        bs = self._backups()
        self.assertEqual(len(bs), 2)
        tags = [b.split(".")[2] for b in bs]
        self.assertEqual(len(set(tags)), 2)

    def test_python_syntax_error_rolls_back_existing(self):
        p = self._p("bad.py")
        with open(p, "w") as f:
            f.write("print('ok')\n")
        r = tools._tool_write_file(p, "def f(:\n")
        self.assertIn("[已回滚]", r)
        self.assertIn("Python 语法错误", r)
        self.assertEqual(self._read(p), b"print('ok')\n")
        # 语法正确的写入成功
        r = tools._tool_write_file(p, "def f():\n    return 1\n")
        self.assertIn("[已覆盖文件]", r)
        self.assertIn("return 1", self._read(p).decode())

    def test_python_syntax_error_removes_new_file(self):
        p = self._p("new_bad.py")
        r = tools._tool_write_file(p, "if True\n    pass\n")
        self.assertIn("[已回滚]", r)
        self.assertIn("已删除新写入的文件", r)
        self.assertFalse(os.path.exists(p))

    def test_json_check(self):
        p = self._p("c.json")
        r = tools._tool_write_file(p, '{"a": 1}')
        self.assertIn("[已写入文件]", r)
        r = tools._tool_write_file(p, '{"a": 1,}')
        self.assertIn("[已回滚]", r)
        self.assertIn("JSON 解析错误", r)
        self.assertEqual(self._read(p), b'{"a": 1}')

    def test_toml_check(self):
        if tools.tomllib is None:
            self.skipTest("无 tomllib")
        p = self._p("c.toml")
        r = tools._tool_write_file(p, "a = 1\n[b]\nc = 'x'\n")
        self.assertIn("[已写入文件]", r)
        r = tools._tool_write_file(p, "a = [1, 2\n")
        self.assertIn("[已回滚]", r)
        self.assertIn("TOML 解析错误", r)
        self.assertEqual(self._read(p), b"a = 1\n[b]\nc = 'x'\n")

    def test_shell_check(self):
        if not tools.shutil.which("bash"):
            self.skipTest("无 bash")
        p = self._p("s.sh")
        r = tools._tool_write_file(p, "#!/bin/bash\nif [ 1 = 1 ]; then\n  echo ok\nfi\n")
        self.assertIn("[已写入文件]", r)
        r = tools._tool_write_file(p, "#!/bin/bash\nif [ 1 = 1 ]; then\n  echo ok\n")
        self.assertIn("[已回滚]", r)
        self.assertIn("bash 语法错误", r)
        self.assertIn(b"echo ok", self._read(p))
        # 无扩展名时按 shebang 识别
        q = self._p("runme")
        r = tools._tool_write_file(q, "#!/bin/bash\nfor i in 1 2; do\n  echo $i\ndone\n")
        self.assertIn("[已写入文件]", r)
        r = tools._tool_write_file(q, "#!/bin/bash\nfor i in 1 2; do\n  echo $i\n")
        self.assertIn("[已回滚]", r)
        self.assertIn("bash 语法错误", r)

    def test_zsh_check(self):
        if not tools.shutil.which("zsh"):
            self.skipTest("无 zsh")
        p = self._p("s.zsh")
        r = tools._tool_write_file(p, "if true; then\n  echo hi\nfi\n")
        self.assertIn("[已写入文件]", r)
        r = tools._tool_write_file(p, "if true; then\n  echo hi\n")
        self.assertIn("[已回滚]", r)
        self.assertIn("zsh 语法错误", r)

    def test_other_ext_no_check(self):
        p = self._p("note.md")
        r = tools._tool_write_file(p, "def f(:\n```\n")
        self.assertIn("[已写入文件]", r)

    def test_syntax_check_direct(self):
        p = self._p("x.py")
        with open(p, "w") as f:
            f.write("x = (\n")
        self.assertIn("Python 语法错误", tools._syntax_check(p))
        with open(p, "w") as f:
            f.write("x = 1\n")
        self.assertIsNone(tools._syntax_check(p))

    def test_is_self_modify(self):
        root, pkg, entry = tools._running_paths()
        self.assertTrue(tools._is_self_modify(entry))
        self.assertTrue(tools._is_self_modify(os.path.join(pkg, "tools.py")))
        self.assertTrue(tools._is_self_modify(pkg))
        self.assertFalse(tools._is_self_modify(self._p("x.py")))
        self.assertFalse(tools._is_self_modify(""))
        self.assertFalse(tools._is_self_modify(root))
        fake_root = self._p("repo")
        fake_pkg = os.path.join(fake_root, "qwen4chat")
        os.makedirs(fake_pkg)
        with mock.patch.object(tools, "_running_paths", return_value=(fake_root, fake_pkg,
                                                                       os.path.join(fake_root, "qwen4-chat.py"))):
            self.assertTrue(tools._is_self_modify(os.path.join(fake_pkg, "app.py")))
            self.assertTrue(tools._is_self_modify(os.path.join(fake_root, "qwen4-chat.py")))
            self.assertFalse(tools._is_self_modify(os.path.join(fake_root, "README.md")))
            # 写运行中的包内文件：结果提示重启，并置 self_modified
            target = os.path.join(fake_pkg, "app.py")
            with open(target, "w") as f:
                f.write("x = 1\n")
            r = tools._tool_write_file(target, "x = 2\n")
            self.assertIn("[已覆盖文件]", r)
            self.assertIn("重启后生效", r)
            self.assertTrue(self.st.get("self_modified"))


class PreviewTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()

    def tearDown(self):
        cleanup(self.dir)

    def _lines(self, content):
        return [t for _k, t in content]

    def test_new_file_preview(self):
        title, content = tools._write_preview({"path": os.path.join(self.dir, "n.py"), "content": "a = 1\nb = 2\n"})
        self.assertEqual(title, "写入文件")
        texts = self._lines(content)
        self.assertTrue(any("新建文件" in t for t in texts))
        self.assertIn("+++ 修改后", texts)
        self.assertIn("--- /dev/null", texts)
        self.assertIn("+a = 1", texts)
        self.assertIn("+b = 2", texts)
        self.assertTrue(any(t.startswith("@@") for t in texts))

    def test_modified_file_preview(self):
        p = os.path.join(self.dir, "m.py")
        with open(p, "w") as f:
            f.write("a = 1\nb = 2\nc = 3\n")
        title, content = tools._write_preview({"path": p, "content": "a = 1\nb = 20\nc = 3\nd = 4\n"})
        texts = self._lines(content)
        self.assertTrue(any("覆盖已有文件" in t for t in texts))
        self.assertIn("改动 +2 -1", texts)
        self.assertIn("-b = 2", texts)
        self.assertIn("+b = 20", texts)
        self.assertIn("+d = 4", texts)
        self.assertIn(" a = 1", texts)
        self.assertIn("--- 原文件", texts)

    def test_unchanged_preview(self):
        p = os.path.join(self.dir, "same.py")
        with open(p, "w") as f:
            f.write("x = 1\n")
        _t, content = tools._write_preview({"path": p, "content": "x = 1\n"})
        self.assertIn("（内容无变化）", self._lines(content))
        self.assertFalse(any(t.startswith("+x") for t in self._lines(content)))

    def test_binary_old_preview(self):
        p = os.path.join(self.dir, "b.bin")
        with open(p, "wb") as f:
            f.write(b"x\x00y")
        _t, content = tools._write_preview({"path": p, "content": "text"})
        self.assertTrue(any("不显示 diff" in t for t in self._lines(content)))

    def test_directory_preview(self):
        _t, content = tools._write_preview({"path": self.dir, "content": "x"})
        self.assertTrue(any("是目录" in t for t in self._lines(content)))

    def test_diff_truncated_at_limit(self):
        p = os.path.join(self.dir, "big.txt")
        body = "".join(f"line {i}\n" for i in range(200))
        _t, content = tools._write_preview({"path": p, "content": body})
        diffs = [t for k, t in content if k == "diff"]
        self.assertEqual(len(diffs), tools.DIFF_MAX_LINES)
        self.assertTrue(any("行未显示" in t and "diff 共" in t for t in self._lines(content)))

    def test_self_modify_warning_in_preview(self):
        p = os.path.join(self.dir, "app.py")
        with open(p, "w") as f:
            f.write("x = 1\n")
        with mock.patch.object(tools, "_is_self_modify", return_value=True):
            _t, content = tools._write_preview({"path": p, "content": "x = 2\n"})
        warns = [t for k, t in content if k == "warn"]
        self.assertEqual(warns, ["⚠ 正在修改运行中的 qwen4-chat：改动重启后生效"])

    def test_diff_lines_crlf_and_no_trailing_newline(self):
        # CRLF 与 LF 视为等价，只显示真正新增的行；没有结尾换行的行也能正常出 diff
        d = tools._diff_lines("a\r\nb", "a\nb\nc")
        self.assertIn(" a", d)
        self.assertIn(" b", d)
        self.assertIn("+c", d)
        self.assertNotIn("-a", d)
        d = tools._diff_lines("x\ny", "x\nz")
        self.assertIn("-y", d)
        self.assertIn("+z", d)

    def test_box_layout_aligned(self):
        from helpers import strip_ansi
        from qwen4chat import ui
        content = [("warn", "⚠ 警告"), ("meta", "meta 行"), ("cmd", "echo " + "x" * 200),
                   ("diff", "+" + "长" * 60), ("diff", "-old"), ("diff", "@@ -1 +1 @@"), ("diff", " ctx")]
        lines = tools._box_lines("执行命令", content)
        plain = [strip_ansi(ln) for ln in lines]
        self.assertTrue(plain[0].startswith("╭─ 执行命令 "))
        self.assertTrue(plain[-1].startswith("╰"))
        self.assertTrue(all(ui._disp_width(p) == ui._disp_width(plain[0]) for p in plain), plain)
        self.assertTrue(any("$ echo xxx" in p for p in plain))
        self.assertTrue(any("长" in p for p in plain))
        self.assertGreater(len(plain), len(content) + 2)  # 长行被折行

    def test_fit_disp_truncates_single_line(self):
        from qwen4chat import ui
        self.assertEqual(tools._fit_disp("abc", 5), "abc")
        self.assertEqual(tools._fit_disp("中文中文", 5), "中文…")   # 4 + … = 5 列
        self.assertEqual(ui._disp_width(tools._fit_disp("a" * 50, 10)), 10)
        self.assertEqual(ui._disp_width(tools._fit_disp("长" * 50, 11)), 11)
        self.assertEqual(tools._fit_disp("abc", 0), "abc")        # width<=0 视为不限宽

    def test_confirm_non_tty_denies(self):
        out = StringIO()
        with redirect_stdout(out):
            d, reason = tools._confirm_tool("write_file", {"path": "x", "content": "y"})
        self.assertEqual(d, "no")
        self.assertEqual(reason, "")
        self.assertIn("非交互环境", out.getvalue())

    def test_confirm_always_shortcut(self):
        tools.state["tool_allow"].add("run_command")
        self.assertEqual(tools._confirm_tool("run_command", {"command": "echo hi"}), ("yes", ""))

    def test_run_tool_call_reason_passed_back(self):
        with mock.patch.object(tools, "_confirm_tool", return_value=("no", "不允许改这个文件")):
            with redirect_stdout(StringIO()):
                r = tools.run_tool_call({"name": "write_file",
                                         "arguments": json.dumps({"path": "x", "content": "y"})})
        self.assertIn("用户拒绝", r)
        self.assertIn("用户说明：不允许改这个文件", r)

    def test_run_tool_call_always_writes(self):
        p = os.path.join(self.dir, "alw.txt")
        tools.state["tool_allow"].add("write_file")
        with redirect_stdout(StringIO()):
            r = tools.run_tool_call({"name": "write_file",
                                     "arguments": json.dumps({"path": p, "content": "ok"})})
        self.assertIn("[已写入文件]", r)
        with open(p) as f:
            self.assertEqual(f.read(), "ok")


class ExitReminderTest(unittest.TestCase):
    def test_self_modified_reminder_on_exit(self):
        d = fresh_env()
        try:
            config.state["self_modified"] = True
            out = StringIO()
            with mock.patch.object(app, "read_line", side_effect=["/exit"]), \
                    mock.patch.object(sys, "argv", ["qwen4-chat.py"]), \
                    redirect_stdout(out):
                app.main()
            self.assertIn("重新启动", out.getvalue())
            self.assertIn("bye", out.getvalue())
        finally:
            cleanup(d)

    def test_no_reminder_when_not_modified(self):
        d = fresh_env()
        try:
            out = StringIO()
            with mock.patch.object(app, "read_line", side_effect=["/exit"]), \
                    mock.patch.object(sys, "argv", ["qwen4-chat.py"]), \
                    redirect_stdout(out):
                app.main()
            self.assertNotIn("重新启动", out.getvalue())
        finally:
            cleanup(d)


if __name__ == "__main__":
    unittest.main()
