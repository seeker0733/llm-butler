import json
import os
import stat
import unittest
from io import StringIO
from contextlib import redirect_stdout

from helpers import cleanup, config, fresh_env, store


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()

    def tearDown(self):
        cleanup(self.dir)

    def test_obfuscate_roundtrip(self):
        raw = "你好，世界 Q4C1 test".encode("utf-8")
        blob = store._obfuscate(raw)
        self.assertTrue(blob.startswith(b"Q4C1:"))
        self.assertNotIn("你好".encode("utf-8"), blob)
        self.assertEqual(store._deobfuscate(blob), raw)
        self.assertIsNone(store._deobfuscate(b'{"plain": true}'))

    def test_save_load_session(self):
        st = config.state
        st["history"] = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "你好！"}]
        st["system"] = "sys"
        st["summary"] = "摘要内容"
        st["model"] = "m1"
        path = store.save_session("demo")
        self.assertEqual(path, os.path.join(self.dir, "demo.json"))
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode, 0o600)
        with open(path, "rb") as f:
            blob = f.read()
        self.assertTrue(blob.startswith(b"Q4C1:"))
        self.assertNotIn("你好".encode("utf-8"), blob)
        st["history"] = []
        st["summary"] = ""
        out = StringIO()
        with redirect_stdout(out):
            store.load_session("demo")
        self.assertEqual(len(st["history"]), 2)
        self.assertEqual(st["summary"], "摘要内容")
        self.assertEqual(st["system"], "sys")
        self.assertEqual(st["session"], "demo")
        self.assertIn("已加载会话「demo」", out.getvalue())

    def test_legacy_plaintext_session(self):
        legacy = {
            "name": "old", "model": "m", "system": "", "thinking": True,
            "updated": "2026-01-01 00:00:00",
            "messages": [
                {"role": "user", "content": config.SUMMARY_PREFIX + "旧摘要"},
                {"role": "user", "content": "问题"},
                {"role": "assistant", "content": "回答"},
            ],
        }
        with open(os.path.join(self.dir, "old.json"), "w", encoding="utf-8") as f:
            json.dump(legacy, f, ensure_ascii=False)
        with redirect_stdout(StringIO()):
            store.load_session("old")
        self.assertEqual(config.state["summary"], "旧摘要")
        self.assertEqual(len(config.state["history"]), 2)
        self.assertEqual(config.state["history"][0]["content"], "问题")

    def test_input_history_multiline_persist(self):
        store._push_history("第一行\n第二行")
        store._push_history("第一行\n第二行")  # 连续重复不追加
        store._push_history("hi")
        self.assertEqual(len(store.INPUT_HISTORY), 2)
        store.save_input_history()
        hp = os.path.join(self.dir, ".history")
        with open(hp, "rb") as f:
            blob = f.read()
        self.assertTrue(blob.startswith(b"Q4C1:"))
        self.assertNotIn("第一行".encode("utf-8"), blob)
        store.INPUT_HISTORY[:] = []
        self.assertEqual(store.load_input_history(), 2)
        self.assertEqual(store.INPUT_HISTORY[0], "第一行\n第二行")
        self.assertEqual(store.INPUT_HISTORY[1], "hi")

    def test_input_history_legacy_plaintext(self):
        hp = os.path.join(self.dir, ".history")
        with open(hp, "w", encoding="utf-8") as f:
            f.write("a\nb\n\nc\n")
        self.assertEqual(store.load_input_history(), 3)
        self.assertEqual(store.INPUT_HISTORY, ["a", "b", "c"])
        store.save_input_history()
        with open(hp, "rb") as f:
            self.assertTrue(f.read().startswith(b"Q4C1:"))

    def test_input_history_trim(self):
        for i in range(store.HISTORY_MAX + 5):
            store._push_history(f"m{i}")
        self.assertEqual(len(store.INPUT_HISTORY), store.HISTORY_MAX)
        self.assertEqual(store.INPUT_HISTORY[0], "m5")

    def test_export_md(self):
        st = config.state
        st["history"] = [
            {"role": "user", "content": "问题"},
            {"role": "assistant", "content": "回答",
             "tool_calls": [{"id": "1", "type": "function",
                             "function": {"name": "read_file", "arguments": "{\"path\":\"a\"}"}}]},
            {"role": "tool", "name": "read_file", "content": "结果"},
        ]
        st["system"] = "系统"
        st["summary"] = "摘要"
        out_path = os.path.join(self.dir, "out.md")
        with redirect_stdout(StringIO()):
            store.export_md("sess", out_path)
        with open(out_path, encoding="utf-8") as f:
            text = f.read()
        for needle in ("# 会话 sess", "## 系统提示", "## 此前对话摘要", "## 你", "## Qwen4",
                       "工具调用", "read_file", "## 工具结果 read_file", "结果"):
            self.assertIn(needle, text)

    def test_list_sessions(self):
        config.state["history"] = [{"role": "user", "content": "x"}]
        store.save_session("one")
        out = StringIO()
        with redirect_stdout(out):
            store.list_sessions()
        self.assertIn("one", out.getvalue())
        self.assertIn("1 条", out.getvalue())


if __name__ == "__main__":
    unittest.main()
