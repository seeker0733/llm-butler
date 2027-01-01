"""斜杠命令：/compact /undo /retry /ctx /args /help 等。"""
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
from .app import _dispatch, send, send_images
from .client import content_images, content_text, est_tokens, history_tokens, stream
from .config import BASE_SYSTEM, PRESETS, state
from .media import IMAGE_TOKEN_EST, _parse_img_args
from .server import base_root, cmd_args, server_ctx, vision_enabled
from .store import export_md, list_sessions, load_session, save_session
from .tools import MAX_TOOL_ROUNDS, TOOLS, _brief
from .ui import _c, _disp_width, dim, err_, note


def _build_transcript(items, cap):
    out = []
    for who, text in items:
        if len(text) > cap:
            text = text[:cap] + "…（截断）"
        out.append(f"{who}: {text}")
    return "\n\n".join(out)


def _transcript_entry(m):
    role = m.get("role")
    if role == "tool":
        return ("工具结果", content_text(m.get("content")))
    text = content_text(m.get("content"))
    tcs = m.get("tool_calls") or []
    if tcs:
        parts = []
        for tc in tcs:
            fn = tc.get("function") or {}
            parts.append(f"{fn.get('name', '?')}({_brief(fn.get('arguments', ''), 200)})")
        text = ((text + "\n") if text.strip() else "") + "[调用工具] " + "; ".join(parts)
    return ("用户" if role == "user" else "助手", text)


def compact():
    if len(state["history"]) < 2:
        print(dim("(历史太短，无需压缩)"))
        return
    n_msgs = len(state["history"])
    items = [_transcript_entry(m) for m in state["history"]]
    head = ("已有摘要：\n" + state["summary"] + "\n\n") if state.get("summary") else ""
    instr = ("请把以下对话压缩成简洁摘要，保留关键事实、决定、待办和未解决的问题，"
             "用中文分条列出，不要遗漏重要结论：\n\n")
    budget = max(2000, int(state["n_ctx"] * 0.7))
    cap = 4000
    while True:
        transcript = head + _build_transcript(items, cap)
        if est_tokens(instr + transcript) <= budget or cap <= 200:
            break
        cap = max(200, cap * 3 // 4)
    # 仍超预算：丢最旧的消息，保最新的
    while items and est_tokens(instr + head + _build_transcript(items, cap)) > budget:
        items.pop(0)
    prompt = instr + head + _build_transcript(items, cap)
    print(dim(f"(正在压缩历史：{n_msgs} 条 → 摘要…)"))
    summary, _, info = stream([{"role": "user", "content": prompt}], False, status=False, quiet=True)
    if info.get("error"):
        print(err_(f"压缩失败：{info['error']}，历史未变"))
        return
    if info.get("aborted"):
        print(dim("(压缩已中断，历史未变)"))
        return
    if not summary.strip():
        print(dim("(压缩失败，历史未变)"))
        return
    state["summary"] = summary.strip()
    state["history"] = []
    state["retry_content"] = None
    note(f"已压缩为摘要（{len(state['summary'])} 字，原 {n_msgs} 条消息已归档进摘要）")
    save_session(state["session"] or "last")


def do_undo():
    removed = 0
    while state["history"] and state["history"][-1]["role"] != "user":
        state["history"].pop()
        removed += 1
    if state["history"]:
        state["history"].pop()
        removed += 1
    state["retry_content"] = None
    if not removed:
        print(dim("(没有可撤销的消息)"))
        return
    note(f"已撤销 {removed} 条消息，剩余 {len(state['history'])} 条")
    save_session(state["session"] or "last")


def do_retry():
    content = state.pop("retry_content", None)
    if content is None:
        if state["history"] and state["history"][-1]["role"] == "user":
            content = state["history"].pop()["content"]
        elif len(state["history"]) >= 2 and state["history"][-1]["role"] == "assistant" \
                and state["history"][-2]["role"] == "user":
            state["history"].pop()
            content = state["history"].pop()["content"]
    if content is None:
        print(dim("(没有可重试的消息)"))
        return
    print(dim("(重试上一条…)"))
    _dispatch(content)


def _probe_alias():
    """切换实例后从 /props 读取 model_alias；失败返回 None（保留原模型名）。"""
    try:
        with urllib.request.urlopen(base_root() + "/props", timeout=2) as r:
            return json.load(r).get("model_alias") or None
    except Exception:
        return None


def _cmd_model(arg):
    """/model 唯一切换入口：参数匹配端点/实例时切换真实实例并重探 ctx/视觉；
    不匹配任何端点时视为模型名（兼容旧行为）。"""
    ep = None
    if arg:
        try:
            ep = endpoints.resolve(arg)
        except ValueError as e:
            print(f"切换失败：{e}")
            return
    if arg and ep:
        try:
            ep = endpoints.set_current(arg)
        except ValueError as e:
            print(f"切换失败：{e}")
            return
        state["n_ctx"] = server_ctx()
        alias = _probe_alias()
        if alias:
            state["model"] = alias
        v = vision_enabled()
        vtxt = f" · 视觉{'开' if v else '关'}" if v is not None else ""
        print(f"实例 → {endpoints.display(ep)} [{ep['key']}] · {ep['base']}")
        print(f"模型：{state['model']} · ctx {state['n_ctx']:,}{vtxt}")
        return
    if arg:
        state["model"] = arg
        note(f"模型 → {arg}")
        return
    cur = endpoints.current()
    print(f"实例：{endpoints.display(cur)} [{cur['key']}] · {cur['base']} · 模型：{state['model']}")
    eps = endpoints.list_all()
    if len(eps) > 1 or cur["key"] != "local":
        print("可用端点：")
        for e in eps:
            mark = _c("1;32", " ← 当前") if e["key"] == cur["key"] else ""
            print(f"  · {endpoints.display(e)} [{e['key']}]{mark}")
    print(dim("切换实例：/model <端点>（用途名 / 实例 ID / host:port）；仅改模型名：/model <模型名>"))


def cmd_ctx():
    used = history_tokens()
    n = state["n_ctx"]
    pct = used / n * 100 if n else 0
    v = vision_enabled()
    vtxt = "开" if v else ("关" if v is False else "未知")
    imgs = sum(content_images(m["content"]) for m in state["history"])
    color = "1;32" if pct < 60 else ("1;33" if pct < 85 else "1;31")
    fill = min(10, int(pct // 10))
    bar = "█" * fill + "░" * (10 - fill)
    print(f"上下文：{_c(color, bar)} {pct:.1f}% · 约 {used:,} / {n:,} tokens · 剩余约 {max(n - used, 0):,}")
    print(f"消息数：{len(state['history'])} · 历史摘要：{'有' if state.get('summary') else '无'} · "
          f"系统提示：{'有' if state['system'] else '无'} · "
          f"思考：{'开' if state['thinking'] else '关'} · 视觉：{vtxt} · "
          f"工具：{'开' if state.get('tools', True) else '关'} · 模型：{state['model']}")
    if imgs:
        print(f"图片：{imgs} 张（按每张 {IMAGE_TOKEN_EST:,} tokens 估算，实际以服务端 usage 为准）")
    if pct >= 80:
        print("提示：接近上限，建议 /compact 压缩历史或 /new 开新会话。")


def cmd_docs():
    """打印文档读取环境体检：每种格式当前用什么工具、缺什么、安装命令。"""
    items = docs.probe()
    print(f"文档读取环境（解释器：{sys.executable}）")
    for it in items:
        if it["status"] == "ok":
            mark = _c("1;32", "✅ 可用")
            how = f"专用工具：{docs.TOOL_LABEL.get(it['best'], it['best'])}"
        elif it["status"] == "fallback":
            mark = _c("1;33", "⚠️ 兜底")
            how = "内置兜底：" + "、".join(it["fallback"])
        else:
            mark = _c("1;31", "❌ 缺失")
            how = "没有可用工具"
        print(f"  {mark}  {it['label']}{' ' * max(1, 9 - _disp_width(it['label']))}{it['exts']:<22} {how}")
        if it["status"] == "fallback" and it["install"]:
            print(f"         可选增强：{'；'.join(it['install'])}")
        elif it["status"] == "missing" and it["install"]:
            print(f"         安装命令：{'；'.join(it['install'])}")
        if it["note"]:
            print(f"         说明：{it['note']}")
    print("提示：缺库时模型调用 read_document 会收到安装命令，告知你并弹确认框后可用 run_command 安装并重试；"
          "也可直接运行上面的命令安装，安装后无需重启（每次调用都会重新探测）。")


def cmd_help():
    print("""用法：qwen4-chat.py [--load 名字] [--preset 名字] [--no-think] [--no-tools] [--system 文本] [--model 名字]
                [--endpoint 端点] [--bind 连接串]

命令：
  /new [名字]        新会话（清空历史与摘要）
  /save [名字]       保存当前会话到 ~/.qwen4-chats/<名字>.json（Q4C1 非明文格式）
  /load [名字]       加载会话（不带名字则列出）
  /list              列出已保存的会话
  /system [文本]     查看 / 设置系统提示（/system clear 清除）
  /preset [名字]     应用系统提示预设：code / review / translate / explain
  /file <路径> [问题] 把文件内容加入对话并提问（路径含空格用引号；文本与 PDF/Word/Excel/PPT 均可）
  /img [路径…] [问题] 发送图片提问（需视觉档）；不带参数或 --clip 读取剪贴板图片
  /docs              检查文档读取工具（PDF/Word/Excel/PPT）并给出安装建议
  /tools [on|off]    查看 / 开关工具调用（read_file、read_document、table、list_dir、search_text、fetch_url、ask_user、write_file、run_command）
  /paste             多行粘贴输入，单独一行 .end 结束并发送
  /compact           把当前历史压缩成摘要（摘要进 system 层，省上下文）
  /undo              撤销最近一轮（用户提问 + 助手回复）
  /retry             重发上一条提问（请求失败或中断后也可用）
  /ctx               查看上下文用量（估算）与开关状态
  /args              查看服务端启动参数（PID、启动命令、关键参数、模型信息）
  /think             开 / 关思考
  /model [名字]      查看 / 切换实例或模型（匹配端点/实例名时切换真实实例并重探 ctx/视觉；
                     不匹配时视为模型名，兼容旧行为）
  /export [路径]     导出当前会话为 Markdown（明文）
  /help              显示本帮助
  /exit              退出（当前会话自动保存为 last 或已命名会话）
交互：输入 / 即时弹出命令菜单（继续输入按前缀过滤，↑↓ 选择菜单项，回车执行/填入参数）；
      Tab 补全命令/预设/会话名/路径；Ctrl+C 中断当前回复（不退出）；Ctrl+D 退出；
      上下键翻历史输入（菜单未打开时）；支持括号粘贴多行。
多行输入：Enter 提交；Shift+Enter / Alt(Option)+Enter / Ctrl+J 换行。行编辑器启动时自动启用
      kitty 键盘协议（flag 1），Ghostty/kitty/WezTerm/iTerm2/Warp 等会把 Shift+Enter 报为独立序列；
      不支持该协议的终端（如 Terminal.app）可用 Ctrl+J、Option+Enter 或行尾 \\ + Enter 续行。
工具：模型可自动调用 read_file / read_document / table（汇总免确认、导出需确认） / list_dir / search_text / fetch_url /
      ask_user（免确认）与 write_file / run_command（执行前弹出确认框：1 允许本次 / 2 本会话总是允许 / 3 拒绝并说明原因；
      ↑↓ 或数字键选择、Enter 确认、Esc 取消，也可按 y/a/n 直选）。确认框第一行显示模型填写的
      purpose（目的）；write_file 写入前显示着色 unified diff，原文件自动备份到
      ~/.qwen4-chats/backups/（每目标保留 20 份），写入后做语法检查（.py/.sh/.bash/.zsh/.json/.toml），
      失败自动回滚；run_command 命中安装类命令（pip/brew/npm/conda 等 install）或命令偏长/含多个
      子命令时加黄色警告；输出超过 2000 字符会提醒模型先提炼再回答；拒绝后要求模型解释并给替代方案；
      ask_user 用于向用户提 2-4 个选项的选择题；/tools off 可关闭。
文档：read_document 把 PDF/Word/Excel/PPT 等转成文本：优先专用库，缺库用内置 zip/XML 兜底，
      再缺就返回带安装命令的错误（模型告知你，经同意后用 run_command 安装并重试）；/docs 体检。
表格：你只用自然语言说需求（如「按月份汇总北京地区金额并存成新表」），
      参数与操作由模型内部生成，无需输入代码或字段名；求和/均值/计数/筛选/分组/导出用 table
      （别让模型读原文心算），看 PDF/Word/PPT 或浏览原文明细用 read_document；
      支持 .csv/.tsv/.xlsx/.xlsm/.ods/.xls（.xls 需 LibreOffice）；导出只写新文件、弹确认框，不覆盖原表。
环境变量：QWEN4_URL / QWEN4_MODEL / QWEN4_CHAT_DIR / QWEN4_INPUT_HIST=1（加密保存输入历史）。""")


def handle_command(line):
    parts = line[1:].split(None, 1)
    cmd = parts[0] if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd in ("exit", "quit"):
        return "exit"
    if cmd in ("help", "h", "?"):
        cmd_help()
    elif cmd == "new":
        state["history"].clear()
        state["summary"] = ""
        state["retry_content"] = None
        state["session"] = arg or None
        note(f"新会话{'「' + arg + '」' if arg else ''}")
    elif cmd == "think":
        state["thinking"] = not state["thinking"]
        note(f"思考 {'开' if state['thinking'] else '关'}")
    elif cmd == "system":
        if not arg:
            print("系统提示：" + (state["system"] or "(空)"))
            print(dim("（工具开启时还会自动附加内置的文档读取规则，见 /help 文档一节）"))
        elif arg == "clear":
            state["system"] = ""
            note("已清除系统提示")
        else:
            state["system"] = arg
            note("已设置系统提示")
    elif cmd == "preset":
        if not arg or arg not in PRESETS:
            print("预设：" + "、".join(PRESETS) + "（用法：/preset code）")
        else:
            state["system"] = PRESETS[arg]
            note(f"已应用预设 {arg}")
    elif cmd == "ctx":
        cmd_ctx()
    elif cmd in ("args", "info"):
        cmd_args()
    elif cmd == "compact":
        compact()
    elif cmd == "undo":
        do_undo()
    elif cmd == "retry":
        do_retry()
    elif cmd == "model":
        _cmd_model(arg)
    elif cmd == "save":
        print(f"已保存：{save_session(arg or state['session'] or 'last')}")
    elif cmd == "load":
        if not arg:
            list_sessions()
        else:
            load_session(arg)
    elif cmd == "list":
        list_sessions()
    elif cmd == "export":
        export_md(state["session"] or "last", arg or None)
    elif cmd == "file":
        if not arg:
            print("用法：/file <路径> [问题]")
        else:
            path, q = arg, ""
            if not os.path.exists(os.path.expanduser(arg)):
                bits = arg.rsplit(None, 1)
                if len(bits) == 2 and os.path.exists(os.path.expanduser(bits[0])):
                    path, q = bits[0], bits[1]
                else:
                    try:
                        sp = shlex.split(arg)
                    except ValueError:
                        sp = []
                    if sp and os.path.exists(os.path.expanduser(sp[0])):
                        path, q = sp[0], " ".join(sp[1:])
            send(q, files=[path])
    elif cmd in ("img", "image"):
        paths, q, clip, err = _parse_img_args(arg)
        if err:
            print(err)
        else:
            send_images(paths, q, clipboard=clip)
    elif cmd == "docs":
        cmd_docs()
    elif cmd == "tools":
        if arg in ("on", "off"):
            state["tools"] = arg == "on"
            note(f"工具调用 {'开' if state['tools'] else '关'}")
        elif arg:
            print("用法：/tools [on|off]")
        else:
            print(f"工具调用：{'开' if state.get('tools', True) else '关'}"
                  f" · 最多自动调用 {MAX_TOOL_ROUNDS} 轮")
            for name, spec in TOOLS.items():
                cf = spec.get("confirm")
                mark = "按需确认" if callable(cf) else ("需确认" if cf else "免确认")
                print(f"  {name:<13} {spec.get('label', '')}（{mark}）")
    elif cmd == "paste":
        print(dim("(粘贴多行内容，单独一行 .end 结束并发送)"))
        lines = []
        while True:
            try:
                ln = input("…> ")
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if ln.strip() == ".end":
                break
            lines.append(ln)
        text = "\n".join(lines)
        if text.strip():
            send(text)
    else:
        print(err_(f"未知命令：/{cmd}（/help 查看命令）"))
    return "handled"
