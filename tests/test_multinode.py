"""P2-0 多实例与 CLI 多端点测试：迁移兼容、实例解析、状态总览、端点注册、会话绑定与协议身份块。"""
import io
import json
import os
import socket
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from helpers import cleanup, fresh_env, set_base
from qwen4chat import config, endpoints, gateway, service, store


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
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _old_deployment(d, port=8090, upstream="http://127.0.0.1:8080"):
    """模拟旧版单实例部署：仅根目录 gateway.json。"""
    with open(os.path.join(d, "gateway.json"), "w") as f:
        json.dump({"port": port, "mode": "auto", "admin_token_hash": "a",
                   "device_token_hash": "d", "upstream": upstream}, f)
    return d


class MultiInstanceTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="q4multi-")

    def tearDown(self):
        cleanup(self.d)

    def test_legacy_migration_creates_default_instance(self):
        _old_deployment(self.d, port=8090, upstream="http://127.0.0.1:8081")
        insts = service.list_instances(self.d)
        self.assertEqual(len(insts), 1)
        d0 = insts[0]
        self.assertEqual(d0["dir"], "")          # 根目录：凭证零迁移
        self.assertEqual(int(d0["gateway_port"]), 8090)
        self.assertEqual(int(d0["model_port"]), 8081)
        # 再次读取不重复生成
        self.assertEqual(service.ensure_servers(self.d)["instances"], insts)

    def test_resolve_by_name_and_id_and_errors(self):
        _old_deployment(self.d)
        i2 = service.add_instance(d=self.d, name="合同看图")
        self.assertEqual(service.resolve_instance(d=self.d)["instance_id"],
                         service.list_instances(self.d)[0]["instance_id"])  # 无 key → 默认实例
        self.assertEqual(service.resolve_instance(d=self.d, key="合同看图")["instance_id"],
                         i2["instance_id"])
        self.assertEqual(service.resolve_instance(d=self.d, key=i2["instance_id"]),
                         service.resolve_instance(d=self.d, key="合同看图"))
        with self.assertRaises(service.ServiceError):
            service.resolve_instance(d=self.d, key="不存在")
        service.add_instance(d=self.d, name="合同看图")  # 同名歧义
        with self.assertRaises(service.ServiceError):
            service.resolve_instance(d=self.d, key="合同看图")

    def test_add_instance_allocates_ports_and_dirs(self):
        _old_deployment(self.d, port=8090)
        i2 = service.add_instance(d=self.d, name="合同看图", vision=True)
        self.assertEqual((i2["gateway_port"], i2["model_port"]), (8091, 8081))
        self.assertEqual(i2["dir"], os.path.join(service.INSTANCES_SUBDIR, i2["instance_id"]))
        i3 = service.add_instance(d=self.d)
        self.assertEqual((i3["gateway_port"], i3["model_port"]), (8092, 8082))

    def test_set_instance_name_persists(self):
        _old_deployment(self.d)
        iid = service.list_instances(self.d)[0]["instance_id"]
        service.set_instance_name(iid, "财务", d=self.d)
        self.assertEqual(service.resolve_instance(d=self.d, key="财务")["instance_id"], iid)
        self.assertEqual(service.instance_display(service.resolve_instance(d=self.d)),
                         "财务")

    def test_status_all_overview_and_single(self):
        _old_deployment(self.d)
        service.add_instance(d=self.d, name="合同看图")
        out = service.status_all(d=self.d)
        head = out["summary"][0]
        self.assertIn("个实例", head)
        self.assertEqual(len(out["summary"]) - 1, 2)
        single = service.status_all(d=self.d, name="合同看图")
        self.assertEqual(single["instance"], "合同看图")
        self.assertIn("instance_id", single)

    def test_prompt_instance_name_skips_when_named_or_non_tty(self):
        _old_deployment(self.d)
        inst = service.resolve_instance(d=self.d)
        self.assertEqual(service.prompt_instance_name(d=self.d, inst=inst), inst)  # 已命名直接返回
        fake_stdin = mock.Mock()
        fake_stdin.isatty.return_value = False
        unnamed = dict(inst, name="")
        with mock.patch.object(service.sys, "stdin", fake_stdin):
            self.assertEqual(service.prompt_instance_name(d=self.d, inst=unnamed), unnamed)  # 非交互不阻塞
        fake_stdin.isatty.return_value = True
        with mock.patch.object(service.sys, "stdin", fake_stdin), \
                mock.patch("builtins.input", return_value="财务"):
            got = service.prompt_instance_name(d=self.d, inst=unnamed)
        self.assertEqual(got["name"], "财务")
        self.assertEqual(service.resolve_instance(d=self.d, key="财务")["instance_id"],
                         inst["instance_id"])


class EndpointsTest(unittest.TestCase):
    def setUp(self):
        self.d = fresh_env()
        self.old_base = config.BASE

    def tearDown(self):
        config.BASE = self.old_base
        cleanup(self.d)

    def test_initial_local_only_and_dynamic_base(self):
        eps = endpoints.list_all()
        self.assertEqual([e["key"] for e in eps], ["local"])
        base, token = endpoints.request_target()
        self.assertEqual((base, token), (config.BASE, ""))
        # 测试桩 set_base 改 config.BASE 后，本机端点动态跟随（回归守护）
        set_base("http://127.0.0.1:12345/v1")
        self.assertEqual(endpoints.request_target()[0], "http://127.0.0.1:12345/v1")
        set_base(self.old_base)

    def test_add_from_connect_direct_token(self):
        cs = ("llmbutler://connect?host=10.1.1.1&port=8090&token=tk1"
              "&host_id=h-1&host_name=mbp&instance_id=i-9&name=%E8%B4%A2%E5%8A%A1")
        ep = endpoints.add_from_connect(cs)
        self.assertEqual(ep["key"], "10.1.1.1:8090")
        self.assertEqual(ep["name"], "财务")
        self.assertEqual(ep["instance_id"], "i-9")
        self.assertEqual(config.BASE, "http://10.1.1.1:8090/v1")
        self.assertEqual(endpoints.current()["key"], ep["key"])
        p = endpoints._path()
        self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")
        # 落盘内容含令牌（本机私有文件），不含管理口令
        with open(p, encoding="utf-8") as f:
            self.assertIn("tk1", f.read())
        # 重复绑定同 host:port 覆盖更新
        ep2 = endpoints.add_from_connect(cs.replace("tk1", "tk2"), name="新名字")
        self.assertEqual(ep2["token"], "tk2")
        self.assertEqual(ep2["name"], "新名字")
        self.assertEqual(len(endpoints.list_all()), 2)

    def test_add_from_connect_rejects_request_mode_and_bad_format(self):
        for bad in ("llmbutler://connect?host=x&port=1&mode=request&code=c",
                    "http://example.com/x", "llmbutler://connect?host=x",
                    "llmbutler://connect?host=x&port=abc&token=t"):
            with self.assertRaises(ValueError):
                endpoints.add_from_connect(bad)

    def test_resolve_and_ambiguity(self):
        endpoints.add_from_connect("llmbutler://connect?host=10.1.1.1&port=8090&token=a&name=%E8%B4%A2%E5%8A%A1")
        self.assertEqual(endpoints.resolve("财务")["key"], "10.1.1.1:8090")
        self.assertEqual(endpoints.resolve("10.1.1.1:8090")["key"], "10.1.1.1:8090")
        self.assertIsNone(endpoints.resolve("不存在"))
        endpoints.add_from_connect("llmbutler://connect?host=10.1.1.2&port=8090&token=a&name=%E8%B4%A2%E5%8A%A1")
        with self.assertRaises(ValueError):
            endpoints.resolve("财务")

    def test_set_current_and_remove_falls_back_to_local(self):
        endpoints.add_from_connect("llmbutler://connect?host=10.1.1.1&port=8090&token=a&name=%E8%B4%A2%E5%8A%A1")
        endpoints.set_current("local")
        self.assertEqual(config.BASE, self.old_base)
        self.assertEqual(endpoints.current()["key"], "local")
        endpoints.set_current("10.1.1.1:8090")
        endpoints.remove("财务")
        self.assertEqual(endpoints.current()["key"], "local")
        self.assertEqual(config.BASE, self.old_base)
        with self.assertRaises(ValueError):
            endpoints.remove("local")

    def test_session_binding_records_and_warns_on_mismatch(self):
        endpoints.add_from_connect("llmbutler://connect?host=10.1.1.1&port=8090&token=a&name=%E8%B4%A2%E5%8A%A1")
        config.state["history"] = [{"role": "user", "content": "你好"}]
        store.save_session("t-ep")
        path = store.session_path("t-ep")
        from qwen4chat.store import _deobfuscate, _read_session_file
        d = _read_session_file(path)
        self.assertEqual(d.get("endpoint"), "10.1.1.1:8090")
        # 切回 local 后加载：提示绑定差异
        endpoints.set_current("local")
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            store.load_session("t-ep")
        self.assertIn("10.1.1.1:8090", buf.getvalue())
        # 同端点加载不提示
        endpoints.set_current("10.1.1.1:8090")
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            store.load_session("t-ep")
        self.assertNotIn("提示", buf.getvalue())


class ProtocolIdentityTest(unittest.TestCase):
    """协议身份块：/v1/status、/admin/status、/v1/me 携带 host/instance/protocol_version。"""

    def _httpd(self, gw):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                    lambda *a, **k: gateway.Handler(*a, gateway=gw, **k))
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def _gw(self, d, **kw):
        ident = {"host_id": "h-1", "host_name": "mbp", "instance_id": "i-9",
                 "name": "财务", "model": "qwen4-35b"}
        return gateway.Gateway("127.0.0.1", 0, "http://127.0.0.1:9",
                               token=kw.get("token", "dev"),
                               admin_token_hash=gateway._hash("adm"),
                               state_path=os.path.join(d, "t.json"),
                               log_path=os.path.join(d, "g.log"),
                               identity=kw.get("identity", ident))

    def test_me_and_status_carry_identity(self):
        d = fresh_env()
        try:
            gw = self._gw(d)
            base = self._httpd(gw)
            code, body = _get(base + "/v1/me", "dev")
            self.assertEqual(code, 200)
            self.assertEqual(body["role"], "device")
            self.assertEqual(body["instance_id"], "i-9")
            self.assertEqual(body["name"], "财务")
            self.assertEqual(body["protocol_version"], gateway.PROTOCOL_VERSION)
            code, body = _get(base + "/v1/status", "dev")
            self.assertEqual(code, 200)
            self.assertEqual((body["host_id"], body["host_name"]), ("h-1", "mbp"))
            self.assertIn("protocol_version", body)
        finally:
            cleanup(d)

    def test_pending_can_query_me_but_not_business(self):
        d = fresh_env()
        try:
            gw = self._gw(d)
            tid, code = gw.store.add("申请中", status="pending")
            base = self._httpd(gw)
            c, body = _get(base + "/v1/me", code)
            self.assertEqual(c, 200)
            self.assertEqual((body["role"], body["status"]), ("pending", "pending"))
            self.assertEqual(body["instance_id"], "i-9")
            c, _ = _get(base + "/v1/status", code)
            self.assertEqual(c, 403)   # pending 业务/状态面仍被拦截
        finally:
            cleanup(d)

    def test_admin_status_and_log_tags(self):
        d = fresh_env()
        try:
            gw = self._gw(d)
            base = self._httpd(gw)
            c, body = _get(base + "/admin/status", "adm")
            self.assertEqual(c, 200)
            self.assertEqual(body["instance_id"], "i-9")
            self.assertEqual(body["protocol_version"], gateway.PROTOCOL_VERSION)
            gw.logger.log("test_event")
            rec = json.loads(open(os.path.join(d, "g.log"), encoding="utf-8").readlines()[-1])
            self.assertEqual((rec["host_id"], rec["instance_id"]), ("h-1", "i-9"))
        finally:
            cleanup(d)

    def test_service_start_injects_identity(self):
        """起一个非默认实例的接入层，验证 env 注入的身份块端到端生效。"""
        from test_gateway import Upstream
        d = tempfile.mkdtemp(prefix="q4ident-")
        up = Upstream()
        try:
            _old_deployment(d, port=8090)
            i2 = service.add_instance(d=d, name="合同看图")
            inst = service.resolve_instance(d=d, key=i2["instance_id"])
            port = free_port()
            pm = mock.patch.object(gateway, "_host_memory",
                                   return_value={"total_gb": 32.0, "free_pct": 50.0})
            pm.start()
            self.addCleanup(pm.stop)
            # /health 转发上游：先把实例 upstream 指向 mock 服务再启动
            cfg, acc = service.ensure_config(d=d, inst=inst)
            cfg["upstream"] = up.url
            service._save_json(service._config_path(d, inst), cfg)
            try:
                info = service.start_gateway(d=d, mode="local", port=port, inst=inst)
                acc = info["access"]
                c, body = _get(f"http://127.0.0.1:{port}/v1/status", acc["device_token"])
                self.assertEqual(c, 200)
                self.assertEqual(body["instance_id"], i2["instance_id"])
                self.assertEqual(body["name"], "合同看图")
                host = service.ensure_host(d)
                self.assertEqual(body["host_id"], host["host_id"])
                self.assertEqual(body["protocol_version"], gateway.PROTOCOL_VERSION)
                c, me = _get(f"http://127.0.0.1:{port}/v1/me", acc["device_token"])
                self.assertEqual(c, 200)
                self.assertEqual(me["role"], "device")
            finally:
                service.stop_gateway(d=d)
        finally:
            up.close()
            cleanup(d)


if __name__ == "__main__":
    unittest.main()
