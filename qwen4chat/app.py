"""主流程：send/_dispatch 工具循环、CLI 解析、main 主循环。"""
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
from . import endpoints
from .client import _content_blank, build_messages, est_tokens, history_tokens, print_stats, read_file_block, stream
from .config import CHAT_DIR, PRESETS, state
from .lineedit import read_line
from .media import MAX_IMAGE_BYTES, _image_part_from_bytes, _load_image_part, read_clipboard_image
from .server import server_alive, server_ctx, vision_enabled
from .store import _push_history, load_input_history, load_session, save_input_history, save_session, session_path
from .tools import MAX_TOOL_ROUNDS, run_tool_call
from .ui import PROMPT, _c, dim, divider, err_, screen_setup, screen_sync, screen_teardown


def send_images(paths=None, question="", clipboard=False):
    """发送图片 + 文本问题；clipboard=True 时读取剪贴板图片。"""
    if vision_enabled() is False:
        print("当前服务为文本档（未加载视觉模块），无法处理图片。\n"
              "切换视觉档：~/tools/qwen4-stop.sh && ~/tools/qwen4-start.sh --vision")
        return
    parts = []
    if clipboard:
        try:
            raw, ext = read_clipboard_image()
        except RuntimeError as e:
            print(f"[图片不可用] {e}")
            return
        if len(raw) > MAX_IMAGE_BYTES:
            print(f"[图片不可用] 剪贴板图片过大（{len(raw) / 1048576:.1f}MB，上限 {MAX_IMAGE_BYTES // 1048576}MB）")
            return
        parts.append(_image_part_from_bytes(raw, f"image/{ext}"))
    for p in (paths or []):
        part, err = _load_image_part(p)
        if err:
            print(f"[图片不可用] {err}")
            return
        parts.append(part)
    if not parts:
        print("[图片不可用] 没有可用图片")
        return
    n_img = len(parts)
    q = (question or "").strip() or ("请描述这张图片。" if n_img == 1 else "请描述这些图片。")
    parts.append({"type": "text", "text": q})
    _dispatch(parts)


def send(text, files=None):
    if files:
        question = text or "请阅读以上文件。"
        # 给文件内容设总预算：上下文的一半，扣除已有历史与问题本身
        remaining = int(state["n_ctx"] * 0.5) - history_tokens() - est_tokens(question)
        per = max(500, remaining // len(files))
        blocks = [read_file_block(p, per) for p in files]
        blocks.append(question)
        content = "\n\n".join(blocks)
    else:
        content = text
    if not content or _content_blank(content):
        return
    _dispatch(content)


def _dispatch(content):
    start_len = len(state["history"])
    used = est_tokens(content) + history_tokens()
    n = state["n_ctx"]
    if n and used > n * 0.85:
        print(f"提示：预计 {used:,} tokens / {n:,}（{used / n * 100:.0f}%），接近上限；建议先 /compact 或 /new。")
    state["history"].append({"role": "user", "content": content})
    total_s = 0.0
    rounds = 0
    while True:
        screen_sync()  # 工具执行/确认框期间终端若被缩放，先重建滚动区再输出
        allow_tools = bool(state.get("tools", True)) and rounds < MAX_TOOL_ROUNDS
        if rounds == 0:
            divider()
        content_out, _reasoning, info = stream(build_messages(), state["thinking"], tools=allow_tools)
        total_s += info.get("total_s") or 0.0
        if info.get("error"):
            del state["history"][start_len:]
            state["retry_content"] = content
            err = info["error"] or ""
            hint = "输入已保留；重启服务后可用 /retry 重发" if "重启服务" in err else "可用 /retry 重发"
            print(err_(f"请求失败：{err}（{hint}）"))
            return
        tool_calls = info.get("tool_calls") or []
        if info.get("aborted") and tool_calls:
            tool_calls = []  # 工具参数生成到一半被中断：不执行不完整的调用
        if tool_calls and allow_tools:
            rounds += 1
            state["history"].append({
                "role": "assistant",
                "content": content_out or "",
                "tool_calls": [{"id": tc["id"], "type": "function",
                                "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                               for tc in tool_calls],
            })
            interrupted = False
            for tc in tool_calls:
                if interrupted:
                    result = "[前一个工具被用户中断，未执行]"
                else:
                    result = run_tool_call(tc)
                    if state.pop("_tool_interrupted", False):
                        interrupted = True
                state["history"].append({"role": "tool", "tool_call_id": tc["id"],
                                         "name": tc["name"], "content": result})
            if interrupted:
                state["history"].append({"role": "assistant", "content": "…[回复被中断]"})
                state["retry_content"] = None
                print_stats({"total_s": total_s, "gen_n": 0, "aborted": True})
                save_session(state["session"] or "last")
                return
            continue
        if tool_calls and not allow_tools:
            # 工具被关闭或已达轮数上限：不再执行，直接收尾
            msg = content_out.strip() or f"（工具调用已达上限 {MAX_TOOL_ROUNDS} 轮，已停止）"
            state["history"].append({"role": "assistant", "content": msg})
            state["retry_content"] = None
            info = dict(info)
            info["total_s"] = total_s
            print_stats(info)
            save_session(state["session"] or "last")
            return
        if content_out.strip():
            if info.get("aborted"):
                content_out += "\n…[回复被中断]"
            state["history"].append({"role": "assistant", "content": content_out})
            state["retry_content"] = None
            info = dict(info)
            info["total_s"] = total_s
            print_stats(info)
            save_session(state["session"] or "last")
        else:
            del state["history"][start_len:]
            state["retry_content"] = content
            print(dim("\n已中断或请求失败（输入未写入历史，可用 /retry 重发）"))
        return


def parse_cli(argv):
    from .commands import cmd_help  # 延迟导入：commands 依赖本模块的 send/_dispatch

    opts = {"load": None, "thinking": True, "tools": True, "preset": None, "system": None,
            "model": None, "bind": None, "endpoint": None}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            cmd_help()
            sys.exit(0)
        elif a in ("--load", "--session") and i + 1 < len(argv):
            opts["load"] = argv[i + 1]
            i += 2
        elif a == "--no-think":
            opts["thinking"] = False
            i += 1
        elif a == "--no-tools":
            opts["tools"] = False
            i += 1
        elif a == "--bind" and i + 1 < len(argv):
            opts["bind"] = argv[i + 1]
            i += 2
        elif a == "--endpoint" and i + 1 < len(argv):
            opts["endpoint"] = argv[i + 1]
            i += 2
        elif a in ("--preset", "--system", "--model") and i + 1 < len(argv):
            opts[a[2:]] = argv[i + 1]
            i += 2
        else:
            print(f"未知参数：{a}（--help 查看用法）")
            sys.exit(2)
    return opts


def main():
    from .commands import handle_command  # 延迟导入，避免与 commands 循环依赖

    opts = parse_cli(sys.argv[1:])
    os.makedirs(CHAT_DIR, exist_ok=True)
    if opts["bind"]:
        try:
            ep = endpoints.add_from_connect(opts["bind"])
            print(f"已绑定远端实例：{endpoints.display(ep)} [{ep['key']}]（{ep['base']}）")
        except ValueError as e:
            print(f"绑定失败：{e}")
            return
    elif opts["endpoint"]:
        try:
            endpoints.set_current(opts["endpoint"])
        except ValueError as e:
            print(f"端点切换失败：{e}（可用：{endpoints.brief()}）")
            return
    ep = endpoints.apply_current()
    load_input_history()
    state["n_ctx"] = server_ctx()
    if opts["model"]:
        state["model"] = opts["model"]
    if not opts["thinking"]:
        state["thinking"] = False
    if not opts["tools"]:
        state["tools"] = False
    if opts["system"] is not None:
        state["system"] = opts["system"]
    if opts["preset"]:
        if opts["preset"] not in PRESETS:
            print(f"未知预设：{opts['preset']}（可用：{'、'.join(PRESETS)}）")
            return
        state["system"] = PRESETS[opts["preset"]]
    print(_c("1;36", "qwen4-chat") + dim(f"  →  {config.BASE}  ·  {endpoints.display(ep)}  ")
          + _c("1", state["model"]) + dim(f"  ctx={state['n_ctx']:,}"))
    if not server_alive():
        print(err_("警告：服务未响应，请先运行 ~/tools/qwen4-start.sh（发送时会重试连接）"))
    elif vision_enabled():
        print("视觉：已启用（/img <路径> [问题] 可发送图片）")
    print(f"工具：{'已启用（/tools 查看，/tools off 关闭）' if state.get('tools', True) else '已关闭（/tools on 开启）'}")
    if opts["load"]:
        load_session(opts["load"])
    elif os.path.exists(session_path("last")):
        print("上次会话已自动保存：/load last 可恢复")
    print("输入 / 弹出命令菜单，/help 查看帮助；Shift+Enter 换行、Enter 发送；Ctrl+C 中断当前回复，Ctrl+D 退出。")
    screen_setup()
    try:
        while True:
            screen_sync()
            try:
                line = read_line(PROMPT)
            except KeyboardInterrupt:
                print("^C")
                continue
            except EOFError:
                print()
                break
            text = line.strip()
            if not text:
                continue
            _push_history(text)
            if text.startswith("/"):
                if handle_command(text) == "exit":
                    break
                continue
            try:
                send(text)
            except KeyboardInterrupt:
                print(dim("\n已中断"))
        save_input_history()
        if state["history"] or state.get("summary"):
            save_session(state["session"] or "last")
        if state.get("self_modified"):
            print(dim("提示：本次会话修改了运行中的 qwen4-chat 源码，请重新启动后使用新代码。"))
        print("bye")
    finally:
        screen_teardown()
