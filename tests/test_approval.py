"""设备准入审批、角色与控制面隔离测试。"""
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from qwen4chat import gateway, service
from test_gateway import Upstream


def free_port():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def req(url, token=None, data=None, method=None):
    body = json.dumps(data).encode() if data is not None else None
    headers = {"Authorization": "Bearer " + token} if token else {}
    if body:
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=body, headers=headers,
                               method=method or ("POST" if body else "GET"))
    try:
        with urllib.request.urlopen(r, timeout=3) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


class ApprovalTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="q4appr-")
        pm = mock.patch.object(gateway, "_host_memory", return_value={"total_gb": 32.0, "free_pct": 50.0})
        pm.start()
        self.addCleanup(pm.stop)
        self.up = Upstream()
        self.port = free_port()
        cfg, acc = service.ensure_config(d=self.d, mode="local", port=self.port)
        cfg["upstream"] = self.up.url
        service._save_json(service._config_path(self.d), cfg)
        self.acc = acc
        self.base = f"http://127.0.0.1:{self.port}"
        service.start_gateway(d=self.d, mode="local", port=self.port)

    def tearDown(self):
        service.stop_gateway(d=self.d)
        self.up.close()
        shutil.rmtree(self.d, ignore_errors=True)

    def _apply(self, code, nonce, label="我的 iPhone"):
        return req(self.base + "/v1/requests",
                   data={"code": code, "nonce": nonce, "label": label, "platform": "iOS"})

    def test_request_approval_claim_full_flow(self):
        admin = self.acc["admin_token"]
        code, res = req(self.base + "/admin/requests", admin, {"label": "我的 iPhone"})
        self.assertEqual(code, 200)
        rid, apply_code = res["id"], res["code"]
        self.assertIn("&code=", res["connect"])
        self.assertIn("mode=request", res["connect"])
        self.assertNotIn("&token=", res["connect"])

        # 扫码后提交申请，申请码本身不能直接访问业务接口
        code, applied = self._apply(apply_code, "device-nonce-1")
        self.assertEqual((code, applied["status"]), (200, "pending"))
        code, body = req(self.base + "/v1/status", apply_code)
        self.assertEqual(code, 403)
        self.assertIn("批准", body["error"])
        code, _ = req(self.base + "/v1/models", apply_code)
        self.assertEqual(code, 403)

        # owner 尚未批准时不能领取
        code, _ = req(self.base + f"/v1/requests/{rid}/claim", apply_code, {"nonce": "device-nonce-1"})
        self.assertEqual(code, 403)

        # owner 批准（正式令牌不出现在管理响应里）
        code, res = req(self.base + f"/admin/requests/{rid}/approve", admin, {})
        self.assertEqual((code, res["ok"]), (200, True))
        self.assertNotIn("token", res)

        # 设备凭申请码 + 本机 nonce 一次性领取正式令牌
        code, claimed = req(self.base + f"/v1/requests/{rid}/claim", apply_code, {"nonce": "device-nonce-1"})
        self.assertEqual((code, claimed["status"]), (200, "active"))
        device_token = claimed["token"]
        self.assertNotEqual(device_token, apply_code)
        code, _ = req(self.base + f"/v1/requests/{rid}/claim", apply_code, {"nonce": "device-nonce-1"})
        self.assertEqual(code, 403)  # 一次性，不可重复领取

        # 正式令牌可用；申请码仍不可用；nonce 错误不可领取
        code, _ = req(self.base + "/v1/status", device_token)
        self.assertEqual(code, 200)
        code, _ = req(self.base + "/v1/status", apply_code)
        self.assertEqual(code, 401)
        code, _ = req(self.base + "/admin/status", device_token)
        self.assertEqual(code, 403)

        # 申请码不可二次提交
        code, _ = self._apply(apply_code, "device-nonce-2")
        self.assertEqual(code, 403)

    def test_admin_role_and_owner_boundary(self):
        admin = self.acc["admin_token"]
        _, r1 = req(self.base + "/admin/requests", admin, {"label": "管理员手机"})
        self.assertEqual(self._apply(r1["code"], "n1")[0], 200)
        req(self.base + f"/admin/requests/{r1['id']}/approve", admin, {})
        _, c1 = req(self.base + f"/v1/requests/{r1['id']}/claim", r1["code"], {"nonce": "n1"})
        admin_device = c1["token"]

        _, r2 = req(self.base + "/admin/requests", admin, {"label": "普通手机"})
        self.assertEqual(self._apply(r2["code"], "n2")[0], 200)

        # 普通设备不能审批、看管理接口
        code, _ = req(self.base + "/admin/requests", self.acc["device_token"], {"label": "x"})
        self.assertEqual(code, 403)
        code, _ = req(self.base + f"/admin/requests/{r2['id']}/approve", self.acc["device_token"], {})
        self.assertEqual(code, 403)

        # owner 提升管理员；管理员可审批、看设备，但不能改角色或触碰 owner 凭证
        code, _ = req(self.base + "/admin/users/" + r1["id"], admin, {"role": "admin"})
        self.assertEqual(code, 200)
        code, _ = req(self.base + "/admin/requests", admin_device)
        self.assertEqual(code, 200)
        code, _ = req(self.base + "/admin/users", admin_device)
        self.assertEqual(code, 200)
        code, body = req(self.base + "/admin/users/" + r2["id"], admin_device, {"role": "admin"})
        self.assertEqual(code, 403)
        self.assertIn("所有者", body["error"])
        code, _ = req(self.base + f"/admin/requests/{r2['id']}/approve", admin_device, {})
        self.assertEqual(code, 200)
        # owner 撤销管理员
        code, _ = req(self.base + "/admin/users/" + r1["id"], admin, {"role": "device"})
        self.assertEqual(code, 200)
        code, _ = req(self.base + "/admin/users", admin_device)
        self.assertEqual(code, 403)

    def test_control_plane_survives_model_down(self):
        """控制面是保障者：模型不可用时状态、审批、踢人均可用，不占槽位。"""
        self.up.close()
        admin = self.acc["admin_token"]
        # 上游已关闭，/v1/status 仍返回 200 与中文结论
        code, st = req(self.base + "/v1/status", admin)
        self.assertEqual(code, 200)
        self.assertTrue(any("模型未就绪" in x for x in st["summary"]))
        # 审批照常可用
        code, r = req(self.base + "/admin/requests", admin, {"label": "离线审批"})
        self.assertEqual(code, 200)
        code, _ = self._apply(r["code"], "n-offline")
        self.assertEqual(code, 200)
        code, res = req(self.base + f"/admin/requests/{r['id']}/approve", admin, {})
        self.assertEqual((code, res["ok"]), (200, True))
        code, _ = req(self.base + "/admin/kick", admin, {"request_id": "nonexistent"})
        self.assertEqual(code, 200)
        code, _ = req(self.base + "/admin/users", admin)
        self.assertEqual(code, 200)
        # ActiveManager 完全未被占用
        self.assertEqual(self._gateway_manager_snapshot(), (0, 0))

    def _gateway_manager_snapshot(self):
        # 通过另一个同状态目录的 ActiveManager 打印对比不可行，直接断言服务层状态无排队
        st = service.status(d=self.d)
        return (st["details"].get("active", 0), st["details"].get("queued", 0))

    def test_expired_request_is_purged(self):
        store = gateway.TokenStore(os.path.join(self.d, "exp.json"))
        tid, code = store.add("过期申请", status="pending", ttl=1)
        with mock.patch.object(gateway, "_now", return_value=time.time() + 10):
            self.assertIsNone(store.lookup(code))
            self.assertNotIn(tid, store.items)

    def test_service_connect_request_helpers(self):
        admin = self.acc["admin_token"]
        info = service.connect_info(d=self.d, request=True, label="待批准手机")
        self.assertTrue(info["request"])
        self.assertIn("&code=", info["connect"])
        self.assertTrue(os.path.isfile(info["qr"]))
        pending = service.connect_info(d=self.d, pending=True)["pending"]
        self.assertEqual(len(pending), 1)
        rid = pending[0]["id"]
        own = service.connect_info(d=self.d)
        self.assertNotIn("&code=", own["connect"])
        # 尚未扫码提交申请时不能批准
        res2 = service.connect_info(d=self.d, approve=rid)
        self.assertFalse(res2["ok"])
        # 手机扫码提交申请后，owner 可以批准
        import urllib.parse
        code = urllib.parse.parse_qs(urllib.parse.urlparse(info["connect"]).query)["code"][0]
        self.assertEqual(self._apply(code, "n-cli")[0], 200)
        res = service.connect_info(d=self.d, approve=rid)
        self.assertTrue(res["ok"])
        _, r2 = req(self.base + "/admin/requests", admin, {"label": "未扫码"})
        res3 = service.connect_info(d=self.d, reject=r2["id"])
        self.assertTrue(res3["ok"])


if __name__ == "__main__":
    unittest.main()
