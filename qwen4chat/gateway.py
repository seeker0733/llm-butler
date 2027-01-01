"""轻量私有接入层：转发 OpenAI 兼容 SSE + 令牌鉴权 + 通道控制 + 主机能力可见 + 分层日志。

设计边界（与 CLI 互补，不替代 CLI）：
- 只转发 /v1/chat/completions（SSE）、/v1/models、/props、/health 到本机 llama-server；
- 不执行任何工具、不跑模型、不落盘会话或消息正文；
- 本机 CLI 仍直连 llama-server，行为完全不变。
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_UPSTREAM = "http://127.0.0.1:8080"
DEFAULT_PORT = 8090
MAX_BODY = 8 * 1024 * 1024
MAX_PROXY_BODY = 4 * 1024 * 1024
LOG_MAX_BYTES = 2 * 1024 * 1024
DIAG_TTL = 900                  # L1 诊断默认 15 分钟后自动关闭
PENDING_TTL = 600               # 绑定申请码默认 10 分钟有效，一次性
PROTOCOL_VERSION = 1            # 接入协议版本：新增字段向后兼容，破坏性变更须提升
FORWARD_PATHS = ("/v1/chat/completions", "/v1/models", "/props", "/health")
_TG_RE = re.compile(r"n_gen =\s*(\d+), tg =\s*([\d.]+) t/s")


class GatewayError(Exception):
    """接入层错误，消息可直接回给客户端。"""


def _now():
    return time.time()


def _iso(ts=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts or _now()))


def _hash(token):
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def _is_loopback(host):
    return host in ("127.0.0.1", "localhost", "::1", "")


def _atomic_write(path, data):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".gw-", dir=parent or ".")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


class TokenStore:
    """设备令牌存储：只保存 SHA-256 摘要，不存明文。"""

    def __init__(self, path):
        self.path = os.path.expanduser(path)
        self.lock = threading.RLock()
        self.items = {}
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("items"), dict):
                self.items = data["items"]
        except (OSError, ValueError):
            self.items = {}

    def _save(self):
        _atomic_write(self.path, json.dumps(
            {"version": 1, "items": self.items}, ensure_ascii=False, indent=2).encode("utf-8"))

    def add(self, label="设备", token=None, status="active", role="device",
            platform="", ttl=PENDING_TTL):
        """新增设备记录；status=pending 时 token 为一次性绑定申请码。"""
        plain = token or secrets.token_urlsafe(24)
        h = _hash(plain)
        tid = "d-" + h[:10]
        with self.lock:
            it = {
                "hash": h, "label": str(label or "设备")[:60],
                "created": _iso(), "last_seen": "", "enabled": True,
                "status": status if status in ("pending", "active") else "active",
                "role": role if role in ("device", "admin") else "device",
            }
            if platform:
                it["platform"] = str(platform)[:40]
            if it["status"] == "pending":
                it["expires"] = _now() + max(1, int(ttl))
                it["applied"] = False
            self.items[tid] = it
            self._save()
        return tid, plain

    def _purge_expired(self):
        now = _now()
        stale = [tid for tid, it in self.items.items()
                 if it.get("status") == "pending" and (it.get("expires") or 0) < now]
        for tid in stale:
            del self.items[tid]
        if stale:
            self._save()
        return stale

    def apply_request(self, code, label=None, platform="", nonce=""):
        """设备用申请码提交绑定申请；申请码一次性、过期即失效。"""
        if not code or not nonce:
            return None
        h = _hash(code)
        with self.lock:
            self._purge_expired()
            for tid, it in self.items.items():
                if (it.get("hash") == h and it.get("status") == "pending"
                        and not it.get("applied")):
                    it["applied"] = True
                    it["nonce_hash"] = _hash(nonce)
                    if label:
                        it["label"] = str(label)[:60]
                    if platform:
                        it["platform"] = str(platform)[:40]
                    self._save()
                    return {"id": tid, "status": "pending"}
        return None

    def activate(self, tid, new_hash):
        """批准后把设备记录从 pending 升为 active，并替换为正式令牌摘要。"""
        with self.lock:
            it = self.items.get(tid)
            if not it or it.get("status") != "pending":
                return False
            it["orig_hash"] = it["hash"]
            it["hash"] = new_hash
            it["status"] = "active"
            it["enabled"] = True
            it.pop("expires", None)
            it.pop("applied", None)
            self._save()
            return True

    def set_role(self, tid, role):
        if role not in ("device", "admin"):
            return False
        with self.lock:
            it = self.items.get(tid)
            if not it:
                return False
            it["role"] = role
            self._save()
            return True

    def ensure_bootstrap(self, token, label="初始设备"):
        if not token:
            return None
        h = _hash(token)
        with self.lock:
            for tid, it in self.items.items():
                if it.get("hash") == h:
                    if not it.get("enabled"):
                        it["enabled"] = True
                        self._save()
                    return tid
            return self.add(label, token)[0]

    def lookup(self, token):
        if not token:
            return None
        h = _hash(token)
        with self.lock:
            self._purge_expired()
            for tid, it in self.items.items():
                if it.get("hash") != h or not it.get("enabled", True):
                    continue
                st = it.get("status", "active")
                info = {"id": tid, "label": it.get("label", ""), "hash": h,
                        "role": "pending" if st == "pending" else it.get("role", "device"),
                        "status": st}
                if st == "pending":
                    return info
                it["last_seen"] = _iso()
                self._save()
                return info
        return None

    def set_enabled(self, tid, enabled):
        with self.lock:
            it = self.items.get(tid)
            if not it:
                return False
            it["enabled"] = bool(enabled)
            self._save()
            return True

    def revoke(self, tid):
        with self.lock:
            if tid not in self.items:
                return False
            del self.items[tid]
            self._save()
            return True

    def list_items(self, active_ids=None, status=None):
        active = active_ids or set()
        with self.lock:
            self._purge_expired()
            return [{"id": tid, "label": it.get("label", ""), "enabled": bool(it.get("enabled", True)),
                     "status": it.get("status", "active"), "role": it.get("role", "device"),
                     "platform": it.get("platform", ""), "applied": bool(it.get("applied")),
                     "created": it.get("created", ""), "last_seen": it.get("last_seen", ""),
                     "expires": it.get("expires"), "active": tid in active}
                    for tid, it in self.items.items()
                    if status is None or it.get("status", "active") == status]


class GatewayLogger:
    """分层日志：L0 摘要常驻；L1 诊断限时；L2 正文永不默认开启。"""

    def __init__(self, path, debug_path=None, tags=None):
        self.path = os.path.expanduser(path)
        self.debug_path = os.path.expanduser(debug_path or (self.path + ".debug"))
        self.lock = threading.Lock()
        self.diag_until = 0.0
        self.debug_until = 0.0
        self.tags = {k: v for k, v in (tags or {}).items() if v}

    def _write(self, path, record):
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        with self.lock:
            try:
                if os.path.isfile(path) and os.path.getsize(path) > LOG_MAX_BYTES:
                    shutil.copyfile(path, path + ".1")
                    with open(path, "wb"):
                        pass
                with open(path, "ab") as f:
                    f.write(line)
            except OSError:
                pass

    def log(self, event, level="L0", **fields):
        if level == "L1" and _now() > self.diag_until:
            return
        rec = {"ts": _iso(), "level": level, "event": event}
        rec.update(self.tags)   # L0 日志关联主机与实例，多实例时可区分归属
        rec.update({k: v for k, v in fields.items() if v is not None})
        self._write(self.path, rec)

    def body(self, direction, text):
        """L2：仅在显式开启排障模式时调用；正文一律截断预览并带告警。"""
        if _now() > self.debug_until:
            return
        self._write(self.debug_path, {"ts": _iso(), "level": "L2", "warning": "DEBUG BODY - 含请求内容",
                                      "direction": direction, "preview": str(text)[:2000]})

    def enable_diag(self, ttl=DIAG_TTL):
        self.diag_until = _now() + max(1, min(int(ttl), 7200))

    def disable_diag(self):
        self.diag_until = 0.0

    def enable_body_debug(self, ttl=DIAG_TTL):
        self.debug_until = _now() + max(1, min(int(ttl), 7200))
        self.enable_diag(ttl)

    def clear_debug(self):
        self.diag_until = self.debug_until = 0.0
        for p in (self.debug_path, self.path + ".debug.1"):
            try:
                os.remove(p)
            except OSError:
                pass

    def status(self):
        now = _now()
        return {"diag_active": now < self.diag_until, "diag_seconds": max(0, int(self.diag_until - now)),
                "body_debug_active": now < self.debug_until,
                "body_debug_seconds": max(0, int(self.debug_until - now))}


class ActiveManager:
    """并发槽位与排队控制；踢人通过取消事件 + 关闭上游连接让出模型槽位。"""

    def __init__(self, max_concurrent=1, max_queue=4, queue_timeout=120.0):
        self.max_concurrent = max(1, int(max_concurrent))
        self.max_queue = max(0, int(max_queue))
        self.queue_timeout = float(queue_timeout)
        self.cv = threading.Condition()
        self.active = {}
        self.waiters = []

    def acquire(self, token_id, label, path):
        rid = uuid.uuid4().hex[:12]
        with self.cv:
            if len(self.active) >= self.max_concurrent:
                if len(self.waiters) >= self.max_queue:
                    raise GatewayError("主机当前繁忙，排队已满，请稍后再试")
                wait = {"rid": rid, "token_id": token_id, "label": label,
                        "path": path, "queued": _now()}
                self.waiters.append(wait)
                deadline = _now() + self.queue_timeout
                try:
                    while rid not in self.active:
                        remain = deadline - _now()
                        if remain <= 0:
                            raise GatewayError("排队超时，请稍后再试")
                        self.cv.wait(timeout=min(remain, 0.5))
                        if wait not in self.waiters and rid not in self.active:
                            raise GatewayError("请求已取消")
                finally:
                    if wait in self.waiters:
                        self.waiters.remove(wait)
            info = {"rid": rid, "token_id": token_id, "label": label, "path": path,
                    "start": _now(), "cancel": threading.Event(), "upstream": None,
                    "state": "running", "out_bytes": 0, "status": 0}
            self.active[rid] = info
            return info

    def release(self, rid, status=0, out_bytes=0):
        with self.cv:
            info = self.active.pop(rid, None)
            if info:
                info["state"] = "aborted" if info["cancel"].is_set() else "done"
                info["status"] = status
                info["out_bytes"] = out_bytes
            if len(self.active) < self.max_concurrent and self.waiters:
                w = self.waiters.pop(0)
                self.active[w["rid"]] = {
                    "rid": w["rid"], "token_id": w["token_id"], "label": w["label"],
                    "path": w["path"], "start": _now(), "cancel": threading.Event(),
                    "upstream": None, "state": "running", "out_bytes": 0, "status": 0,
                }
            self.cv.notify_all()
        return info

    def kick(self, rid=None, token_id=None):
        kicked = []
        with self.cv:
            for k, info in list(self.active.items()):
                if (rid and k == rid) or (token_id and info["token_id"] == token_id):
                    info["cancel"].set()
                    up = info.get("upstream")
                    if up is not None:
                        try:
                            up.close()
                        except Exception:
                            pass
                    kicked.append(k)
            if token_id:
                self.waiters[:] = [w for w in self.waiters if w["token_id"] != token_id]
            self.cv.notify_all()
        return kicked

    def snapshot(self):
        now = _now()
        with self.cv:
            return {
                "active": [{"rid": k, "label": i["label"], "token_id": i["token_id"],
                            "path": i["path"], "seconds": round(now - i["start"], 1),
                            "out_bytes": i["out_bytes"]} for k, i in self.active.items()],
                "queue": [{"rid": w["rid"], "label": w["label"],
                           "waited": round(now - w["queued"], 1),
                           "position": idx + 1} for idx, w in enumerate(self.waiters)],
            }


def _probe(upstream, path, timeout=1.5):
    try:
        with urllib.request.urlopen(upstream.rstrip("/") + path, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def _host_memory():
    try:
        if sys.platform == "darwin":
            total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=3).strip())
            vm = subprocess.check_output(["vm_stat"], timeout=3).decode("utf-8", "replace")
            ps = int(re.search(r"page size of (\d+) bytes", vm).group(1))
            def pages(name):
                m = re.search(rf"^{name}:\s+(\d+)", vm, re.M)
                return int(m.group(1)) if m else 0
            free = (pages("Pages free") + pages("Pages speculative") +
                    pages("Pages inactive") + pages("Pages purgeable")) * ps
            return {"total_gb": round(total / 1024**3, 1),
                    "free_pct": round(100.0 * free / max(1, total), 1)}
        with open("/proc/meminfo", encoding="utf-8") as f:
            txt = f.read()
        def kb(name):
            m = re.search(rf"^{name}:\s+(\d+)", txt, re.M)
            return int(m.group(1)) if m else 0
        total = kb("MemTotal")
        avail = kb("MemAvailable") or (kb("MemFree") + kb("Buffers") + kb("Cached"))
        return {"total_gb": round(total / 1024 / 1024, 1),
                "free_pct": round(100.0 * avail / max(1, total), 1)}
    except Exception:
        return None


def _dir_size(path, max_files=2000):
    try:
        total, count = 0, 0
        for root, _, files in os.walk(path):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
                count += 1
                if count >= max_files:
                    return total
        return total
    except Exception:
        return None


def _last_speed(log_path):
    try:
        with open(log_path, "rb") as f:
            f.seek(max(0, os.path.getsize(log_path) - 65536))
            tail = f.read().decode("utf-8", "replace")
        found = _TG_RE.findall(tail)
        return round(float(found[-1][1]), 1) if found else None
    except Exception:
        return None


def host_status(upstream, manager, log_path, cache_dir):
    """汇总主机能力与负载，返回中文结论层 + 技术指标详情层。"""
    props = _probe(upstream, "/props")
    alive = props is not None or _probe(upstream, "/health", timeout=1.0) is not None
    vision = None
    model = None
    ctx = None
    slots = None
    if props:
        vision = bool((props.get("modalities") or {}).get("vision"))
        model = props.get("model_alias") or props.get("model")
        ctx = (props.get("default_generation_settings") or {}).get("n_ctx")
        slots = props.get("total_slots")
    mem = _host_memory()
    low_mem = bool(mem and mem["free_pct"] < 15)
    snap = manager.snapshot()
    qlen, active = len(snap["queue"]), len(snap["active"])
    tg = _last_speed(log_path)
    cache_gb = (lambda n: round(n / 1024**3, 2) if n is not None else None)(_dir_size(cache_dir))

    summary = []
    if not alive:
        summary.append("主机模型未就绪，请检查 llama-server 是否已启动")
    elif qlen:
        summary.append(f"主机当前排队 {qlen} 位，请稍候")
    elif active:
        summary.append("主机正在回复其他设备，请稍候")
    elif low_mem:
        summary.append("主机内存较紧张，建议使用较短文档")
    else:
        summary.append("一切正常，可以随时使用")
    if vision is False:
        summary.append("视觉未启用，暂不能发图")
    elif vision is True:
        summary.append("支持拍照/图片提问")

    details = {
        "model_ready": alive, "model": model, "vision": vision,
        "context": ctx, "slots": slots, "active": active, "queued": qlen,
        "tokens_per_sec": tg, "memory": mem, "cache_gb": cache_gb,
        "upstream": upstream,
    }
    return {"summary": summary, "details": details, **snap}


_ADMIN_HTML = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>llm-butler 接入层管理</title>
<style>body{font:14px/1.6 -apple-system,system-ui,sans-serif;margin:20px;max-width:760px}
input,button{font:inherit;padding:6px 10px}button{cursor:pointer}
.card{border:1px solid #ccc;border-radius:8px;padding:12px;margin:12px 0}
pre{white-space:pre-wrap;word-break:break-all;background:#f6f6f6;padding:8px;border-radius:6px}
.err{color:#c00}</style>
<h2>llm-butler 接入层管理</h2>
<div class="card"><label>管理口令 <input id="tok" type="password" placeholder="本机免密；远程设备请输入管理口令"></label>
<button onclick="load()">刷新</button> <span id="msg" class="err"></span></div>
<div class="card"><h3>主机状态</h3><div id="summary"></div>
<details><summary>展开技术指标</summary><pre id="details"></pre></details></div>
<div class="card"><h3>当前占用</h3><div id="active"></div></div>
<div class="card"><h3>待批准的设备</h3><div id="pending"></div>
<label>备注 <input id="req-label" placeholder="例如：张总的 iPhone"></label>
<button onclick="createRequest()">生成绑定申请二维码</button><pre id="newreq"></pre></div>
<div class="card"><h3>已批准设备</h3><div id="users"></div>
<label>备注 <input id="label" placeholder="例如：张总的 iPhone"></label>
<button onclick="addUser()">直接生成令牌</button><pre id="newtok"></pre></div>
<script>
let token=sessionStorage.getItem('gw_admin')||'';
document.getElementById('tok').value=token;
function api(path,opt={}){opt.headers=Object.assign({'Authorization':'Bearer '+token},opt.headers||{});
 return fetch(path,opt).then(r=>r.json().then(d=>{if(!r.ok)throw new Error(d.error||r.status);return d;}));}
function load(){token=document.getElementById('tok').value.trim();
 if(!token&&(location.hostname==='127.0.0.1'||location.hostname==='localhost')){
  fetch('/admin/local-token').then(r=>r.ok?r.json():{}).then(d=>{
   if(d.token){token=d.token;document.getElementById('tok').value=token;}
   refresh();
  }).catch(refresh);
  return;
 }
 refresh();}
function refresh(){sessionStorage.setItem('gw_admin',token);
 Promise.all([api('/admin/status'),api('/admin/users'),api('/admin/requests')]).then(([s,u,p])=>{
  document.getElementById('msg').textContent='';
  document.getElementById('summary').innerHTML=s.summary.map(x=>'<div>· '+esc(x)+'</div>').join('');
  document.getElementById('details').textContent=JSON.stringify(s.details,null,2);
  const a=[...s.active,...s.queue.map(q=>Object.assign({排队第:q.position},q))];
  document.getElementById('active').innerHTML=a.length?a.map(x=>'<div>'+esc(x.label||'设备')+
   ' · '+esc(x.path||'')+' · '+Math.round(x.seconds||x.waited||0)+'s'+
   (x.rid?' <button onclick="kick(\\''+x.rid+'\\')">踢出让出通道</button>':'')+'</div>').join(''):'<div>空闲</div>';
  document.getElementById('pending').innerHTML=p.items.length?p.items.map(it=>'<div>'+esc(it.label)+
   ' <small>'+it.id+(it.platform?' · '+esc(it.platform):'')+(it.applied?' · 已提交申请':' · 待扫码')+'</small> '+
   '<button onclick="decide(\\''+it.id+'\\',true)">批准</button> '+
   '<button onclick="decide(\\''+it.id+'\\',false)">拒绝</button></div>').join(''):'<div>暂无待批准设备</div>';
  document.getElementById('users').innerHTML=u.items.map(it=>'<div>'+esc(it.label)+' <small>'+it.id+
   (it.role==='admin'?' · 管理员':' · 普通设备')+(it.active?' · 使用中':'')+'</small> '+
   (it.role==='admin'?'<button onclick="role(\\''+it.id+'\\',\\'device\\')">撤销管理员</button>':'<button onclick="role(\\''+it.id+'\\',\\'admin\\')">设为管理员</button>')+' '+
   (it.enabled?'<button onclick="toggle(\\''+it.id+'\\',false)">禁用</button>':'<button onclick="toggle(\\''+it.id+'\\',true)">启用</button>')+
   ' <button onclick="revoke(\\''+it.id+'\\')">吊销</button></div>').join('');
 }).catch(e=>document.getElementById('msg').textContent='错误：'+e.message);}
function kick(rid){api('/admin/kick',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({request_id:rid})}).then(load).catch(e=>alert(e.message));}
function decide(id,ok){api('/admin/requests/'+id+'/'+(ok?'approve':'reject'),{method:'POST'}).then(load).catch(e=>alert(e.message));}
function role(id,r){api('/admin/users/'+id,{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({role:r})}).then(load).catch(e=>alert(e.message));}
function createRequest(){api('/admin/requests',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({label:document.getElementById('req-label').value||'待批准设备'})}).then(d=>{
 document.getElementById('newreq').textContent=d.connect+'（10 分钟有效，扫码后等待批准）';load();}).catch(e=>alert(e.message));}
function toggle(id,on){api('/admin/users/'+id,{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({enabled:on})}).then(load).catch(e=>alert(e.message));}
function revoke(id){if(!confirm('确认吊销该设备令牌？'))return;
 api('/admin/users/'+id,{method:'DELETE'}).then(load).catch(e=>alert(e.message));}
function addUser(){api('/admin/users',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({label:document.getElementById('label').value})}).then(d=>{
 document.getElementById('newtok').textContent='仅显示一次：'+d.token;load();}).catch(e=>alert(e.message));}
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
load();
</script></html>"""


class Gateway:
    def __init__(self, host="127.0.0.1", port=DEFAULT_PORT, upstream=DEFAULT_UPSTREAM,
                 token=None, admin_token=None, state_path="~/.qwen4-chats/gateway-tokens.json",
                 log_path="~/.qwen4-chats/gateway.log", debug_path=None,
                 max_concurrent=1, max_queue=4, queue_timeout=120.0, upstream_key="local",
                 admin_token_hash=None, allow_local_admin=True, identity=None):
        self.host = host
        self.port = int(port)
        self.upstream = upstream.rstrip("/")
        if not _is_loopback(host) and not token:
            raise GatewayError("监听非本机地址时必须设置独立的设备令牌（避免无鉴权暴露）")
        if not _is_loopback(host) and not (admin_token or admin_token_hash):
            raise GatewayError("监听非本机地址时必须设置与设备令牌独立的管理口令")
        self.admin_token = admin_token or ""
        self.admin_hash = _hash(admin_token) if admin_token else admin_token_hash
        self.admin_generated = not (admin_token or admin_token_hash or token)
        if self.admin_generated:
            self.admin_token = secrets.token_urlsafe(24)
            self.admin_hash = _hash(self.admin_token)
        self.allow_local_admin = allow_local_admin
        self.identity = {"host_id": "", "host_name": "", "instance_id": "",
                         "name": "", "model": ""}
        for k, v in (identity or {}).items():
            if k in self.identity and v:
                self.identity[k] = str(v)
        self.store = TokenStore(state_path)
        self.grants = {}   # tid -> (nonce_hash, 正式令牌)，仅内存、批准后供设备一次性领取
        self.bootstrap_id = self.store.ensure_bootstrap(token, "初始设备") if token else None
        self.logger = GatewayLogger(
            log_path, debug_path,
            tags={k: self.identity[k] for k in ("host_id", "instance_id")})
        self.manager = ActiveManager(max_concurrent, max_queue, queue_timeout)
        self.upstream_key = upstream_key
        self.log_path = os.path.expanduser(log_path)
        self.cache_dir = os.environ.get("QWEN4_CACHE_DIR") or os.path.expanduser("~/tools/qwen4-cache")

    def status(self):
        return host_status(self.upstream, self.manager, self.log_path, self.cache_dir)

    def identity_payload(self):
        """身份块：随 /v1/status、/admin/status、/v1/me 返回，供 App 分组与展示。"""
        d = dict(self.identity)
        d["protocol_version"] = PROTOCOL_VERSION
        return d

    def me(self, auth):
        """设备查询自身角色与所在实例；pending 设备也可用（审批轮询依赖）。"""
        tid = auth.get("id", "")
        with self.store.lock:
            it = self.store.items.get(tid) or {}
        return {"id": tid, "label": auth.get("label", ""), "role": auth.get("role"),
                "status": auth.get("status"), "platform": it.get("platform", ""),
                **self.identity_payload()}

    def connect_string(self, token=None):
        host = urllib.parse.quote(str(self.host), safe="")
        tok = urllib.parse.quote(str(token or ""), safe="")
        return f"llmbutler://connect?host={host}&port={self.port}&token={tok}"

    def request_string(self, code):
        """绑定申请码连接串：不含可用令牌，扫码后须经 owner 批准。"""
        host = urllib.parse.quote(str(self.host), safe="")
        return (f"llmbutler://connect?host={host}&port={self.port}"
                f"&code={urllib.parse.quote(str(code), safe='')}&mode=request")

    def create_request(self, label="待批准设备", platform="", ttl=PENDING_TTL):
        tid, code = self.store.add(label, status="pending", platform=platform, ttl=ttl)
        self.logger.log("request_create", token_id=tid, label=label)
        return {"id": tid, "code": code, "connect": self.request_string(code), "ttl": ttl}

    def approve_request(self, tid):
        """批准绑定申请：生成正式令牌并暂存，仅设备用申请码+nonce 一次性领取。"""
        with self.store.lock:
            it = self.store.items.get(tid)
            if not it or it.get("status") != "pending" or not it.get("applied"):
                return None
            plain = secrets.token_urlsafe(24)
            if not self.store.activate(tid, _hash(plain)):
                return None
            self.grants[tid] = (it.get("nonce_hash"), plain)
            self.logger.log("request_approve", token_id=tid, label=it.get("label", ""))
            return plain

    def reject_request(self, tid):
        with self.store.lock:
            self.grants.pop(tid, None)
            ok = self.store.revoke(tid)
            if ok:
                self.logger.log("request_reject", token_id=tid)
            return ok

    def request_status(self, tid, code):
        with self.store.lock:
            self.store._purge_expired()
            it = self.store.items.get(tid)
            if not it or not code or not secrets.compare_digest(_hash(code), str(it.get("orig_hash") or it.get("hash"))):
                return {"status": "expired", "message": "申请码无效或已过期，请重新扫码"}
            st = it.get("status")
            if st == "pending":
                return {"status": "pending", "message": "等待主机所有者批准"}
            return {"status": "active", "message": "已批准，请领取设备令牌"}

    def claim_request(self, tid, code, nonce):
        """设备领取正式令牌：必须同时持有申请码与本机生成的 nonce。"""
        with self.store.lock:
            grant = self.grants.get(tid)
            it = self.store.items.get(tid)
            if not grant or not it or not code or not nonce:
                return None
            if not secrets.compare_digest(_hash(code), str(it.get("orig_hash") or "")):
                return None
            if not secrets.compare_digest(_hash(nonce), str(grant[0] or "")):
                return None
            del self.grants[tid]
            self.logger.log("request_claim", token_id=tid)
            return grant[1]

    def serve(self):
        def make_handler(*a, **kw):
            return Handler(*a, gateway=self, **kw)
        httpd = ThreadingHTTPServer((self.host, self.port), make_handler)
        httpd.daemon_threads = True
        httpd.allow_reuse_address = True
        extra = None
        if not _is_loopback(self.host) and self.host != "0.0.0.0":
            # 非本机监听时附加回环监听：保证本机管理页与本机访问不受外网/虚拟网卡状态影响
            try:
                extra = ThreadingHTTPServer(("127.0.0.1", self.port), make_handler)
                extra.daemon_threads = True
                extra.allow_reuse_address = True
                threading.Thread(target=extra.serve_forever, kwargs={"poll_interval": 0.3}, daemon=True).start()
            except OSError as e:
                self.logger.log("local_admin_bind_error", error=type(e).__name__)
        self.logger.log("gateway_start", host=self.host, port=self.port, upstream=self.upstream)
        try:
            httpd.serve_forever(poll_interval=0.3)
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
            if extra is not None:
                extra.shutdown()
                extra.server_close()
            self.logger.log("gateway_stop")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "llm-butler-gateway"

    def __init__(self, *args, gateway=None, **kwargs):
        self.gw = gateway
        super().__init__(*args, **kwargs)

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, code, obj, headers=None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), headers=headers)

    def _auth(self):
        h = self.headers.get("Authorization") or ""
        if not h.startswith("Bearer "):
            return None
        tok = h[7:].strip()
        if self.gw.admin_hash:
            if secrets.compare_digest(_hash(tok), self.gw.admin_hash):
                return "admin"
        elif self.gw.admin_token and secrets.compare_digest(tok, self.gw.admin_token):
            return "admin"
        dev = self.gw.store.lookup(tok)
        return dev if dev else None

    def _is_admin(self, auth):
        return auth == "admin" or (isinstance(auth, dict) and auth.get("role") == "admin")

    def _need_admin(self):
        a = self._auth()
        if not self._is_admin(a):
            self._json(401, {"error": "需要管理口令"})
            return False
        return True

    def _pending_denied(self, auth):
        if isinstance(auth, dict) and auth.get("role") == "pending":
            self._json(403, {"error": "等待主机所有者批准，批准后再试"})
            return True
        return False

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise GatewayError("Content-Length 无效")
        if n < 0 or n > MAX_BODY:
            raise GatewayError("请求体过大")
        return self.rfile.read(n) if n else b""

    def _proxy(self, path, body=b""):
        """转发非流式 GET/POST，返回 (上游响应, 数据)；失败返回 None。"""
        url = self.gw.upstream + path
        headers = {"Authorization": "Bearer " + self.gw.upstream_key}
        if body:
            headers["Content-Type"] = self.headers.get("Content-Type", "application/json")
        req = urllib.request.Request(url, data=body or None, headers=headers,
                                     method="POST" if body else "GET")
        try:
            return urllib.request.urlopen(req, timeout=60)
        except urllib.error.HTTPError as e:
            data = e.read(MAX_PROXY_BODY)
            self._send(e.code, data, e.headers.get("Content-Type", "application/json; charset=utf-8"))
            return None
        except Exception as e:
            self.gw.logger.log("upstream_error", level="L1", path=path, error=type(e).__name__)
            self._json(502, {"error": "无法连接主机模型服务，请检查 llama-server 是否运行"})
            return None

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/admin":
            return self._send(200, _ADMIN_HTML, "text/html; charset=utf-8")
        if path == "/admin/local-token":
            peer = self.client_address[0] if self.client_address else ""
            if (self.gw.allow_local_admin and self.gw.admin_token and
                    peer in ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1")):
                return self._json(200, {"token": self.gw.admin_token})
            return self._json(403, {"error": "仅本机可直接获取管理口令"})
        m = re.match(r"^/v1/requests/(d-[0-9a-f]+)$", path)
        if m:
            h = self.headers.get("Authorization") or ""
            code = h[7:].strip() if h.startswith("Bearer ") else ""
            return self._json(200, self.gw.request_status(m.group(1), code))
        a = self._auth()
        if not a:
            return self._json(401, {"error": "令牌无效或已禁用"})
        if path == "/v1/me":
            # 设备查询自身角色/状态与所在实例；pending 设备放行（审批轮询依赖）
            return self._json(200, self.gw.me(a))
        if self._pending_denied(a):
            return
        if path == "/v1/status":
            st = self.gw.status()
            return self._json(200, {"summary": st["summary"], "details": st["details"],
                                    "queue_position": st["queue"][0]["position"] if st["queue"] else 0,
                                    **self.gw.identity_payload()})
        if path == "/admin/status":
            if not self._is_admin(a):
                return self._json(403, {"error": "需要管理口令"})
            st = self.gw.status()
            st.update(self.gw.identity_payload())
            return self._json(200, st)
        if path == "/admin/users":
            if not self._is_admin(a):
                return self._json(403, {"error": "需要管理口令"})
            active = {x["token_id"] for x in self.gw.manager.snapshot()["active"]}
            return self._json(200, {"items": self.gw.store.list_items(active)})
        if path == "/admin/requests":
            if not self._is_admin(a):
                return self._json(403, {"error": "需要管理口令"})
            return self._json(200, {"items": self.gw.store.list_items(status="pending")})
        if path in ("/health", "/props", "/v1/models"):
            up = self._proxy(path)
            if up is None:
                return
            try:
                data = up.read(MAX_PROXY_BODY)
                self._send(up.status, data, up.headers.get("Content-Type", "application/json; charset=utf-8"))
            finally:
                up.close()
            return
        self._json(404, {"error": "未知路径"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        try:
            if path == "/v1/requests":
                d = json.loads(self._read_body() or b"{}")
                res = self.gw.store.apply_request(
                    d.get("code"), d.get("label"), d.get("platform", ""), d.get("nonce", ""))
                if not res:
                    return self._json(403, {"error": "申请码无效、已过期或已被使用"})
                self.gw.logger.log("request_apply", token_id=res["id"], label=d.get("label", ""))
                return self._json(200, res)
            m = re.match(r"^/v1/requests/(d-[0-9a-f]+)/claim$", path)
            if m:
                h = self.headers.get("Authorization") or ""
                code = h[7:].strip() if h.startswith("Bearer ") else ""
                d = json.loads(self._read_body() or b"{}")
                tok = self.gw.claim_request(m.group(1), code, d.get("nonce", ""))
                if not tok:
                    return self._json(403, {"error": "尚未批准或领取凭证不匹配"})
                return self._json(200, {"status": "active", "token": tok,
                                        "connect": self.gw.connect_string(tok)})
            a = self._auth()
            if not a:
                return self._json(401, {"error": "令牌无效或已禁用"})
            if self._pending_denied(a):
                return
            if path == "/admin/requests":
                if not self._is_admin(a):
                    return self._json(403, {"error": "需要管理口令"})
                d = json.loads(self._read_body() or b"{}")
                return self._json(200, self.gw.create_request(
                    d.get("label", "待批准设备"), d.get("platform", ""), d.get("ttl", PENDING_TTL)))
            m = re.match(r"^/admin/requests/(d-[0-9a-f]+)/(approve|reject)$", path)
            if m:
                if not self._is_admin(a):
                    return self._json(403, {"error": "需要管理口令"})
                tid, action = m.group(1), m.group(2)
                ok = (self.gw.approve_request(tid) is not None
                      if action == "approve" else self.gw.reject_request(tid))
                return self._json(200 if ok else 404,
                                  {"ok": bool(ok), "status": "active" if action == "approve" and ok else "rejected"})
            if path == "/admin/users":
                if not self._is_admin(a):
                    return self._json(403, {"error": "需要管理口令"})
                d = json.loads(self._read_body() or b"{}")
                tid, plain = self.gw.store.add(d.get("label", "设备"))
                self.gw.logger.log("token_add", token_id=tid)
                return self._json(200, {"id": tid, "token": plain,
                                        "connect": self.gw.connect_string(plain)})
            m = re.match(r"^/admin/users/(d-[0-9a-f]+)$", path)
            if m:
                if not self._is_admin(a):
                    return self._json(403, {"error": "需要管理口令"})
                d = json.loads(self._read_body() or b"{}")
                tid = m.group(1)
                if "role" in d:
                    if a != "admin":
                        return self._json(403, {"error": "只有所有者可变更管理员角色"})
                    ok = self.gw.store.set_role(tid, d.get("role"))
                    if not ok:
                        return self._json(404, {"error": "设备不存在"})
                    self.gw.logger.log("role_change", token_id=tid, role=d.get("role"))
                    return self._json(200, {"ok": True})
                ok = self.gw.store.set_enabled(tid, bool(d.get("enabled", True)))
                if not ok:
                    return self._json(404, {"error": "设备不存在"})
                if not d.get("enabled", True):
                    self.gw.manager.kick(token_id=tid)
                self.gw.logger.log("token_toggle", token_id=tid, enabled=bool(d.get("enabled", True)))
                return self._json(200, {"ok": True})
            if path == "/admin/kick":
                if not self._is_admin(a):
                    return self._json(403, {"error": "需要管理口令"})
                d = json.loads(self._read_body() or b"{}")
                kicked = self.gw.manager.kick(rid=d.get("request_id"), token_id=d.get("token_id"))
                self.gw.logger.log("kick", rid=d.get("request_id"), token_id=d.get("token_id"), kicked=kicked)
                return self._json(200, {"kicked": kicked})
            if path == "/admin/diag":
                if not self._is_admin(a):
                    return self._json(403, {"error": "需要管理口令"})
                d = json.loads(self._read_body() or b"{}")
                if d.get("enabled", True):
                    if d.get("body"):
                        self.gw.logger.enable_body_debug(d.get("ttl", DIAG_TTL))
                    else:
                        self.gw.logger.enable_diag(d.get("ttl", DIAG_TTL))
                else:
                    self.gw.logger.disable_diag()
                self.gw.logger.log("diag_change", level="L1", status=self.gw.logger.status())
                return self._json(200, self.gw.logger.status())
            if path == "/admin/logs/clear":
                if not self._is_admin(a):
                    return self._json(403, {"error": "需要管理口令"})
                self.gw.logger.clear_debug()
                return self._json(200, {"ok": True})
            if path == "/v1/chat/completions":
                return self._forward_chat(a)
            # 其余 POST 按需转发，保持 OpenAI 兼容扩展可用
            if path.startswith("/v1/"):
                up = self._proxy(path, self._read_body())
                if up is None:
                    return
                try:
                    data = up.read(MAX_PROXY_BODY)
                    self._send(up.status, data, up.headers.get("Content-Type", "application/json; charset=utf-8"))
                finally:
                    up.close()
                return
            self._json(404, {"error": "未知路径"})
        except GatewayError as e:
            self._json(400, {"error": str(e)})
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": "请求体不是合法 JSON"})

    def do_DELETE(self):
        path = self.path.split("?", 1)[0]
        if not self._is_admin(self._auth()):
            return self._json(401, {"error": "需要管理口令"})
        m = re.match(r"^/admin/users/(d-[0-9a-f]+)$", path)
        if m and self.gw.store.revoke(m.group(1)):
            self.gw.manager.kick(token_id=m.group(1))
            self.gw.logger.log("token_revoke", token_id=m.group(1))
            return self._json(200, {"ok": True})
        self._json(404, {"error": "设备不存在"})

    def _forward_chat(self, auth):
        body = self._read_body()
        self.gw.logger.body("request", body.decode("utf-8", "replace"))
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            return self._json(400, {"error": "请求体不是合法 JSON"})
        prompt_chars = sum(len(str(m.get("content") or "")) for m in (data.get("messages") or [])
                           if isinstance(m, dict))
        token_id = auth.get("id", "bootstrap")
        label = auth.get("label", "设备")
        try:
            info = self.gw.manager.acquire(token_id, label, "/v1/chat/completions")
        except GatewayError as e:
            self.gw.logger.log("queue_reject", token_id=token_id, error=str(e))
            return self._json(503, {"error": str(e)})
        rid = info["rid"]
        t0 = _now()
        self.gw.logger.log("stream_start", rid=rid, token_id=token_id, prompt_chars=prompt_chars)
        req = urllib.request.Request(
            self.gw.upstream + "/v1/chat/completions", data=body, method="POST",
            headers={"Content-Type": self.headers.get("Content-Type", "application/json"),
                     "Authorization": "Bearer " + self.gw.upstream_key})
        out_bytes, status = 0, 0
        try:
            up = urllib.request.urlopen(req, timeout=600)
            info["upstream"] = up
            status = up.status
            ctype = up.headers.get("Content-Type", "text/event-stream; charset=utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Gateway-Request-Id", rid)
            self.send_header("Connection", "close")
            self.end_headers()
            while not info["cancel"].is_set():
                chunk = up.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
                out_bytes += len(chunk)
                info["out_bytes"] = out_bytes
            self.gw.logger.body("response", f"<{out_bytes} bytes>")
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                err = e.read(MAX_PROXY_BODY)
                self._send(status, err, e.headers.get("Content-Type", "application/json; charset=utf-8"),
                           {"X-Gateway-Request-Id": rid})
            except OSError:
                pass
            self.gw.logger.log("upstream_http_error", rid=rid, token_id=token_id, status=status)
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            self.gw.logger.log("stream_disconnect", rid=rid, token_id=token_id,
                               error=type(e).__name__, out_bytes=out_bytes)
        finally:
            try:
                up.close()
            except Exception:
                pass
            self.gw.manager.release(rid, status=status, out_bytes=out_bytes)
            self.gw.logger.log("stream_end", rid=rid, token_id=token_id, status=status,
                               duration_ms=int((_now() - t0) * 1000), out_bytes=out_bytes,
                               kicked=info["cancel"].is_set())


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "serve"
    state = os.environ.get("QWEN4_GATEWAY_STATE", "~/.qwen4-chats/gateway-tokens.json")
    log = os.environ.get("QWEN4_GATEWAY_LOG", "~/.qwen4-chats/gateway.log")
    host = os.environ.get("QWEN4_GATEWAY_HOST", "127.0.0.1")
    port = int(os.environ.get("QWEN4_GATEWAY_PORT", str(DEFAULT_PORT)))
    upstream = os.environ.get("QWEN4_GATEWAY_UPSTREAM", DEFAULT_UPSTREAM)
    token = os.environ.get("QWEN4_GATEWAY_TOKEN") or None
    admin = os.environ.get("QWEN4_GATEWAY_ADMIN") or None
    identity = {
        "host_id": os.environ.get("QWEN4_GATEWAY_HOST_ID", ""),
        "host_name": os.environ.get("QWEN4_GATEWAY_HOST_NAME", ""),
        "instance_id": os.environ.get("QWEN4_GATEWAY_INSTANCE_ID", ""),
        "name": os.environ.get("QWEN4_GATEWAY_INSTANCE_NAME", ""),
        "model": os.environ.get("QWEN4_GATEWAY_MODEL", ""),
    }

    if cmd == "clear-debug-logs":
        GatewayLogger(log).clear_debug()
        print("已关闭诊断模式并清除诊断日志")
        return 0
    if cmd in ("add", "list", "revoke", "enable", "disable", "status"):
        store = TokenStore(state)
        if cmd == "list":
            for it in store.list_items():
                print(f"{it['id']}  {'启用' if it['enabled'] else '禁用'}  {it['label']}"
                      f"  最近 {it['last_seen'] or '-'}")
            return 0
        if cmd == "add":
            tid, plain = store.add(" ".join(argv[1:]) or "设备")
            print(f"已生成令牌（仅显示一次）：{plain}\n设备 ID：{tid}")
            return 0
        tid = argv[1] if len(argv) > 1 else ""
        if cmd == "revoke":
            print("已吊销" if store.revoke(tid) else "设备不存在")
            return 0 if store.items else 1
        if cmd in ("enable", "disable"):
            print("已更新" if store.set_enabled(tid, cmd == "enable") else "设备不存在")
            return 0
        gw = Gateway(host, port, upstream, token, admin, state, log)
        print(json.dumps(gw.status(), ensure_ascii=False, indent=2))
        return 0
    if cmd == "serve":
        gw = Gateway(host, port, upstream, token, admin, state, log,
                     max_concurrent=int(os.environ.get("QWEN4_GATEWAY_CONCURRENT", "1")),
                     max_queue=int(os.environ.get("QWEN4_GATEWAY_QUEUE", "4")),
                     queue_timeout=float(os.environ.get("QWEN4_GATEWAY_QUEUE_TIMEOUT", "120")),
                     identity=identity)
        if token:
            print(f"接入地址：http://{host}:{port}  初始设备连接串（仅显示一次）：{gw.connect_string(token)}")
        else:
            print(f"接入地址：http://{host}:{port}  未设置 QWEN4_GATEWAY_TOKEN，请用 add 命令生成设备令牌")
        if gw.admin_generated:
            print(f"自动生成本机管理口令（仅显示一次）：{gw.admin_token}")
        else:
            print("管理页面：/admin（管理口令见 QWEN4_GATEWAY_ADMIN）")
        gw.serve()
        return 0
    print("用法：python3 -m qwen4chat.gateway serve|add|list|revoke|enable|disable|status|clear-debug-logs")
    return 2


if __name__ == "__main__":
    sys.exit(main())
