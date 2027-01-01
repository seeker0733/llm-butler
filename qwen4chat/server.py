"""llama-server 探测（/props /health）、启动参数读取（/args）。"""
import base64
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import textwrap
import time
import unicodedata
import urllib.error
import urllib.request
import zlib
from . import config
from .config import ARG_DESC, state


def base_root():
    b = config.BASE.rstrip("/")
    return b[:-3] if b.endswith("/v1") else b


def server_ctx():
    try:
        with urllib.request.urlopen(base_root() + "/props", timeout=2) as r:
            d = json.load(r)
        n = (d.get("default_generation_settings") or {}).get("n_ctx")
        return int(n) if n else 98304
    except Exception:
        return 98304


def server_alive():
    try:
        with urllib.request.urlopen(base_root() + "/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def vision_enabled():
    """/props 的 modalities.vision：True 开 / False 关 / None 查询失败。"""
    try:
        with urllib.request.urlopen(base_root() + "/props", timeout=2) as r:
            d = json.load(r)
        return bool((d.get("modalities") or {}).get("vision"))
    except Exception:
        return None


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _server_cmdline():
    """返回 (pid, argv)：优先读 qwen4.pid + qwen4.cmd（启动脚本记录），失效时用 ps/pgrep 兜底。"""
    pidfile = os.path.expanduser("~/tools/qwen4.pid")
    cmdfile = os.path.expanduser("~/tools/qwen4.cmd")
    pid = None
    try:
        with open(pidfile) as f:
            pid = int(f.read().strip())
    except Exception:
        pass
    if pid and _pid_alive(pid) and os.path.isfile(cmdfile):
        try:
            with open(cmdfile) as f:
                argv = [ln.strip() for ln in f if ln.strip()]
            if argv:
                return pid, argv
        except Exception:
            pass
    pids = []
    if pid and _pid_alive(pid):
        pids.append(pid)
    try:
        out = subprocess.run(["pgrep", "-f", "llama-server"], capture_output=True, text=True, timeout=2).stdout
        pids += [int(x) for x in out.split() if x.isdigit()]
    except Exception:
        pass
    seen = set()
    for p in pids:
        if p in seen:
            continue
        seen.add(p)
        try:
            r = subprocess.run(["ps", "-p", str(p), "-o", "args="], capture_output=True, text=True, timeout=2)
            cmd = r.stdout.strip()
        except Exception:
            continue
        if not cmd:
            continue
        argv = cmd.split()
        if "llama-server" in os.path.basename(argv[0]) or any("llama-server" in a for a in argv[:2]):
            return p, argv
    return None, None


def cmd_args():
    props = None
    try:
        with urllib.request.urlopen(base_root() + "/props", timeout=2) as r:
            props = json.load(r)
    except Exception:
        pass
    pid, argv = _server_cmdline()
    if props is None and not argv:
        print(f"服务未运行：{base_root()} 无响应，也找不到 llama-server 进程。")
        return
    if props is not None:
        g = props.get("default_generation_settings") or {}
        mod = props.get("modalities") or {}
        vision = "开" if mod.get("vision") else "关"
        print(f"服务：运行中" + (f" · PID {pid}" if pid else "") +
              (f" · 构建 {props.get('build_info')}" if props.get("build_info") else ""))
        print(f"模型：{props.get('model_alias', '-')}" +
              (f" · {props.get('model_ftype')}" if props.get("model_ftype") else ""))
        if props.get("model_path"):
            print(f"文件：{props['model_path']}")
        print(f"上下文：{g.get('n_ctx', state['n_ctx']):,} · 槽位：{props.get('total_slots', '-')} · 视觉：{vision}")
    else:
        print(f"服务：/props 无响应，仅显示进程命令行" + (f" · PID {pid}" if pid else ""))
    if argv:
        print("启动命令：")
        for ln in textwrap.wrap(" ".join(argv), width=max(60, shutil.get_terminal_size((80, 24)).columns - 2),
                                break_long_words=True, break_on_hyphens=False):
            print("  " + ln)
        print("关键参数：")
        i = 1
        while i < len(argv):
            tok = argv[i]
            if not tok.startswith("-"):
                i += 1
                continue
            if "=" in tok:
                flag, val = tok.split("=", 1)
            else:
                flag = tok
                if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                    val = argv[i + 1]
                    i += 1
                else:
                    val = "开"
            desc = ARG_DESC.get(flag)
            if desc:
                print(f"  {desc} {flag}: {val}")
            i += 1
