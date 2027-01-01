"""私有接入层（gateway.py）：令牌、分层日志、通道控制、踢人、状态与转发测试。"""
import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from helpers import cleanup, fresh_env
from qwen4chat import gateway


class Upstream:
    """模拟 llama-server：/health /props /v1/models 与 SSE 流式补全。"""

    def __init__(self, slow=False):
        self.slow = slow
        self.auth_seen = []
        self.bodies = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.daemon_threads = True
        self.t = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.t.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _handler(self):
        up = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, obj):
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/health":
                    return self._json({"status": "ok"})
                if self.path == "/props":
                    return self._json({"model_alias": "test-model", "modalities": {"vision": True},
                                       "default_generation_settings": {"n_ctx": 4096}, "total_slots": 1})
                if self.path == "/v1/models":
                    return self._json({"data": [{"id": "test-model"}]})
                self.send_error(404)

            def do_POST(self):
                up.auth_seen.append(self.headers.get("Authorization"))
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                up.bodies.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                chunks = ["你好", "世界"] if not up.slow else ["x" * 4096] * 20
                for c in chunks:
                    try:
                        self.wfile.write(f'data: {{"choices":[{{"delta":{{"content":"{c}"}}}}]}}\n\n'.encode())
                        self.wfile.flush()
                    except OSError:
                        return
                    time.sleep(0.05 if up.slow else 0.01)
                try:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except OSError:
                    pass

        return H

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class GatewayFixture:
    def __init__(self, d, upstream, **kw):
        self.d = d
        self.up = upstream
        self.log = os.path.join(d, "gateway.log")
        self.state = os.path.join(d, "tokens.json")
        self.gw = gateway.Gateway(
            "127.0.0.1", 0, upstream.url, token="dev-token", admin_token="admin-token",
            state_path=self.state, log_path=self.log, debug_path=os.path.join(d, "debug.log"),
            **kw)
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), lambda *a, **k: gateway.Handler(*a, gateway=self.gw, **k))
        self.httpd.daemon_threads = True
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def req(self, path, token="dev-token", data=None, method=None):
        headers = {"Authorization": "Bearer " + token} if token else {}
        if data is not None:
            data = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        r = urllib.request.Request(self.url + path, data=data, headers=headers,
                                   method=method or ("POST" if data is not None else "GET"))
        return urllib.request.urlopen(r, timeout=10)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class UnitTest(unittest.TestCase):
    def setUp(self):
        self.d = fresh_env()

    def tearDown(self):
        cleanup(self.d)

    def test_token_store_hashes_only_and_persistence(self):
        p = os.path.join(self.d, "t.json")
        st = gateway.TokenStore(p)
        tid, plain = st.add("张总的 iPhone")
        with open(p, encoding="utf-8") as f:
            self.assertNotIn(plain, f.read())
        self.assertEqual(st.lookup(plain)["id"], tid)
        self.assertTrue(st.set_enabled(tid, False))
        self.assertIsNone(st.lookup(plain))
        self.assertTrue(st.set_enabled(tid, True))
        st2 = gateway.TokenStore(p)
        self.assertEqual(st2.lookup(plain)["label"], "张总的 iPhone")
        self.assertTrue(st2.revoke(tid))
        self.assertIsNone(st2.lookup(plain))

    def test_logger_levels_and_expiry(self):
        lg = gateway.GatewayLogger(os.path.join(self.d, "g.log"), os.path.join(self.d, "d.log"))
        lg.log("hit", prompt_chars=10)
        lg.log("detail", level="L1", error="boom")
        lg.body("request", "机密财务数据")
        with open(lg.path, encoding="utf-8") as f:
            txt = f.read()
        self.assertIn("hit", txt)
        self.assertNotIn("detail", txt)
        self.assertFalse(os.path.exists(lg.debug_path))
        lg.enable_body_debug(1)
        lg.log("detail", level="L1", error="boom")
        lg.body("request", "机密财务数据")
        with open(lg.path, encoding="utf-8") as f:
            self.assertIn("detail", f.read())
        with open(lg.debug_path, encoding="utf-8") as f:
            self.assertIn("机密财务数据", f.read())
        lg.clear_debug()
        self.assertFalse(lg.status()["body_debug_active"])
        self.assertFalse(os.path.exists(lg.debug_path))

    def test_active_manager_queue_and_kick(self):
        m = gateway.ActiveManager(max_concurrent=1, max_queue=1, queue_timeout=0.3)
        a = m.acquire("t1", "A", "/v1/chat/completions")
        box = {}

        def wait():
            try:
                box["info"] = m.acquire("t2", "B", "/v1/chat/completions")
            except gateway.GatewayError as e:
                box["err"] = str(e)

        waiter = threading.Thread(target=wait)
        waiter.start()
        time.sleep(0.05)
        self.assertEqual(m.snapshot()["queue"][0]["position"], 1)
        with self.assertRaisesRegex(gateway.GatewayError, "排队已满"):
            m.acquire("t3", "C", "/v1/chat/completions")
        self.assertEqual(m.kick(rid=a["rid"]), [a["rid"]])
        self.assertTrue(a["cancel"].is_set())
        m.release(a["rid"])
        waiter.join(timeout=2)
        self.assertIn("info", box)
        self.assertEqual(len(m.active), 1)

    def test_status_summary_and_details_mocked(self):
        m = gateway.ActiveManager()
        with mock.patch.object(gateway, "_probe", return_value={
                "model_alias": "m", "modalities": {"vision": False},
                "default_generation_settings": {"n_ctx": 8192}, "total_slots": 1}), \
             mock.patch.object(gateway, "_host_memory", return_value={"total_gb": 32, "free_pct": 50}), \
             mock.patch.object(gateway, "_last_speed", return_value=41.2), \
             mock.patch.object(gateway, "_dir_size", return_value=1024**3):
            st = gateway.host_status("http://127.0.0.1:8080", m, "nope.log", "nope")
        self.assertIn("一切正常", " ".join(st["summary"]))
        self.assertIn("视觉未启用，暂不能发图", st["summary"])
        self.assertFalse(st["details"]["vision"])
        self.assertEqual(st["details"]["tokens_per_sec"], 41.2)
        self.assertEqual(st["details"]["cache_gb"], 1.0)
        with mock.patch.object(gateway, "_probe", return_value=None), \
             mock.patch.object(gateway, "_host_memory", return_value={"total_gb": 32, "free_pct": 8}):
            st2 = gateway.host_status("http://127.0.0.1:8080", m, "nope.log", "nope")
        self.assertIn("主机模型未就绪", " ".join(st2["summary"]))

    def test_gateway_rejects_non_loopback_without_tokens(self):
        with self.assertRaisesRegex(gateway.GatewayError, "QWEN4_GATEWAY_TOKEN"):
            gateway.Gateway("192.168.1.5", 8090, "http://127.0.0.1:8080", token=None)
        with self.assertRaisesRegex(gateway.GatewayError, "QWEN4_GATEWAY_ADMIN"):
            gateway.Gateway("192.168.1.5", 8090, "http://127.0.0.1:8080", token="t", admin_token=None)


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.d = fresh_env()
        self.up = Upstream()
        self.fx = GatewayFixture(self.d, self.up)

    def tearDown(self):
        self.fx.close()
        self.up.close()
        cleanup(self.d)

    def test_auth_and_status_endpoints(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.fx.req("/v1/status", token="")
        self.assertEqual(cm.exception.code, 401)
        r = json.load(self.fx.req("/v1/status"))
        self.assertTrue(r["summary"])
        self.assertTrue(r["details"]["model_ready"])
        self.assertTrue(r["details"]["vision"])
        r2 = json.load(self.fx.req("/admin/status", token="admin-token"))
        self.assertIn("active", r2)
        self.assertTrue(self.fx.req("/admin", token="").read(20).startswith(b"<!doctype html>"))

    def test_forward_sse_and_upstream_auth(self):
        with self.fx.req("/v1/chat/completions", data={"messages": [{"role": "user", "content": "秘密内容"}]}) as r:
            body = r.read().decode()
        self.assertIn("你好", body)
        self.assertIn("世界", body)
        self.assertIn("data: [DONE]", body)
        self.assertEqual(self.up.auth_seen, ["Bearer local"])
        with open(self.fx.log, encoding="utf-8") as f:
            logs = f.read()
        self.assertIn("stream_end", logs)
        self.assertNotIn("秘密内容", logs)
        self.assertNotIn("你好", logs)

    def test_admin_user_management(self):
        added = json.load(self.fx.req("/admin/users", token="admin-token",
                                      data={"label": "设备 B"}))
        plain = added["token"]
        self.assertIn("llmbutler://connect?", added["connect"])
        self.assertEqual(json.load(self.fx.req("/v1/status", token=plain))["details"]["model_ready"], True)
        self.assertEqual(json.load(self.fx.req("/admin/users", token="admin-token"))["items"][1]["label"], "设备 B")
        tid = added["id"]
        self.fx.req(f"/admin/users/{tid}", token="admin-token", data={"enabled": False}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.fx.req("/v1/status", token=plain)
        self.assertEqual(cm.exception.code, 401)
        self.fx.req(f"/admin/users/{tid}", token="admin-token", method="DELETE")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.fx.req(f"/admin/users/{tid}", token="admin-token", data={"enabled": True}, method="POST")
        self.assertEqual(cm.exception.code, 404)

    def test_kick_frees_slot_and_lets_waiter_proceed(self):
        self.up.close()
        self.up = Upstream(slow=True)
        self.fx.close()
        self.fx = GatewayFixture(self.d, self.up, max_concurrent=1, max_queue=2)

        results, errors = [], []

        def call(tok):
            try:
                with self.fx.req("/v1/chat/completions", token=tok,
                                 data={"messages": [{"role": "user", "content": "hi"}]}) as r:
                    results.append((tok, r.read().decode()))
            except Exception as e:
                errors.append((tok, type(e).__name__))

        added = json.load(self.fx.req("/admin/users", token="admin-token", data={"label": "第二台"}))
        t1 = threading.Thread(target=call, args=("dev-token",))
        t1.start()
        time.sleep(0.15)
        t2 = threading.Thread(target=call, args=(added["token"],))
        t2.start()
        time.sleep(0.15)
        snap = self.fx.gw.manager.snapshot()
        self.assertEqual(len(snap["active"]), 1)
        self.assertEqual(len(snap["queue"]), 1)
        kicked = json.load(self.fx.req("/admin/kick", token="admin-token",
                                       data={"request_id": snap["active"][0]["rid"]}))["kicked"]
        self.assertEqual(len(kicked), 1)
        t1.join(timeout=5)
        t2.join(timeout=8)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertTrue(any(tok == added["token"] for tok, _ in results))


if __name__ == "__main__":
    unittest.main()
