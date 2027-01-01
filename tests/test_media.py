"""图片输入：路径解析、编码与剪贴板读取的单元测试。"""
import os
import unittest
from unittest import mock

from helpers import cleanup, fresh_env, media

PNG_1PX = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
           b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
           b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82")


class MediaTest(unittest.TestCase):
    def setUp(self):
        self.dir = fresh_env()

    def tearDown(self):
        cleanup(self.dir)

    def test_is_image_path(self):
        self.assertTrue(media.is_image_path("a.PNG"))
        self.assertTrue(media.is_image_path("/x/y.jpeg"))
        self.assertFalse(media.is_image_path("a.txt"))
        self.assertFalse(media.is_image_path(""))
        self.assertFalse(media.is_image_path(None))

    def test_parse_img_args(self):
        self.assertEqual(media._parse_img_args(""), ([], "", True, None))
        self.assertEqual(media._parse_img_args("--clip 看看"), ([], "看看", True, None))
        self.assertEqual(media._parse_img_args("-c"), ([], "", True, None))
        self.assertEqual(media._parse_img_args("a.png b.jpg 描述一下"),
                         (["a.png", "b.jpg"], "描述一下", False, None))
        self.assertEqual(media._parse_img_args('"my pic.png" 问题'),
                         (["my pic.png"], "问题", False, None))
        # 图片路径必须出现在开头连续位置
        self.assertEqual(media._parse_img_args("问题 a.png"), (None, None, False,
                                                               media._parse_img_args("问题")[3]))
        paths, q, clip, err = media._parse_img_args("noimage.txt")
        self.assertIsNone(paths)
        self.assertIn("未识别到图片路径", err)

    def test_load_image_part_ok(self):
        p = os.path.join(self.dir, "a.png")
        with open(p, "wb") as f:
            f.write(PNG_1PX)
        part, err = media._load_image_part(p)
        self.assertIsNone(err)
        self.assertEqual(part["type"], "image_url")
        self.assertTrue(part["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_load_image_part_errors(self):
        self.assertIn("不支持的图片格式", media._load_image_part(os.path.join(self.dir, "a.txt"))[1])
        self.assertIn("文件不存在", media._load_image_part(os.path.join(self.dir, "no.png"))[1])
        empty = os.path.join(self.dir, "e.png")
        open(empty, "wb").close()
        self.assertIn("空文件", media._load_image_part(empty)[1])
        big = os.path.join(self.dir, "big.png")
        with open(big, "wb") as f:
            f.write(b"x" * 100)
        with mock.patch.object(media, "MAX_IMAGE_BYTES", 50):
            self.assertIn("图片过大", media._load_image_part(big)[1])

    def test_image_part_from_bytes(self):
        part = media._image_part_from_bytes(b"abc", "image/jpeg")
        self.assertEqual(part["image_url"]["url"], "data:image/jpeg;base64,YWJj")

    def test_read_clipboard_no_image(self):
        with mock.patch.object(media, "_clipboard_via_tools", return_value=None), \
                mock.patch.object(media, "_clipboard_via_osascript", return_value=None):
            with self.assertRaises(RuntimeError) as cm:
                media.read_clipboard_image()
        self.assertIn("剪贴板里没有图片", str(cm.exception))

    def test_read_clipboard_via_tools(self):
        with mock.patch.object(media, "_clipboard_via_tools", return_value=(PNG_1PX, "png")):
            raw, ext = media.read_clipboard_image()
        self.assertEqual(raw, PNG_1PX)
        self.assertEqual(ext, "png")

    def test_read_clipboard_converts_non_png(self):
        with mock.patch.object(media, "_clipboard_via_tools", return_value=(b"TIFFDATA", "tiff")), \
                mock.patch.object(media, "_convert_image_to_png", return_value=PNG_1PX) as conv:
            raw, ext = media.read_clipboard_image()
        conv.assert_called_once_with(b"TIFFDATA", "tiff")
        self.assertEqual(raw, PNG_1PX)
        self.assertEqual(ext, "png")


if __name__ == "__main__":
    unittest.main()
