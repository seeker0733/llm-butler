"""产品化服务端命令族测试：自动配置、凭证、扫码、起停、状态与管理页免密。"""
import json
import os
import shutil
import socket
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

from helpers import cleanup, fresh_env
from qwen4chat import gateway, service
from test_gateway import Upstream


def free_port():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _get(url, token=None):
    h = {"Authorization": "Bearer " + token} if token else {}
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class ServiceUnitTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="q4svc-")

    def tearDown(self):
        cleanup(self.d)

    def test_ensure_config_creates_private_credentials_and_qr(self):
        cfg, acc = service.ensure_config(d=self.d, mode="local", port=18091)
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertEqual(cfg["port"], 18091)
        self.assertEqual(cfg["mode"], "local")
        # 配置里只存摘要，不存明文
        self.assertEqual(cfg["device_token_hash"], gateway._hash(acc["device_token"]))
        self.assertEqual(cfg["admin_token_hash"], gateway._hash(acc["admin_token"]))
        self.assertNotIn(acc["device_token"], json.dumps(cfg))
        self.assertNotIn(acc["admin_token"], json.dumps(cfg))
        self.assertEqual(oct(os.stat(os.path.join(self.d, "gateway-access.txt")).st_mode & 0o777), "0o600")
        self.assertEqual(oct(os.stat(os.path.join(self.d, "gateway.json")).st_mode & 0o777), "0o600")
        self.assertTrue(os.path.isfile(acc["qr"]))
        self.assertIn(acc["device_token"], acc["connect"])
        cfg2, acc2 = service.ensure_config(d=self.d, mode="local", port=18091)
        self.assertEqual(acc["device_token"], acc2["device_token"])
        self.assertEqual(acc["admin_token"], acc2["admin_token"])

    def test_network_detection_modes(self):
        host, mode, _ = service.detect_network("local")
        self.assertEqual((host, mode), ("127.0.0.1", "local"))
        with mock.patch.object(service, "_tailscale_ip", return_value="100.1.2.3"):
            self.assertEqual(service.detect_network("auto")[:2], ("100.1.2.3", "tailscale"))
            self.assertEqual(service.detect_network("tailscale")[:2], ("100.1.2.3", "tailscale"))
        with mock.patch.object(service, "_tailscale_ip", return_value=None):
            self.assertEqual(service.detect_network("auto")[:2], ("127.0.0.1", "local"))
            with self.assertRaises(service.ServiceError):
                service.detect_network("tailscale")
        with mock.patch.object(service, "_lan_ip", return_value="192.168.1.9"):
            self.assertEqual(service.detect_network("lan")[:2], ("192.168.1.9", "lan"))

    def test_daemon_env_drops_sandbox_shims(self):
        with mock.patch.dict(os.environ, {
            "PYTHONPATH": "/some/shim", "CODEBUDDY_SANDBOX_BROKER_EXECUTION_ATTEMPT_ID": "x",
            "SANDBOX_CENTER_IPC_ADDRESS": "/tmp/x", "HOME": "/tmp/home",
        }, clear=False):
            env = service._daemon_env()
        self.assertNotIn("PYTHONPATH", env)
        self.assertFalse(any(k.startswith("CODEBUDDY_") for k in env))
        self.assertEqual(env["HOME"], "/tmp/home")


class ServiceIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="q4svc-run-")
        pm = mock.patch.object(gateway, "_host_memory", return_value={"total_gb": 32.0, "free_pct": 50.0})
        pm.start()
        self.addCleanup(pm.stop)
        self.up = Upstream()
        self.port = free_port()
        cfg, acc = service.ensure_config(d=self.d, mode="local", port=self.port)
        # 指向测试用模拟 llama-server
        cfg["upstream"] = self.up.url
        service._save_json(service._config_path(self.d), cfg)
        self.acc = acc
        self.started = False

    def tearDown(self):
        service.stop_gateway(d=self.d)
        self.up.close()
        cleanup(self.d)

    def _start(self):
        info = service.start_gateway(d=self.d, mode="local", port=self.port)
        self.started = True
        return info

    def test_start_status_admin_and_stop(self):
        info = self._start()
        self.assertFalse(info["already_running"])
        self.assertTrue(service.gateway_running(self.port, self.acc["admin_token"]))

        # 状态：第一层中文结论，--details 展开指标
        st = service.status(d=self.d)
        self.assertTrue(any(x in " ".join(st["summary"]) for x in
                            ("一切正常", "主机内存较紧张", "主机当前排队", "主机正在回复")))
        self.assertIn("拍照/图片提问", " ".join(st["summary"]))
        self.assertTrue(st["gateway_running"])
        det = service.status(details=True, d=self.d)
        self.assertIn("技术指标", det["summary"])
        self.assertIn("模型", " ".join(det["summary"]))

        # 本机管理页免密口令、远程拒绝
        code, body = _get(f"http://127.0.0.1:{self.port}/admin/local-token")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["token"], self.acc["admin_token"])

        # 设备令牌可访问状态与转发
        code, _ = _get(f"http://127.0.0.1:{self.port}/v1/status", self.acc["device_token"])
        self.assertEqual(code, 200)
        code, body = _get(f"http://127.0.0.1:{self.port}/v1/models", self.acc["device_token"])
        self.assertEqual(json.loads(body)["data"][0]["id"], "test-model")

        self.assertEqual(service.admin_url(d=self.d), f"http://127.0.0.1:{self.port}/admin")
        self.assertTrue(service.stop_gateway(d=self.d)["stopped"])
        self.assertFalse(service.gateway_running(self.port, self.acc["admin_token"]))
        stopped = service.status(d=self.d)
        self.assertTrue(any("接入层未运行" in x for x in stopped["summary"]))

    def test_connect_and_new_device(self):
        self._start()
        info = service.connect_info(d=self.d)
        self.assertFalse(info["new_device"])
        self.assertIn(self.acc["device_token"], info["connect"])
        self.assertTrue(os.path.isfile(info["qr"]))
        new = service.connect_info(d=self.d, new_device="我的 iPad")
        self.assertTrue(new["new_device"])
        self.assertNotEqual(new["token"], self.acc["device_token"])
        code, _ = _get(f"http://127.0.0.1:{self.port}/v1/status", new["token"])
        self.assertEqual(code, 200)
        # 原设备仍然可用
        code, _ = _get(f"http://127.0.0.1:{self.port}/v1/status", self.acc["device_token"])
        self.assertEqual(code, 200)


class GatewayLocalAdminTest(unittest.TestCase):
    def test_admin_token_hash_without_plaintext(self):
        d = fresh_env()
        try:
            gw = gateway.Gateway("127.0.0.1", 0, "http://127.0.0.1:9",
                                 token="dev", admin_token_hash=gateway._hash("adm"),
                                 state_path=os.path.join(d, "t.json"),
                                 log_path=os.path.join(d, "g.log"),
                                 debug_path=os.path.join(d, "d.log"))
            self.assertEqual(gw.admin_token, "")
            from http.server import ThreadingHTTPServer
            import threading
            httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                        lambda *a, **k: gateway.Handler(*a, gateway=gw, **k))
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                code, _ = _get(base + "/admin/status", "adm")
                self.assertEqual(code, 200)
                code, body = _get(base + "/admin/local-token")
                self.assertEqual(code, 403)
                code, body = _get(base + "/admin/status", "wrong")
                self.assertEqual(code, 401)
            finally:
                httpd.shutdown()
                httpd.server_close()
        finally:
            cleanup(d)


if __name__ == "__main__":
    unittest.main()
