"""配置常量与全局状态（环境变量、预设、命令表、会话 state）。"""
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


DEFAULT_BASE = os.environ.get("QWEN4_URL", "http://127.0.0.1:8080/v1")

# 运行时可被 endpoints.set_current() 切换为远端实例地址；
# 引用方一律经 config.BASE 动态读取，不要 from .config import BASE（会在导入期固化）。
BASE = DEFAULT_BASE


MODEL = os.environ.get("QWEN4_MODEL", "qwen4-35b-a3b-abliterated")


CHAT_DIR = os.environ.get("QWEN4_CHAT_DIR") or os.path.join(os.path.expanduser("~"), ".qwen4-chats")


PRESETS = {
    "code": "你是资深软件工程师。回答用中文，先给结论再解释；代码完整可运行，注明关键假设。",
    "review": "你是严格的代码审查员。按严重程度（Critical/Important/Minor）列出问题，每条给出修复建议；没有问题时明确说没有。",
    "translate": "你是专业翻译。只输出译文，不解释、不添加前后缀；保持原文格式。",
    "explain": "你是技术讲师。用简洁中文解释概念，先一句话定义，再给一个具体例子。",
}


COMMANDS = ("new", "save", "load", "list", "system", "preset", "file", "img", "docs", "tools", "paste",
            "compact", "ctx", "args", "think", "model", "export", "undo", "retry", "help", "exit")


SUMMARY_PREFIX = "[此前对话摘要]\n"


BASE_SYSTEM = (
    "【工具选型规则】\n"
    "- 涉及表格的数值计算（求和/均值/计数/极值）、按列筛选、分组统计、导出汇总表：一律用 table，"
    "不管表大小，绝不用 read_document 读原文再自己心算。\n"
    "- 看 PDF/Word/PPT/RTF/ODT 内容，或确实要浏览表格原文明细/备注（不做计算）：用 read_document；"
    "纯文本 CSV 只想瞄一眼前几行可用 read_file。\n"
    "- 表格格式：.csv/.tsv/.xlsx/.xlsm/.ods 可直接读；.xls 需本机 LibreOffice 转成 .xlsx 后读，"
    "缺转换器时告诉用户安装命令或请其另存为 .xlsx/.csv，不要编造数据。\n"
    "\n【表格汇总规则（table）】\n"
    "- 用户只用自然语言提需求（如「按月份汇总北京地区的金额，再把结果存成新表」）；"
    "filters/agg/group_by/output/operation 等参数全部由你自行翻译填写，属于内部调用细节："
    "绝不要把参数语法、JSON 或 operation 名称发给用户，也不要让用户填参数或照抄示例；"
    "口径确实不明时用 ask_user 给 2-4 个中文选项让用户选。\n"
    "- 三步流程：① overview 看表头/列概况 → ② query 筛选与分组汇总 → ③ 需要留文件时才 export。\n"
    "- 内部参数示例（仅你使用，不展示给用户）：filters='地区=北京; 金额>1000' 或 "
    "[{'column':'金额','op':'>','value':'1000'}]；group_by='月份'、"
    "agg={'金额': ['sum','avg'], '*': 'count'}；"
    "export 需 output='新文件.xlsx' 与 purpose='一句话目的'（只写新文件、不覆盖原表，会弹确认框）。\n"
    "- 结果先用中文说明口径（按哪列分组、筛掉哪些行、有无非数值被忽略），再给结论。\n"
    "\n【文档读取规则】\n"
    "- 读取 PDF、Word(.docx/.doc)、PPT(.pptx/.ppt)、RTF/ODT 等非表格文档，或需要浏览表格原文明细时，"
    "必须调用 read_document 工具（它会把文档转成文本）；不要用 read_file 读二进制文档，也不要只凭文件名猜测内容。\n"
    "- 如果 read_document 返回缺少依赖或安装提示：先用中文告诉用户缺什么、需要执行哪条安装命令，"
    "征得用户同意后用 run_command 执行该安装命令（会弹出确认框），安装成功后再次调用 read_document 重试。\n"
    "- 用户拒绝安装或安装失败时，说明当前只能做到哪一步（例如内置 zip/XML 兜底），不要编造文档内容。\n"
    "- 兜底解析结果可能不完整（缺备注、合并单元格、文本框等）时如实说明局限；扫描件/图片型 PDF 提取不到文本时"
    "说明原因并给出 OCR 建议。\n"
    "\n【交互规则】\n"
    "- 工具参数（JSON、字段名、命令语法）都是内部实现细节：用户只用自然语言交流，"
    "不要要求用户填参数、写代码或照抄示例；需要澄清时用 ask_user 给中文选项。\n"
    "- 调用 run_command / write_file 时用 purpose 说明目的（查什么、改什么、为什么）；先探测最小信息。\n"
    "- 一次只做一件事：多个检查拆成多条短命令逐条确认，不要塞进一条长 shell。\n"
    "- 工具输出先消化成中文结论再回答，不要原样粘贴大段原始输出或符号。\n"
    "- 信息不足或需求含糊时用 ask_user 给 2-4 个选项（各自说明做法与代价），不要抛开放式问题。\n"
    "- 失败或被拒绝后不要硬来：先解释原因、给替代方案或询问用户；同一目的最多尝试 2 次。\n"
)


state = {
    "history": [],        # [{"role": "user"|"assistant", "content": str}]
    "summary": "",        # /compact 生成的历史摘要（拼进 system 层，不占 user/assistant 交替位）
    "system": "",         # 系统提示
    "thinking": True,
    "session": None,      # 当前会话名
    "model": MODEL,
    "n_ctx": 98304,
    "retry_content": None,  # 最近一条未成功写入历史的用户输入，供 /retry 重发
    "tools": True,          # 是否启用工具/函数调用（/tools on|off）
    "tool_allow": set(),    # 本会话内选择"总是允许"的工具名（不持久化）
}


ARG_COMMANDS = ("system", "preset", "file", "img", "save", "load", "export", "model", "tools")


COMMAND_DESC = {
    "new": "新会话（清空历史与摘要）",
    "save": "保存当前会话",
    "load": "加载会话（不带名字则列出）",
    "list": "列出已保存的会话",
    "system": "查看 / 设置系统提示（clear 清除）",
    "preset": "应用系统提示预设（code/review/translate/explain）",
    "file": "把文件或文档加入对话并提问（PDF 等）",
    "img": "发送图片提问（无参数读取剪贴板）",
    "docs": "检查文档读取工具与安装建议",
    "tools": "查看 / 开关工具调用",
    "paste": "多行粘贴输入（单独一行 .end 结束）",
    "compact": "把历史压缩成摘要",
    "ctx": "查看上下文用量与开关状态",
    "args": "查看服务端启动参数",
    "think": "开 / 关思考",
    "model": "查看 / 切换实例或模型",
    "export": "导出会话为 Markdown",
    "undo": "撤销最近一轮",
    "retry": "重发上一条提问",
    "help": "显示帮助",
    "exit": "退出",
}


ARG_DESC = {
    "-m": "模型文件", "--model": "模型文件",
    "--alias": "模型别名",
    "-c": "上下文长度", "--ctx-size": "上下文长度",
    "-ngl": "GPU 层数", "--n-gpu-layers": "GPU 层数",
    "-fa": "Flash Attention", "--flash-attn": "Flash Attention",
    "-np": "并行槽位", "--parallel": "并行槽位",
    "-ot": "张量卸载规则", "--override-tensor": "张量卸载规则",
    "-ctk": "K 缓存类型", "--cache-type-k": "K 缓存类型",
    "-ctv": "V 缓存类型", "--cache-type-v": "V 缓存类型",
    "--cache-ram": "内存 prompt 缓存上限(MB)",
    "--cache-disk": "磁盘 prompt 缓存目录",
    "--cache-disk-max-size": "磁盘缓存上限(MB)",
    "--cache-disk-min-tokens": "磁盘缓存最小 token",
    "--temp": "温度", "--top-p": "top-p", "--top-k": "top-k", "--min-p": "min-p",
    "--no-reasoning-preserve": "不保留思考内容",
    "--jinja": "使用 Jinja 模板",
    "--host": "监听地址", "--port": "端口",
    "-t": "线程数", "--threads": "线程数",
    "-b": "批大小", "--batch-size": "批大小",
    "-ub": "微批大小", "--ubatch-size": "微批大小",
    "--mmproj": "视觉投影文件", "--no-mmproj": "禁用视觉投影",
    "--no-mmproj-offload": "视觉投影不卸载到 GPU",
    "-s": "随机种子", "--seed": "随机种子",
    "--repeat-penalty": "重复惩罚", "--presence-penalty": "存在惩罚",
    "--frequency-penalty": "频率惩罚", "--repeat-last-n": "重复惩罚窗口",
    "-n": "最大生成 token", "--n-predict": "最大生成 token",
    "--reasoning-budget": "思考预算",
    "--log-file": "日志文件", "--log-verbosity": "日志级别",
}
