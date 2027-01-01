"""产品化服务端：一条命令起停私有服务，自动生成配置、凭证、连接串与绑定二维码。

面向最终用户的命令是 butler-srv-start / stop / status / connect / admin；
所有大写环境变量、令牌摘要、监听地址等技术细节由此模块内部处理。
"""
import ipaddress
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from qwen4chat import gateway, qr

DEFAULT_STATE_DIR = "~/.qwen4-chats"
CONFIG_NAME = "gateway.json"
ACCESS_NAME = "gateway-access.txt"
QR_NAME = "connect.png"
REQUEST_QR_NAME = "request.png"
PID_NAME = "gateway.pid"
LOG_NAME = "gateway.log"
TOKENS_NAME = "gateway-tokens.json"
HOST_NAME = "host.json"
SERVERS_NAME = "servers.json"
INSTANCES_SUBDIR = "instances"
MODEL_LOG_NAME = "qwen4.log"
MODEL_CACHE_NAME = "qwen4-cache"
DEFAULT_PORT = 8090
DEFAULT_UPSTREAM = "http://127.0.0.1:8080"
_PROCS = {}   # 保留子进程对象以便回收，避免 ResourceWarning


class ServiceError(Exception):
    """用户可直接理解的服务端错误。"""


def state_dir(path=None):
    return os.path.expanduser(path or os.environ.get("BUTLER_STATE_DIR") or DEFAULT_STATE_DIR)


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_json(path, data):
    gateway._atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _save_private(path, text):
    gateway._atomic_write(path, text.encode("utf-8"))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _tailscale_ip():
    exe = shutil.which("tailscale")
    if not exe:
        return None
    try:
        out = subprocess.check_output([exe, "ip", "-4"], timeout=2,
                                      stderr=subprocess.DEVNULL).decode("utf-8", "replace")
        for line in out.splitlines():
            ip = line.strip()
            try:
                ipaddress.IPv4Address(ip)
                return ip
            except ValueError:
                continue
    except Exception:
        return None
    return None


def _lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        ipaddress.IPv4Address(ip)
        return ip
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def detect_network(mode="auto"):
    """决定监听地址：默认优先 Tailscale 私有网络，不可用时退回仅本机；不默认公网暴露。"""
    mode = (mode or "auto").strip().lower()
    if mode in ("local", "loopback", "127.0.0.1"):
        return "127.0.0.1", "local", "仅本机"
    if mode == "tailscale":
        ip = _tailscale_ip()
        if not ip:
            raise ServiceError("未检测到 Tailscale 私有网络地址；可直接运行 butler-srv-start 使用默认模式")
        return ip, "tailscale", "Tailscale 私有网络"
    if mode == "lan":
        return _lan_ip(), "lan", "局域网"
    ip = _tailscale_ip()
    if ip:
        return ip, "tailscale", "Tailscale 私有网络"
    return "127.0.0.1", "local", "仅本机"


def _config_path(d, inst=None):
    return os.path.join(_instance_dir(d, inst), CONFIG_NAME)


def _access_path(d, inst=None):
    return os.path.join(_instance_dir(d, inst), ACCESS_NAME)


def _pid_path(d, inst=None):
    return os.path.join(_instance_dir(d, inst), PID_NAME)


def _qr_path(d, inst=None):
    return os.path.join(_instance_dir(d, inst), QR_NAME)


def read_access(d=None, inst=None):
    """读取仅本机可读的访问信息；文件损坏返回空字典。"""
    d = state_dir(d)
    out = {}
    try:
        with open(_access_path(d, inst), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except OSError:
        return {}
    return out


# ---------- 主机与实例（P2-0 多实例） ----------

def _instance_dir(d, inst=None):
    """inst 为 None 或 dir 为空 → 根目录（兼容现有默认实例）；否则 instances/<dir>。"""
    sub = str((inst or {}).get("dir") or "")
    return d if not sub else os.path.join(d, sub)


def _host_path(d):
    return os.path.join(state_dir(d), HOST_NAME)


def _servers_path(d):
    return os.path.join(state_dir(d), SERVERS_NAME)


def _new_id(prefix):
    return prefix + "-" + secrets.token_hex(4)


def ensure_host(d=None):
    """主机级稳定身份：host_id 永不改变，host_name 可改。"""
    d = state_dir(d)
    os.makedirs(d, exist_ok=True)
    h = _load_json(_host_path(d))
    if not h.get("host_id"):
        h = {"host_id": _new_id("h"), "host_name": socket.gethostname() or "本机主机"}
        _save_json(_host_path(d), h)
    return h


def set_host_name(name, d=None):
    h = ensure_host(d)
    h["host_name"] = str(name or h["host_name"])[:60]
    _save_json(_host_path(d), h)
    return h


def ensure_servers(d=None):
    """实例清单；兼容旧部署：已有 gateway.json 时生成默认实例记录（dir=""，零迁移）。"""
    d = state_dir(d)
    data = _load_json(_servers_path(d))
    instances = data.get("instances")
    if isinstance(instances, list) and instances:
        return data
    legacy = _load_json(_config_path(d))
    first = {
        "instance_id": _new_id("i"),
        "name": "",
        "model": "",
        "dir": "",   # 空 = 根目录：沿用现有 gateway.json / access.txt / 令牌，已绑定设备不失效
        "model_port": int((legacy.get("upstream") or DEFAULT_UPSTREAM).rsplit(":", 1)[-1]) if legacy else 8080,
        "gateway_port": int(legacy.get("port") or DEFAULT_PORT) if legacy else DEFAULT_PORT,
        "vision": False,
    }
    data = {"version": 1, "instances": [first]}
    _save_json(_servers_path(d), data)
    return data


def list_instances(d=None):
    return ensure_servers(d)["instances"]


def save_instances(instances, d=None):
    _save_json(_servers_path(d), {"version": 1, "instances": instances})


def resolve_instance(d=None, key=None):
    """按用途名或 instance_id 解析；key 为空返回默认实例（dir="" 优先）。"""
    instances = list_instances(d)
    if not key:
        for it in instances:
            if not it.get("dir"):
                return it
        return instances[0]
    key = str(key).strip()
    hits = [it for it in instances
            if it.get("instance_id") == key or (it.get("name") and it["name"] == key)]
    if not hits:
        raise ServiceError(f"没有找到实例「{key}」；可用：{instance_brief(d)}")
    if len(hits) > 1:
        raise ServiceError(f"「{key}」匹配到多个实例，请用 instance_id 区分："
                           + "、".join(it["instance_id"] for it in hits))
    return hits[0]


def instance_brief(d=None):
    return "、".join(f"{it.get('name') or '默认实例'}({it['instance_id']})"
                     for it in list_instances(d))


def instance_display(inst):
    return inst.get("name") or "默认实例（未命名）"


def set_instance_name(key, name, d=None):
    d = state_dir(d)
    instances = list_instances(d)
    target = resolve_instance(d, key)
    # resolve_instance 每次重新加载 JSON，须修改本次加载的列表项再保存
    inst = next(it for it in instances if it["instance_id"] == target["instance_id"])
    inst["name"] = str(name or "")[:40]
    save_instances(instances, d)
    return inst


def add_instance(d=None, name="", model="", vision=False, model_port=None, gateway_port=None):
    """新增实例：自动分配空闲端口与隔离状态目录 instances/<id>。"""
    instances = list_instances(d)
    used_gp = {int(it.get("gateway_port") or 0) for it in instances}
    used_mp = {int(it.get("model_port") or 0) for it in instances}
    gp = int(gateway_port or 0)
    while gp < 1024 or gp in used_gp:
        gp = max(used_gp | {DEFAULT_PORT}) + 1
    mp = int(model_port or 0)
    while mp < 1024 or mp in used_mp:
        mp = max(used_mp | {8080}) + 1
    inst = {
        "instance_id": _new_id("i"),
        "name": str(name or "")[:40],
        "model": str(model or ""),
        "dir": os.path.join(INSTANCES_SUBDIR, ""),
        "model_port": mp,
        "gateway_port": gp,
        "vision": bool(vision),
    }
    inst["dir"] = INSTANCES_SUBDIR + "/" + inst["instance_id"]
    instances.append(inst)
    save_instances(instances, d)
    return inst


def prompt_instance_name(d=None, inst=None):
    """命名引导（按状态判定）：实例尚无用途名时交互询问一次；非交互不阻塞。"""
    if inst.get("name"):
        return inst
    try:
        if not sys.stdin.isatty():
            return inst
    except (OSError, ValueError):
        return inst
    try:
        raw = input(f"给实例 {inst['instance_id']} 起个用途名（如：财务、合同看图；回车跳过）：").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return inst
    if raw:
        return set_instance_name(inst["instance_id"], raw, d)
    return inst


def connect_string(host, port, token):
    return "llmbutler://connect?host={}&port={}&token={}".format(
        urllib.parse.quote(str(host), safe=""), int(port),
        urllib.parse.quote(str(token), safe=""))


def ensure_config(d=None, mode=None, port=None, reload_network=True, inst=None):
    """首次启动自动生成配置、设备令牌与管理口令；以后复用，不覆盖已绑定设备。

    返回 (config, access)：config 仅存摘要，access 含本机明文凭证（0600）。
    inst 为实例记录（P2-0 多实例）；None 视为默认实例（dir=""，兼容旧部署）。
    """
    d = state_dir(d)
    inst = inst or {}
    idir = _instance_dir(d, inst)
    os.makedirs(idir, exist_ok=True)
    cfg = _load_json(_config_path(d, inst))
    access = read_access(d, inst)
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    changed = False

    if not cfg.get("version") or not cfg.get("device_token_hash"):
        device_token = secrets.token_urlsafe(24)
        admin_token = secrets.token_urlsafe(24)
        cfg = {
            "version": 1,
            "created": now,
            "device_token_hash": gateway._hash(device_token),
            "admin_token_hash": gateway._hash(admin_token),
        }
        access = {"device_token": device_token, "admin_token": admin_token}
        changed = True
    elif not access.get("device_token") or not access.get("admin_token"):
        raise ServiceError("访问信息文件缺失，无法恢复原有凭证；请重新初始化或联系部署者")

    default_upstream = f"http://127.0.0.1:{int(inst.get('model_port') or 8080)}"
    host, net_mode, net_note = detect_network(mode or cfg.get("mode") or "auto")
    target_port = int(port or cfg.get("port") or inst.get("gateway_port") or DEFAULT_PORT)
    if (cfg.get("host") != host or cfg.get("port") != target_port or
            cfg.get("mode") != net_mode):
        if reload_network or not cfg.get("host"):
            cfg["host"], cfg["port"], cfg["mode"] = host, target_port, net_mode
            changed = True

    cfg["upstream"] = cfg.get("upstream") or default_upstream
    cfg["updated"] = now
    if changed:
        _save_json(_config_path(d, inst), cfg)

    conn = connect_string(cfg["host"], cfg["port"], access["device_token"])
    qr_file = _qr_path(d, inst)
    if changed or not os.path.isfile(qr_file):
        qr.write_png(conn, qr_file)
    admin_url = f"http://127.0.0.1:{cfg['port']}/admin"
    access.update({
        "connect": conn, "qr": qr_file, "admin_url": admin_url,
        "host": cfg["host"], "port": str(cfg["port"]), "mode": cfg["mode"],
        "network_note": net_note,
    })
    _save_private(_access_path(d, inst),
                  "# llm-butler 私有服务访问信息（仅本机可读，请勿外传）\n"
                  f"connect={conn}\n"
                  f"device_token={access['device_token']}\n"
                  f"admin_token={access['admin_token']}\n"
                  f"admin_url={admin_url}\n"
                  f"qr={qr_file}\n"
                  f"host={cfg['host']}\n"
                  f"port={cfg['port']}\n"
                  f"mode={cfg['mode']}\n")
    return cfg, access


def _loopback_url(port):
    return f"http://127.0.0.1:{int(port)}"


def gateway_running(port, token=None):
    headers = {"Authorization": "Bearer " + token} if token else {}
    try:
        req = urllib.request.Request(_loopback_url(port) + "/health", headers=headers)
        with urllib.request.urlopen(req, timeout=1.0) as r:
            return r.status == 200
    except Exception:
        return False


def _daemon_env():
    """剥离调用方会话注入的沙箱/钩子进程变量，保证常驻服务独立运行。"""
    drop_prefixes = ("CODEBUDDY_", "SANDBOX_", "TOYBOX_")
    drop_keys = {"PYTHONPATH", "PLAYWRIGHT_MCP_NO_SANDBOX"}
    return {k: v for k, v in os.environ.items()
            if not k.startswith(drop_prefixes) and k not in drop_keys}


def start_gateway(d=None, mode=None, port=None, inst=None):
    """启动接入层（由 butler-srv-start 调用）；默认同时提供回环管理监听。"""
    d = state_dir(d)
    inst = inst or {}
    cfg, access = ensure_config(d, mode=mode, port=port, inst=inst)
    p = int(cfg["port"])
    if gateway_running(p, access["admin_token"]):
        return {"already_running": True, "pid": _read_pid(d, inst), "config": cfg, "access": access}

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    entry = os.path.join(root, "scripts", "qwen4-gateway.py")
    idir = _instance_dir(d, inst)
    log_file = os.path.join(idir, LOG_NAME)
    env = _daemon_env()
    host = ensure_host(d)
    env.update({
        "QWEN4_GATEWAY_HOST": cfg["host"],
        "QWEN4_GATEWAY_PORT": str(p),
        "QWEN4_GATEWAY_UPSTREAM": cfg["upstream"],
        "QWEN4_GATEWAY_TOKEN": access["device_token"],
        "QWEN4_GATEWAY_ADMIN": access["admin_token"],
        "QWEN4_GATEWAY_STATE": os.path.join(idir, TOKENS_NAME),
        "QWEN4_GATEWAY_LOG": log_file,
        # 身份块：随 /v1/status、/v1/me、/admin/status 返回，并写进 L0 日志
        "QWEN4_GATEWAY_HOST_ID": host.get("host_id", ""),
        "QWEN4_GATEWAY_HOST_NAME": host.get("host_name", ""),
        "QWEN4_GATEWAY_INSTANCE_ID": str(inst.get("instance_id") or ""),
        "QWEN4_GATEWAY_INSTANCE_NAME": str(inst.get("name") or ""),
        "QWEN4_GATEWAY_MODEL": str(inst.get("model") or ""),
    })
    with open(os.devnull, "rb") as devnull, open(log_file, "ab") as log:
        proc = subprocess.Popen([sys.executable, entry, "serve"], env=env,
                                stdin=devnull, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)
    _PROCS[proc.pid] = proc
    gateway._atomic_write(_pid_path(d, inst), str(proc.pid).encode("ascii"))
    for _ in range(40):
        if proc.poll() is not None:
            raise ServiceError("接入层启动失败，请查看日志：" + log_file)
        if gateway_running(p, access["admin_token"]):
            return {"already_running": False, "pid": proc.pid, "config": cfg, "access": access}
        time.sleep(0.15)
    raise ServiceError("接入层启动超时，请查看日志：" + log_file)


def _read_pid(d, inst=None):
    try:
        with open(_pid_path(d, inst), encoding="ascii") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def stop_gateway(d=None, inst=None):
    d = state_dir(d)
    pid = _read_pid(d, inst)
    stopped = False
    if pid:
        try:
            import signal
            os.kill(pid, signal.SIGTERM)
            for _ in range(20):
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)
            stopped = True
        except OSError:
            pass
    proc = _PROCS.pop(pid, None)
    if proc is not None:
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
    try:
        os.remove(_pid_path(d, inst))
    except OSError:
        pass
    return {"stopped": stopped, "pid": pid}


def _api(port, path, token, data=None):
    body = json.dumps(data).encode("utf-8") if data is not None else None
    headers = {"Authorization": "Bearer " + token}
    if body:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(_loopback_url(port) + path, data=body, headers=headers,
                                 method="POST" if body else "GET")
    with urllib.request.urlopen(req, timeout=3) as r:
        return json.load(r)


def status(details=False, d=None, inst=None):
    """中文结论第一层；details=True 时追加技术指标。inst 指定实例（P2-0）。"""
    d = state_dir(d)
    inst = inst or {}
    idir = _instance_dir(d, inst)
    cfg = _load_json(_config_path(d, inst))
    access = read_access(d, inst)
    port = int(cfg.get("port") or inst.get("gateway_port") or DEFAULT_PORT)
    st = None
    gw_up = gateway_running(port, access.get("admin_token") or access.get("device_token"))
    if gw_up:
        for tok in (access.get("admin_token"), access.get("device_token")):
            if tok:
                try:
                    st = _api(port, "/v1/status", tok)
                    break
                except Exception:
                    continue
    if st is None:
        m = gateway.ActiveManager()
        st = gateway.host_status(cfg.get("upstream") or DEFAULT_UPSTREAM, m,
                                 os.path.join(idir, LOG_NAME),
                                 os.path.expanduser("~/tools/qwen4-cache"))
    if not gw_up:
        st["summary"] = ["接入层未运行（运行 butler-srv-start 启动）"] + list(st["summary"])

    lines = list(st["summary"])
    if details:
        det = st.get("details") or {}
        lines.append("")
        lines.append("技术指标")
        for label, key, suffix in (
            ("模型", "model", ""), ("上游", "upstream", ""),
            ("视觉", "vision", ""), ("上下文", "context", " tokens"),
            ("槽位", "slots", ""), ("生成速度", "tokens_per_sec", " t/s"),
            ("缓存", "cache_gb", " GB"),
        ):
            val = det.get(key)
            if val is None:
                continue
            if key == "vision":
                val = "已启用" if val else "未启用"
            lines.append(f"  {label}：{val}{suffix}")
        if det.get("active") is not None or det.get("queued") is not None:
            lines.append(f"  占用/排队：{det.get('active', 0)} / {det.get('queued', 0)}")
        mem = det.get("memory")
        if mem:
            lines.append(f"  内存：共 {mem.get('total_gb')} GB，可用 {mem.get('free_pct')}%")
        lines.append(f"  接入地址：{cfg.get('host', '-')}:{port}（{cfg.get('mode', '-')}）")
    else:
        lines.append("查看详情：butler-srv-status --details")
    return {"summary": lines, "details": st.get("details") or {}, "gateway_running": gw_up}


def status_all(details=False, d=None, name=None):
    """多实例总览：每个实例一行中文结论；--name 时展开单实例（兼容旧格式）。"""
    d = state_dir(d)
    if name:
        inst = resolve_instance(d, name)
        out = status(details=details, d=d, inst=inst)
        out["instance"] = instance_display(inst)
        out["instance_id"] = inst["instance_id"]
        return out
    rows = []
    ok = 0
    for inst in list_instances(d):
        try:
            st = status(details=False, d=d, inst=inst)
            first = st["summary"][0] if st["summary"] else "未知"
            if st["gateway_running"] and "未就绪" not in first and "未运行" not in first:
                ok += 1
                mark = "一切正常" if "一切正常" in first else first
            else:
                mark = first
        except ServiceError as e:
            mark = str(e)
        rows.append(f"{instance_display(inst)}（{inst['instance_id']}）：{mark}")
    host = ensure_host(d)
    total = len(rows)
    head = f"主机 {host.get('host_name')}（{host.get('host_id')}）：{total} 个实例，{ok} 个就绪"
    lines = [head] + [f"  · {r}" for r in rows]
    if total == 1:
        lines.append("查看详情：butler-srv-status --name <实例> --details")
    return {"summary": lines, "details": {}, "gateway_running": ok > 0, "instances": rows}


def _need_running_api(d, inst=None):
    cfg, access = ensure_config(d, inst=inst)
    port = int(cfg["port"])
    if not gateway_running(port, access.get("admin_token")):
        raise ServiceError("接入层未运行；请先运行 butler-srv-start")
    return cfg, access, port


def connect_info(d=None, new_device=None, request=False, label=None,
                 pending=False, approve=None, reject=None, inst=None):
    """输出扫码连接串，或生成待批准申请码、查看/审批待批准设备。"""
    d = state_dir(d)
    cfg, access = ensure_config(d, inst=inst)
    if pending:
        _, _, port = _need_running_api(d, inst)
        res = _api(port, "/admin/requests", access["admin_token"])
        return {"pending": res.get("items", [])}
    if approve or reject:
        _, _, port = _need_running_api(d, inst)
        tid = approve or reject
        action = "approve" if approve else "reject"
        try:
            res = _api(port, f"/admin/requests/{tid}/{action}", access["admin_token"], {})
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            res = {}
        return {"ok": bool(res.get("ok")), "action": action, "id": tid}
    if request:
        _, _, port = _need_running_api(d, inst)
        res = _api(port, "/admin/requests", access["admin_token"],
                   {"label": str(label or "待批准设备")[:60]})
        conn = res["connect"]
        qr_name = REQUEST_QR_NAME if not (inst and inst.get("dir")) else \
            "request-" + str(inst.get("name") or inst["instance_id"]) + ".png"
        path = os.path.join(_instance_dir(d, inst), qr_name)
        qr.write_png(conn, path)
        return {"connect": conn, "qr": path, "id": res["id"],
                "mode": "request", "request": True}
    if new_device:
        _, _, port = _need_running_api(d, inst)
        res = _api(port, "/admin/users", access["admin_token"],
                   {"label": str(new_device)[:60]})
        conn = res.get("connect") or connect_string(cfg["host"], cfg["port"], res["token"])
        qr.write_png(conn, _qr_path(d, inst))
        return {"connect": conn, "qr": _qr_path(d, inst), "label": new_device,
                "token": res["token"], "new_device": True}
    return {"connect": access["connect"], "qr": access["qr"],
            "host": cfg["host"], "port": int(cfg["port"]),
            "mode": cfg.get("mode", ""), "new_device": False}


def admin_url(d=None, inst=None):
    cfg, _ = ensure_config(d, inst=inst)
    return f"http://127.0.0.1:{cfg['port']}/admin"


def open_admin(d=None, inst=None):
    url = admin_url(d, inst)
    opener = "open" if sys.platform == "darwin" else shutil.which("xdg-open")
    opened = False
    if opener:
        try:
            subprocess.Popen([opener, url], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            opened = True
        except OSError:
            pass
    return {"url": url, "opened": opened}


# ---------- 模型进程编排（P2-0 多实例） ----------

def start_model(d=None, inst=None, vision=None):
    """启动实例对应的模型进程（qwen4-start.sh）。

    默认实例（dir=""）不注入任何环境变量，与现有行为逐字节一致；
    其他实例按记录注入 QWEN4_MODEL/PORT/LOG/PIDFILE/CACHE_DIR/ALIAS。
    """
    inst = inst or resolve_instance(d)
    args = []
    env = None
    use_vision = inst.get("vision") if vision is None else bool(vision)
    if not inst.get("dir"):
        args = ["--vision"] if use_vision else []
    else:
        d = state_dir(d)
        idir = _instance_dir(d, inst)
        os.makedirs(idir, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("QWEN4_")}
        if inst.get("model"):
            env["QWEN4_MODEL"] = inst["model"]
        env["QWEN4_PORT"] = str(inst.get("model_port") or 8080)
        env["QWEN4_LOG"] = os.path.join(idir, MODEL_LOG_NAME)
        env["QWEN4_PIDFILE"] = os.path.join(idir, "qwen4.pid")
        env["QWEN4_CMDFILE"] = os.path.join(idir, "qwen4.cmd")
        env["QWEN4_CACHE_DIR"] = os.path.join(idir, MODEL_CACHE_NAME)
        env["QWEN4_ALIAS"] = inst.get("name") or inst["instance_id"]
        if use_vision:
            args = ["--vision"]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return subprocess.call([os.path.join(root, "scripts", "qwen4-start.sh")] + args, env=env)


def stop_model(d=None, inst=None):
    """停止实例对应模型进程；默认实例沿用现有 qwen4-stop.sh 行为。"""
    inst = inst or {}
    env = None
    if inst.get("dir"):
        d = state_dir(d)
        idir = _instance_dir(d, inst)
        env = {k: v for k, v in os.environ.items() if not k.startswith("QWEN4_")}
        env["QWEN4_PIDFILE"] = os.path.join(idir, "qwen4.pid")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return subprocess.call([os.path.join(root, "scripts", "qwen4-stop.sh")], env=env)


def open_image(path):
    opener = "open" if sys.platform == "darwin" else shutil.which("xdg-open")
    if opener:
        try:
            subprocess.Popen([opener, path], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return True
        except OSError:
            pass
    return False
