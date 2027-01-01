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


def _config_path(d):
    return os.path.join(d, CONFIG_NAME)


def _access_path(d):
    return os.path.join(d, ACCESS_NAME)


def _pid_path(d):
    return os.path.join(d, PID_NAME)


def _qr_path(d):
    return os.path.join(d, QR_NAME)


def read_access(d=None):
    """读取仅本机可读的访问信息；文件损坏返回空字典。"""
    d = state_dir(d)
    out = {}
    try:
        with open(_access_path(d), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except OSError:
        return {}
    return out


def connect_string(host, port, token):
    return "llmbutler://connect?host={}&port={}&token={}".format(
        urllib.parse.quote(str(host), safe=""), int(port),
        urllib.parse.quote(str(token), safe=""))


def ensure_config(d=None, mode=None, port=None, reload_network=True):
    """首次启动自动生成配置、设备令牌与管理口令；以后复用，不覆盖已绑定设备。

    返回 (config, access)：config 仅存摘要，access 含本机明文凭证（0600）。
    """
    d = state_dir(d)
    os.makedirs(d, exist_ok=True)
    cfg = _load_json(_config_path(d))
    access = read_access(d)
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

    host, net_mode, net_note = detect_network(mode or cfg.get("mode") or "auto")
    target_port = int(port or cfg.get("port") or DEFAULT_PORT)
    if (cfg.get("host") != host or cfg.get("port") != target_port or
            cfg.get("mode") != net_mode):
        if reload_network or not cfg.get("host"):
            cfg["host"], cfg["port"], cfg["mode"] = host, target_port, net_mode
            changed = True

    cfg["upstream"] = cfg.get("upstream") or DEFAULT_UPSTREAM
    cfg["updated"] = now
    if changed:
        _save_json(_config_path(d), cfg)

    conn = connect_string(cfg["host"], cfg["port"], access["device_token"])
    qr_file = _qr_path(d)
    if changed or not os.path.isfile(qr_file):
        qr.write_png(conn, qr_file)
    admin_url = f"http://127.0.0.1:{cfg['port']}/admin"
    access.update({
        "connect": conn, "qr": qr_file, "admin_url": admin_url,
        "host": cfg["host"], "port": str(cfg["port"]), "mode": cfg["mode"],
        "network_note": net_note,
    })
    _save_private(_access_path(d),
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


def start_gateway(d=None, mode=None, port=None):
    """启动接入层（由 butler-srv-start 调用）；默认同时提供回环管理监听。"""
    d = state_dir(d)
    cfg, access = ensure_config(d, mode=mode, port=port)
    p = int(cfg["port"])
    if gateway_running(p, access["admin_token"]):
        return {"already_running": True, "pid": _read_pid(d), "config": cfg, "access": access}

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    entry = os.path.join(root, "scripts", "qwen4-gateway.py")
    log_file = os.path.join(d, LOG_NAME)
    env = _daemon_env()
    env.update({
        "QWEN4_GATEWAY_HOST": cfg["host"],
        "QWEN4_GATEWAY_PORT": str(p),
        "QWEN4_GATEWAY_UPSTREAM": cfg["upstream"],
        "QWEN4_GATEWAY_TOKEN": access["device_token"],
        "QWEN4_GATEWAY_ADMIN": access["admin_token"],
        "QWEN4_GATEWAY_STATE": os.path.join(d, TOKENS_NAME),
        "QWEN4_GATEWAY_LOG": log_file,
    })
    with open(os.devnull, "rb") as devnull, open(log_file, "ab") as log:
        proc = subprocess.Popen([sys.executable, entry, "serve"], env=env,
                                stdin=devnull, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)
    _PROCS[proc.pid] = proc
    gateway._atomic_write(_pid_path(d), str(proc.pid).encode("ascii"))
    for _ in range(40):
        if proc.poll() is not None:
            raise ServiceError("接入层启动失败，请查看日志：" + log_file)
        if gateway_running(p, access["admin_token"]):
            return {"already_running": False, "pid": proc.pid, "config": cfg, "access": access}
        time.sleep(0.15)
    raise ServiceError("接入层启动超时，请查看日志：" + log_file)


def _read_pid(d):
    try:
        with open(_pid_path(d), encoding="ascii") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def stop_gateway(d=None):
    d = state_dir(d)
    pid = _read_pid(d)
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
        os.remove(_pid_path(d))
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


def status(details=False, d=None):
    """中文结论第一层；details=True 时追加技术指标。"""
    d = state_dir(d)
    cfg = _load_json(_config_path(d))
    access = read_access(d)
    port = int(cfg.get("port") or DEFAULT_PORT)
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
                                 os.path.join(d, LOG_NAME),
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


def _need_running_api(d):
    cfg, access = ensure_config(d)
    port = int(cfg["port"])
    if not gateway_running(port, access.get("admin_token")):
        raise ServiceError("接入层未运行；请先运行 butler-srv-start")
    return cfg, access, port


def connect_info(d=None, new_device=None, request=False, label=None,
                 pending=False, approve=None, reject=None):
    """输出扫码连接串，或生成待批准申请码、查看/审批待批准设备。"""
    d = state_dir(d)
    cfg, access = ensure_config(d)
    if pending:
        _, _, port = _need_running_api(d)
        res = _api(port, "/admin/requests", access["admin_token"])
        return {"pending": res.get("items", [])}
    if approve or reject:
        _, _, port = _need_running_api(d)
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
        _, _, port = _need_running_api(d)
        res = _api(port, "/admin/requests", access["admin_token"],
                   {"label": str(label or "待批准设备")[:60]})
        conn = res["connect"]
        path = os.path.join(d, REQUEST_QR_NAME)
        qr.write_png(conn, path)
        return {"connect": conn, "qr": path, "id": res["id"],
                "mode": "request", "request": True}
    if new_device:
        _, _, port = _need_running_api(d)
        res = _api(port, "/admin/users", access["admin_token"],
                   {"label": str(new_device)[:60]})
        conn = res.get("connect") or connect_string(cfg["host"], cfg["port"], res["token"])
        qr.write_png(conn, _qr_path(d))
        return {"connect": conn, "qr": _qr_path(d), "label": new_device,
                "token": res["token"], "new_device": True}
    return {"connect": access["connect"], "qr": access["qr"],
            "host": cfg["host"], "port": int(cfg["port"]),
            "mode": cfg.get("mode", ""), "new_device": False}


def admin_url(d=None):
    cfg, _ = ensure_config(d)
    return f"http://127.0.0.1:{cfg['port']}/admin"


def open_admin(d=None):
    url = admin_url(d)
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
