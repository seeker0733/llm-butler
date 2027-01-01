"""多端点注册表（P2-0）：本机直连 + 远端接入层实例。

endpoints.json（CHAT_DIR 下，0600）登记远端实例的连接信息（含设备令牌，不含管理口令）；
本机直连端点固定 key="local"，BASE 取 QWEN4_URL 或 127.0.0.1:8080（免令牌，原子守则）。
切换端点即切换真实实例（/model 唯一切换入口），并同步 config.BASE。
"""
import json
import os
import urllib.parse

from . import config

ENDPOINTS_NAME = "endpoints.json"


def _path():
    # 动态读 config.CHAT_DIR：测试会在导入后重定向会话目录
    return os.path.join(config.CHAT_DIR, ENDPOINTS_NAME)


def local_endpoint():
    # 规范地址用导入期 DEFAULT_BASE：保证「切回 local」能真正回到本机默认地址；
    # 请求地址的动态跟随见 request_target()（测试重定向依赖）。
    return {"key": "local", "host_id": "", "host_name": "本机",
            "instance_id": "", "name": "本机", "base": config.DEFAULT_BASE, "token": ""}


def _load():
    try:
        with open(_path(), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("endpoints"), list) and d["endpoints"]:
            if not any(e.get("key") == "local" for e in d["endpoints"]):
                d["endpoints"].insert(0, local_endpoint())
            d.setdefault("current", "local")
            return d
    except Exception:
        pass
    return {"version": 1, "current": "local", "endpoints": [local_endpoint()]}


def _atomic_private(path, data):
    """原子写入且创建即 0600（与 store._write_private 同口径，避免循环导入）。"""
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _save(data):
    _atomic_private(_path(), json.dumps(data, ensure_ascii=False).encode("utf-8"))


def _apply_base(ep):
    config.BASE = ep["base"]


def list_all():
    return _load()["endpoints"]


def display(ep):
    name = ep.get("name") or ep["key"]
    host = ep.get("host_name") or ""
    return f"{name}（{host}）" if host and host != name else name


def brief():
    return "、".join(display(e) for e in list_all())


def resolve(key):
    """按 key / 用途名 / instance_id / 主机名解析端点；找不到返回 None，歧义抛 ValueError。"""
    key = (key or "").strip()
    if not key:
        return None
    eps = list_all()
    for e in eps:
        if e["key"] == key:
            return e
    hits = [e for e in eps if e.get("name") == key or e.get("instance_id") == key
            or (e.get("host_name") and e["host_name"] == key)]
    if len(hits) > 1:
        raise ValueError(f"「{key}」匹配到多个端点：{brief()}")
    return hits[0] if hits else None


def current():
    data = _load()
    key = data.get("current") or "local"
    for e in data["endpoints"]:
        if e["key"] == key:
            return e
    return data["endpoints"][0]


def current_key():
    return current()["key"]


def request_target():
    """返回 (base, token)：client.stream 每次请求时取，避免导入期固化 BASE。

    本机端点强制跟随 config.BASE（防持久化文件里的旧地址；测试重定向也依赖此动态）。
    """
    ep = current()
    if ep["key"] == "local":
        return config.BASE, ""
    return ep["base"], ep.get("token") or ""


def set_current(key):
    """切换当前端点（即切换真实实例）并持久化；返回端点记录。"""
    ep = resolve(key)
    if ep is None:
        raise ValueError(f"没有找到端点「{key}」；可用：{brief()}")
    data = _load()
    data["current"] = ep["key"]
    _save(data)
    _apply_base(ep)
    return ep


def apply_current():
    """启动时同步：把持久化的 current 端点应用到 config.BASE。"""
    ep = current()
    _apply_base(ep)
    return ep


def add_from_connect(connect_str, name=None):
    """解析 llmbutler://connect 直签连接串并登记远端实例，同时设为当前；返回端点记录。

    申请码模式（mode=request）没有令牌，CLI 请在主机侧用 butler-srv-connect --new-device 签发。
    """
    s = (connect_str or "").strip()
    u = urllib.parse.urlparse(s)
    q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query or "").items()}
    if u.scheme != "llmbutler" or not q.get("host") or not q.get("token"):
        raise ValueError("连接串格式不对：应为 llmbutler://connect?host=...&port=...&token=...")
    if q.get("mode") == "request":
        raise ValueError("这是申请码连接串（无令牌）：请改用 butler-srv-connect 直签连接串（--new-device 生成）")
    host, port, token = q["host"], q.get("port", "8080"), q["token"]
    try:
        port = str(int(port))
    except ValueError:
        raise ValueError(f"端口不是数字：{port}")
    base = f"http://{host}:{port}/v1"
    key = f"{host}:{port}"
    data = _load()
    ep = next((e for e in data["endpoints"] if e["key"] == key), None)
    if ep is None:
        ep = {"key": key, "base": base}
        data["endpoints"].append(ep)
    ep.update({"host": host, "port": port, "token": token})
    for f in ("host_id", "host_name", "instance_id", "name"):
        if q.get(f):
            ep[f] = q[f]
    if name:
        ep["name"] = name[:40]
    if not ep.get("name"):
        ep["name"] = key
    data["current"] = ep["key"]
    _save(data)
    _apply_base(ep)
    return ep


def remove(key):
    """移除远端端点记录（本机端点不可移除）；移除的是当前端点时回到 local。"""
    ep = resolve(key)
    if ep is None:
        raise ValueError(f"没有找到端点「{key}」；可用：{brief()}")
    if ep["key"] == "local":
        raise ValueError("本机端点不可移除")
    data = _load()
    data["endpoints"] = [e for e in data["endpoints"] if e["key"] != ep["key"]]
    if data.get("current") == ep["key"]:
        data["current"] = "local"
    _save(data)
    if data["current"] == "local":
        _apply_base(local_endpoint())
    return ep
