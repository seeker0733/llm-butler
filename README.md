# qwen4-chat

面向本地 `llama-server`（llama.cpp）的终端聊天 / 轻量 agent 客户端。单进程、纯 Python 标准库、零第三方依赖：流式对话、思考过程、Markdown 轻量渲染、工具调用（读写文件 / 读 PDF·Word·Excel·PPT 文档 / 搜索 / 抓网页 / 执行命令）、图片输入、多行输入与命令菜单、加密会话存储，以及 Claude Code 风格的确认框与写入安全（diff 预览、自动备份、语法检查、失败自动回滚）。

最初是一个几十行的聊天脚本，现在是一个约 4200 行、拆成 11 个模块、带 241 项回归测试的小型工程。配套的启动 / 停止 / 统计 / 内存 / Claude Code 桥接脚本也一并放在 `scripts/` 下。

## 功能特性

- **流式对话**：OpenAI 兼容 `/v1/chat/completions`，SSE 流式输出；思考内容（`reasoning_content`）暗色显示并与正文自动换行分隔；TTY 下 `## 标题` 青色加粗、`**粗体**` 加粗、`` `代码` `` 黄色；底部状态栏显示生成速度（DECSTBM 滚动区，不卷入正文）。
- **上下文管理**：`/ctx` 用量估算、接近上限发送前告警、`/compact` 把历史压成摘要（进 system 层）、`/undo` 撤销一轮、`/retry` 重发（失败或中断时输入不丢）、`/export` 导出 Markdown。
- **会话存储**：`~/.qwen4-chats/<名字>.json`，Q4C1 非明文（zlib + 大整数 XOR + base64）格式，权限 0600；兼容旧版明文会话与旧版按行输入历史。
- **工具调用**：`read_file` / `read_document` / `list_dir` / `search_text` / `fetch_url` / `ask_user`（免确认）与 `write_file` / `run_command`（确认后执行）；单轮最多自动调用 8 轮，超过后强制文本收尾；流式 `delta.tool_calls` 分片自动拼接；中断工具调用后剩余调用标记为未执行。
- **交互规则**：内置系统提示要求模型调用 `run_command` / `write_file` 时用 `purpose` 说明目的、一次只做一件事、工具输出先提炼成中文结论再回答、信息不足时用 `ask_user` 给 2–4 个选项、失败或被拒绝后不硬来（先解释并给替代方案）；`ask_user` 复用确认框的 ↑↓/数字键选择器；拒绝回传模板明确要求不要立即换命令重试同一目的；`run_command` 输出超过 2000 字符附“请先提炼”提醒。
- **文档读取**：`read_document` 把 PDF / Word(.docx/.doc) / Excel(.xlsx/.xls) / PPT(.pptx/.ppt) / RTF / ODT 转成文本——优先专用库（PyMuPDF、pdfplumber、pypdf、pdftotext、python-docx、openpyxl、python-pptx），缺库时用内置 `zipfile` + XML 解析 OOXML 兜底，旧格式走 macOS `textutil` 或 `libreoffice`；完全没有工具时返回带安装命令的错误，模型会告知你、经确认框同意后用 `run_command` 安装并重试；`/docs` 可随时体检；`/file` 也支持文档。
- **CC 风格确认框**：带颜色的边框展示命令或 unified diff；编号选项 `1. 允许本次 / 2. 本会话总是允许 / 3. 拒绝并说明原因`；`↑↓` 或数字键选择、`Enter` 确认、`Esc` 取消，兼容 `y/a/n`；选 3 可填写拒绝原因并回传模型；非交互环境默认拒绝；`run_command` 命中安装类命令（`pip`/`brew`/`npm`/`conda` 等 `install`）时加黄色警告。
- **写入安全**：写前备份到 `~/.qwen4-chats/backups/`（每个目标保留最近 20 份，路径哈希区分同名文件）；临时文件 + `fsync` + `os.replace` 原子写入并保留权限；写入后按扩展名做语法检查（`.py`、`.sh`/`.bash`、`.zsh`、`.json`、`.toml`，无扩展名脚本按 shebang 识别），不通过自动回滚并把错误回传模型；修改正在运行的 qwen4-chat 自身时确认框、工具结果、退出时三处提醒重启。
- **图片输入**：`/img <路径…> [问题]`，无参数或 `--clip` 读取剪贴板图片（macOS 用 osascript/sips，Linux 用 pngpaste/wl-paste/xclip）；文本档服务会明确拒绝并提示切换。
- **输入体验**：自绘行编辑器，支持 UTF-8、左右/Home/End/退格/Delete、Ctrl+A/E/K/U/W、`↑↓` 历史、Tab 补全（命令/预设/会话名/路径）、括号粘贴、`/` 即时命令菜单（前缀过滤、菜单内 `↑↓` 选择、回车执行或填入参数）。
- **多行输入**：启动时自动启用 kitty 键盘协议（flag 1），Ghostty / kitty / WezTerm / iTerm2 / Warp 下 `Shift+Enter`、`Option+Enter`、`Ctrl+Enter` 换行，`Enter` 提交；不支持该协议的终端可用 `Ctrl+J`、`Option+Enter` 或行尾 `\` + `Enter` 续行。历史以 JSON 数组保存，多行输入可完整取回。
- **错误可读**：服务端 SSE `error` 负载、HTTP 错误体、连接失败分别给出真实原因与可操作提示（重启服务 / `/compact` / 降低上下文等）。

## 目录结构

```text
qwen4-chat/
├── qwen4-chat.py           # 入口（转发到 qwen4chat 包）
├── qwen4chat/
│   ├── __init__.py         # 版本号
│   ├── config.py           # 环境变量、预设、命令表、全局 state
│   ├── ui.py               # 颜色、Markdown 渲染、滚动区/状态栏、显示宽度
│   ├── store.py            # 会话与输入历史（Q4C1 加密）、导出
│   ├── server.py           # /props /health 探测、/args 启动参数
│   ├── client.py           # 流式请求、错误装饰、token 估算、消息组装
│   ├── media.py            # 图片路径/剪贴板读取、image_url 编码
│   ├── tools.py            # 8 个工具、确认框、备份/原子写/语法检查/回滚
│   ├── docs.py             # 文档转文本（PDF/Word/Excel/PPT）、多级兜底、环境体检
│   ├── lineedit.py         # TTY 行编辑器（菜单、补全、历史、多行、kitty 协议）
│   ├── commands.py         # 斜杠命令、compact/undo/retry
│   └── app.py              # send/_dispatch 工具循环、CLI 解析、main
├── scripts/
│   ├── qwen4-start.sh      # 启动 llama-server（默认文本档 96K；--vision 视觉档 64K）
│   ├── qwen4-stop.sh       # 停止服务
│   ├── qwen4-vstart.sh     # 等价于 qwen4-start.sh --vision
│   ├── qwen4-cc.sh         # 用本地 Qwen4 启动 Claude Code（对齐上下文窗口）
│   ├── qwen4-stat.sh       # 从日志统计最近请求速度 / token
│   └── qwen4-mem.sh        # macOS 内存 / swap 速览
├── tests/                  # 241 项回归测试（unittest + pty + mock SSE + 迷你 VT）
├── qwen4-chat-手册.md      # 详细使用手册
├── LICENSE                 # MIT
└── README.md
```

## 快速开始

依赖：Python 3.10+（在 3.13 上测试；仅用标准库），macOS / Linux 终端。Windows 未验证。

1. 准备 llama.cpp 与模型（默认路径可按下方环境变量改写）：

```sh
# 默认约定（都可被环境变量覆盖）
#   llama-server: ~/tools/llama.cpp/llama-server
#   主模型:       ~/gguf/Qwen4-35B-A3B-abliterated-UD-IQ4_XS-00001-of-00002.gguf
#   视觉投影:     ~/gguf/mmproj-BF16.gguf（仅视觉档需要）
```

2. 启动服务（默认文本档，不加载视觉，约 96K 上下文）：

```sh
./scripts/qwen4-start.sh              # 文本档（默认）
./scripts/qwen4-start.sh --vision     # 视觉档（多占约 1GB，默认 64K 上下文）
./scripts/qwen4-stop.sh               # 停止
```

3. 启动聊天客户端：

```sh
./qwen4-chat.py
./qwen4-chat.py --preset code --load last
```

4. 可选：让 Claude Code 走本地服务：

```sh
./scripts/qwen4-cc.sh
```

## 常用命令

| 命令 | 说明 |
|---|---|
| `/new [名字]`、`/save [名字]`、`/load [名字]`、`/list` | 新会话、保存、加载、列出 |
| `/system [文本\|clear]`、`/preset [code\|review\|translate\|explain]` | 系统提示与预设 |
| `/file <路径> [问题]`、`/img [路径…] [问题]`、`/paste` | 文件（含 PDF/Word/Excel/PPT 文档）、图片、多行粘贴 |
| `/docs`、`/tools [on\|off]`、`/ctx`、`/args` | 文档工具体检、工具开关、上下文用量、服务端参数 |
| `/compact`、`/undo`、`/retry` | 压缩历史、撤销一轮、重发 |
| `/think`、`/model [名字]`、`/export [路径]`、`/help`、`/exit` | 思考开关、模型、导出、帮助、退出 |

输入 `/` 会即时弹出命令菜单，继续输入按前缀过滤；`↑↓` 选择，`Enter` 执行（需要参数的命令会填入占位等待补参），`Tab` 补全。完整说明见 [qwen4-chat-手册.md](qwen4-chat-手册.md)。

## 工具与安全策略

| 工具 | 确认 | 说明 |
|---|---|---|
| `read_file` | 免确认 | 带行号返回文本；拒绝二进制（文档会提示改用 `read_document`）；可指定起止行与最大字符数 |
| `read_document` | 免确认 | PDF/Word/Excel/PPT/RTF/ODT 转文本；自动选工具，缺库用 zip/XML 兜底，完全缺失时返回安装命令；可指定 `pages`/`sheets`/`slides`/`max_chars` |
| `list_dir` | 免确认 | 目录在前、文件在后，默认隐藏点文件 |
| `search_text` | 免确认 | 子串或正则，返回 `文件:行号: 内容`，跳过缓存目录与二进制 |
| `fetch_url` | 免确认 | 仅 http/https，15s 超时，非文本响应报错 |
| `ask_user` | 免确认 | 向用户提一个问题和 2–4 个互斥选项（可指定推荐项），终端 ↑↓/数字键选择；Esc 取消；非 TTY 返回“请选最保守方案” |
| `write_file` | **确认框** | 显示目的与着色 unified diff（>80 行截断并注明剩余行数）；写前备份、原子写、写后语法检查、失败自动回滚 |
| `run_command` | **确认框** | 显示目的、`$ 命令`、超时、工作目录；返回退出码与 stdout/stderr；安装类命令、长命令（>200 字符或 3+ 子命令）加黄色警告 |

- 确认框选项：`1` 允许本次、`2` 本会话总是允许该工具（`write_file` 仍备份并检查）、`3` 拒绝并说明原因（原因回传给模型）。非 TTY 环境（管道/脚本）默认拒绝。
- 确认框第一行显示模型填写的 `purpose`（目的），没填时显示“目的：（未说明）”；`write_file` 与 `run_command` 都有该字段。
- 文档读取流程（内置系统提示，工具开启时自动附加）：读文档先调 `read_document`；返回缺依赖时把安装命令告知用户，经同意后用 `run_command` 安装（确认框）并重试；兜底结果不完整或扫描件提取不到文本时如实说明，不编造内容。每次调用重新探测环境，会话中途装上库立刻生效。
- 语法检查覆盖：`.py`（`compile`）、`.sh`/`.bash`（`bash -n`）、`.zsh`（`zsh -n`）、无扩展名脚本按 shebang、`.json`、`.toml`。其他类型直接写入不做检查。
- 备份位置：`~/.qwen4-chats/backups/<文件名>.<路径哈希8位>.<时间戳>.bak`，每个目标保留最近 20 份。
- 修改正在运行的 `qwen4-chat.py` 或 `qwen4chat/` 包内源码时：确认框顶部黄色警告、工具结果提示、退出时再提醒一次“请重新启动后使用新代码”（当前进程不热重载）。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `QWEN4_URL` | `http://127.0.0.1:8080/v1` | 服务地址（OpenAI 兼容） |
| `QWEN4_MODEL` | `qwen4-35b-a3b-abliterated` | 模型名 |
| `QWEN4_CHAT_DIR` | `~/.qwen4-chats` | 会话、输入历史、备份目录 |
| `QWEN4_INPUT_HIST=1` | 关 | 加密保存输入历史（`<CHAT_DIR>/.history`） |

配套脚本可用的变量（均可选，默认值保持个人环境原样）：

| 变量 | 默认 | 用于 |
|---|---|---|
| `QWEN4_LLAMA_DIR` | `~/tools/llama.cpp` | start |
| `QWEN4_MODEL` / `QWEN4_MMPROJ` | `~/gguf/...` | start |
| `QWEN4_ALIAS` | `qwen4-35b-a3b-abliterated` | start / cc |
| `QWEN4_HOST` / `QWEN4_PORT` | `127.0.0.1` / `8080` | start / cc / mem |
| `QWEN4_CTX` | 文本档 98304 / 视觉档 65536 | start |
| `QWEN4_LOG` / `QWEN4_PIDFILE` / `QWEN4_CMDFILE` | `~/tools/qwen4.*` | start / stat / stop |
| `QWEN4_CACHE_DIR` | `~/tools/qwen4-cache` | start / mem |
| `QWEN4_STOP_PATTERN` | `llama-server.*Qwen4-35B-A3B-abliterated` | stop |

## 测试

```sh
python3 -m unittest discover -s tests          # 241 项，约 75 秒
python3 -m unittest discover -s tests -p "test_tools.py"
```

测试不依赖真实模型服务：用标准库 `ThreadingHTTPServer` 搭 mock SSE 服务，用 `pty` 驱动真实入口进程，用内置迷你 VT 模拟器验证滚动区、状态栏与菜单渲染。覆盖存储加密与迁移、UI 渲染、工具实现、文档读取（docx/xlsx/pptx 兜底解析、PDF 后端、缺工具安装提示、`/docs`、`/file` 文档块）、写入安全（备份/权限/回滚/自改检测）、命令与 CLI、流式与错误、工具循环上限、确认框按键交互、命令菜单/补全/历史/编辑键、多行输入与 kitty 协议、滚动区与状态栏、管道模式。

## 已知限制

- 单进程同步执行工具：`run_command` 执行期间界面不刷新，超过 `timeout`（默认 30s，上限 120s）即终止。
- 语法检查只查语法不查语义；`.py` 用 `compile`，不导入执行，不做类型检查或测试。
- 当前进程不热重载自身源码，改完需重启。
- 视觉档在 32GB 内存机器上建议 64K 上下文并限制图片 token，否则可能 Metal OOM。
- 仅 macOS / Linux 验证；Windows 未验证。

## 许可

[MIT](LICENSE)
