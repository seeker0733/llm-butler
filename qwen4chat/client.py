"""OpenAI 兼容流式请求、错误装饰、token 估算与消息组装。"""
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
from . import docs
from . import endpoints
from .config import BASE_SYSTEM, SUMMARY_PREFIX, state
from .media import IMAGE_PART_TYPES, IMAGE_TOKEN_EST
from .server import base_root
from .tools import tool_schemas
from .ui import _MdOut, clear_status, note, show_status


def content_text(content):
    """把消息 content（str 或 OpenAI 多模态 parts 列表）转成纯文本，供统计/导出/摘要使用。"""
    if isinstance(content, str):
        return content or ""
    if isinstance(content, list):
        out = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                out.append(part.get("text") or "")
            elif part.get("type") in IMAGE_PART_TYPES:
                out.append("[图片]")
        return "\n".join(out)
    return str(content or "")


def content_images(content):
    if not isinstance(content, list):
        return 0
    return sum(1 for p in content if isinstance(p, dict) and p.get("type") in IMAGE_PART_TYPES)


def est_tokens(text):
    """粗估 token：CJK 按 1 字 1 token，ASCII 按 4 字符 1 token；多模态 parts 逐项累加。"""
    if isinstance(text, list):
        total = 0.0
        for part in text:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                total += est_tokens(part.get("text") or "")
            elif part.get("type") in IMAGE_PART_TYPES:
                total += IMAGE_TOKEN_EST
        return int(total)
    return int(sum(1.0 if ord(c) > 127 else 0.25 for c in (text or "")))


def _system_parts():
    """系统层内容：内置文档规则（工具开启时）+ 用户系统提示 + 历史摘要。"""
    parts = []
    if state.get("tools", True):
        parts.append(BASE_SYSTEM)
    if state["system"]:
        parts.append(state["system"])
    if state.get("summary"):
        parts.append(SUMMARY_PREFIX + state["summary"])
    return parts


def history_tokens():
    """估算当前已占用的上下文（含内置规则、系统提示、摘要与每条消息的结构开销）。"""
    total = est_tokens(state["system"]) + est_tokens(state.get("summary") or "")
    if state.get("tools", True):
        total += est_tokens(BASE_SYSTEM)
    if _system_parts():
        total += 8
    for m in state["history"]:
        total += est_tokens(m.get("content")) + 4
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            total += est_tokens(fn.get("name") or "") + est_tokens(fn.get("arguments") or "") + 8
    return total


def _http_error_text(e):
    """把 HTTP 错误体压成一行可读信息，并对上下文超限给出提示。"""
    msg = ""
    try:
        body = e.read().decode("utf-8", "replace")
        try:
            d = json.loads(body)
            err = d.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or ""
            else:
                msg = err or d.get("message") or ""
        except Exception:
            msg = body
    except Exception:
        pass
    msg = " ".join(str(msg).split())[:300]
    return f"HTTP {e.code} {msg}".strip()


def _decorate_error(msg):
    """给服务端错误补充可操作的提示（显存不足 / 上下文超限）。"""
    low = (msg or "").lower()
    if "compute error" in low or "out of memory" in low or "insufficient memory" in low:
        return (f"{msg}（服务端计算后端已进入错误状态，通常需重启服务："
                "~/tools/qwen4-stop.sh && ~/tools/qwen4-start.sh；"
                "若为显存/内存不足，可降低上下文，如 QWEN4_CTX=32768，"
                "或限制每张图片 token：LLAMA_ARG_IMAGE_MAX_TOKENS=1024）")
    if "context" in low and ("exceed" in low or "available" in low or "too long" in low or "limit" in low):
        return f"{msg}（上下文超限：先 /compact 或 /new）"
    return msg


def stream(messages, thinking, status=True, quiet=False, tools=False):
    """流式请求；quiet=True 时不向终端输出任何内容（供 /compact 使用）；
    tools=True 时在请求里附带工具定义，并解析流式 delta.tool_calls。"""
    body = {
        "model": state["model"],
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if not thinking:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if tools:
        body["tools"] = tool_schemas()
    base, token = endpoints.request_target()
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}" if token else "Bearer local"},
    )
    content, reasoning = [], []
    tool_calls_acc = {}
    finish_reason = None
    usage = timings = None
    gen = 0
    t0 = time.monotonic()
    last_status = t0
    aborted = False
    error = None
    in_think = False
    show = not quiet
    tty = show and sys.stdout.isatty()
    md = _MdOut(sys.stdout) if tty else None
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    d = json.loads(payload)
                except Exception:
                    continue
                if d.get("usage"):
                    usage = d["usage"]
                if d.get("timings"):
                    timings = d["timings"]
                if d.get("error"):
                    err = d["error"]
                    if isinstance(err, dict):
                        error = f"服务端错误：{err.get('message') or json.dumps(err, ensure_ascii=False)}"
                    else:
                        error = f"服务端错误：{err}"
                    break
                choices = d.get("choices") or []
                if choices:
                    if choices[0].get("finish_reason"):
                        finish_reason = choices[0]["finish_reason"]
                    delta = choices[0].get("delta") or {}
                else:
                    delta = {}
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = tool_calls_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    nm = fn.get("name")
                    if nm and nm != slot["name"]:
                        slot["name"] += nm
                    if fn.get("arguments"):
                        slot["arguments"] += fn["arguments"]
                rc = delta.get("reasoning_content")
                cc = delta.get("content")
                if rc:
                    reasoning.append(rc)
                    gen += 1
                    if show:
                        if not in_think:
                            if tty:
                                sys.stdout.write("\033[2m")
                            in_think = True
                        sys.stdout.write(rc)
                        sys.stdout.flush()
                if cc:
                    content.append(cc)
                    gen += 1
                    if show:
                        if in_think:
                            # 思考结束进入正文：换行分隔，避免与思考内容粘在同一行
                            sys.stdout.write("\033[0m\n" if tty else "\n")
                            in_think = False
                        if md:
                            md.feed(cc)
                        else:
                            sys.stdout.write(cc)
                        sys.stdout.flush()
                now = time.monotonic()
                if status and tty and now - last_status >= 0.5:
                    show_status(gen, gen / max(now - t0, 1e-6))
                    last_status = now
    except KeyboardInterrupt:
        aborted = True
    except urllib.error.HTTPError as e:
        error = _http_error_text(e)
    except urllib.error.URLError as e:
        error = f"无法连接服务 {base_root()}：{e.reason}（先运行 ~/tools/qwen4-start.sh）"
    except (TimeoutError, OSError) as e:
        error = f"请求失败：{e}"
    finally:
        if show:
            if in_think:
                if tty:
                    sys.stdout.write("\033[0m")
                in_think = False
            if md:
                md.flush()
            if status and tty:
                clear_status()
            if content or reasoning:
                sys.stdout.write("\n")
            sys.stdout.flush()
    total_s = time.monotonic() - t0
    if error:
        error = _decorate_error(error)
    tool_calls = []
    for idx in sorted(tool_calls_acc):
        tc = tool_calls_acc[idx]
        if not tc["name"]:
            continue
        if not tc["id"]:
            tc["id"] = f"call_{int(time.time() * 1000) % 100000000}_{idx}"
        tool_calls.append({"id": tc["id"], "name": tc["name"], "arguments": tc["arguments"] or "{}"})
    info = {"aborted": aborted, "total_s": total_s, "gen_n": gen, "error": error,
            "finish_reason": finish_reason, "tool_calls": tool_calls}
    if usage:
        info["prompt_tokens"] = usage.get("prompt_tokens")
        info["completion_tokens"] = usage.get("completion_tokens")
    if timings:
        info["prompt_n"] = timings.get("prompt_n")
        info["prompt_ms"] = timings.get("prompt_ms")
        info["prefill_tps"] = timings.get("prompt_per_second")
        info["gen_n"] = timings.get("predicted_n") or gen
        info["decode_ms"] = timings.get("predicted_ms")
        info["decode_tps"] = timings.get("predicted_per_second")
    return "".join(content), "".join(reasoning), info


def print_stats(info):
    parts = []
    if info.get("prompt_n") and info.get("prompt_ms"):
        parts.append(f"prefill {info['prompt_n']:,} tok / {info['prompt_ms']/1000:.1f}s "
                     f"({info.get('prefill_tps') or 0:.1f} tok/s)")
    elif info.get("prompt_tokens"):
        parts.append(f"输入 {info['prompt_tokens']:,} tok")
    if info.get("gen_n"):
        if info.get("decode_ms"):
            parts.append(f"decode {info['gen_n']:,} tok / {info['decode_ms']/1000:.1f}s "
                         f"({info.get('decode_tps') or 0:.1f} tok/s)")
        else:
            parts.append(f"输出 {info['gen_n']:,} tok")
    parts.append(f"总 {info['total_s']:.1f}s")
    if info.get("aborted"):
        parts.append("已中断")
    line = "  " + " · ".join(parts)
    print(f"\033[2m{line}\033[0m" if sys.stdout.isatty() else line)


def build_messages():
    sys_parts = _system_parts()
    msgs = [{"role": "system", "content": "\n\n".join(sys_parts)}] if sys_parts else []
    msgs.extend(state["history"])
    return msgs


def _truncate_to_tokens(text, budget):
    """按 est_tokens 口径保留不超过 budget 的最长前缀，返回 (前缀, 是否截断)。"""
    acc = 0.0
    for i, ch in enumerate(text):
        acc += 1.0 if ord(ch) > 127 else 0.25
        if acc > budget:
            return text[:i], True
    return text, False


def _document_block(p, token_budget=None):
    """把二进制文档（PDF/Word/Excel/PPT 等）转成文本块，供 /file 与 send(files=…) 使用。"""
    # 先按字符上限提取（CJK 1 字≈1 token，ASCII 4 字符≈1 token，留 2 倍余量），再按 token 预算截断
    char_cap = 200_000 if token_budget is None else max(2000, int(token_budget) * 2)
    try:
        text, info = docs.extract(p, max_chars=char_cap)
    except docs.DocError as e:
        return f"[文档读取失败: {p}]\n{e}"
    truncated = bool(info.get("truncated"))
    if token_budget is not None:
        cut, cut_off = _truncate_to_tokens(text, max(200, int(token_budget)))
        if cut_off:
            text = cut
            truncated = True
    head = f"[文档: {p}｜{info['format']}｜{info['detail']}｜工具: {info['tool']}]"
    note = ""
    if truncated:
        note += "\n…（已截断：为适配上下文仅保留前面部分，可用 read_document 分段读取）"
    for h in info.get("hints") or []:
        note += f"\n注：{h}"
    return f"{head}\n```\n{text}\n```{note}"


def read_file_block(path, token_budget=None):
    p = os.path.expanduser(path)
    if not os.path.isfile(p):
        return f"[文件不存在: {path}]"
    if docs.is_document(p):
        return _document_block(p, token_budget)
    try:
        with open(p, "rb") as f:
            raw = f.read(800_000)
    except Exception as e:
        return f"[读取失败: {e}]"
    if b"\x00" in raw[:8192]:
        return f"[跳过二进制文件: {p}]"
    text = raw.decode("utf-8", "replace")[:200_000]
    note = ""
    if token_budget is not None:
        cut, truncated = _truncate_to_tokens(text, max(200, int(token_budget)))
        if truncated:
            note = f"\n…（已截断：原 {len(text):,} 字符，为适配上下文仅保留前 {len(cut):,} 字符）"
            text = cut
    return f"[文件: {p}]\n```\n{text}\n```{note}"


def _content_blank(content):
    return not content_text(content).strip() and content_images(content) == 0
