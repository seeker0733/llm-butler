"""零依赖二维码模块测试：结构正确性与可选真实解码。"""
import os
import tempfile
import unittest

from qwen4chat import qr

try:
    import cv2
except ImportError:
    cv2 = None


class QRTest(unittest.TestCase):
    def test_structure_and_format(self):
        for text in ("HELLO", "hello", "a" * 50, "llmbutler://connect?host=127.0.0.1&port=8090&token=abc"):
            m = qr.matrix(text)
            n = len(m)
            self.assertIn(n, (21, 25, 29, 33, 37, 41, 45, 49, 53))
            # 三个定位图形
            for x, y in ((0, 0), (n - 7, 0), (0, n - 7)):
                self.assertTrue(m[y][x] and m[y + 6][x + 6] and not m[y + 1][x + 1])
            # 时序图案
            self.assertTrue(m[6][8] and m[8][6])

    def test_png_and_optional_decode(self):
        s = "llmbutler://connect?host=100.107.4.120&port=8090&token=TestToken-0123456789"
        d = tempfile.mkdtemp(prefix="q4qr-")
        p = os.path.join(d, "connect.png")
        try:
            qr.write_png(s, p)
            with open(p, "rb") as f:
                self.assertTrue(f.read(8).startswith(b"\x89PNG\r\n\x1a\n"))
            if cv2 is not None:
                img = cv2.imread(p)
                self.assertEqual(cv2.QRCodeDetector().detectAndDecode(img)[0], s)
            for length in (5, 30, 80, 130, 180, 225):
                qr.write_png("a" * length, p)
                if cv2 is not None:
                    self.assertEqual(cv2.QRCodeDetector().detectAndDecode(cv2.imread(p))[0], "a" * length)
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)

    def test_capacity_and_utf8(self):
        with self.assertRaises(qr.QRError):
            qr.matrix("x" * 240)
        self.assertIn("二维码容量", str(qr.QRError("内容超过二维码容量")))
        # 中文按 UTF-8 字节计入容量
        self.assertGreaterEqual(len(qr.matrix("中文")), 21)


if __name__ == "__main__":
    unittest.main()
