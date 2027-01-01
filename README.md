# llm-butler

> 本地大模型的终端管家：**会聊天、会读文档、会动手干活，动手之前先请示。**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Platform: macOS | Linux](https://img.shields.io/badge/Platform-macOS%20%7C%20Linux-blue.svg)](#)
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg?logo=python&logoColor=white)](#)
[![Tests](https://github.com/seeker0733/llm-butler/actions/workflows/tests.yml/badge.svg)](https://github.com/seeker0733/llm-butler/actions/workflows/tests.yml)
[![Version](https://img.shields.io/badge/Version-v0.2.0-purple.svg)](https://github.com/seeker0733/llm-butler/releases/tag/v0.2.0)

`llm-butler` 是一整套跑在本机的工具，让本地模型（llama.cpp + Qwen4 35B-A3B）真正能干活，而不是只会聊天。它自带聊天客户端、服务启停、速度统计、内存体检与 Claude Code 桥接；模型想读文件、读 PDF/Word/Excel/PPT、搜代码、抓网页、写文件、执行命令，都走同一套带确认框的工具，每一步你都能看到、能拦下。

不依赖云端，不绑定某一家模型，纯 Python 标准库实现。

---

## 它解决什么问题

本地模型的短板通常不在"能不能答"，而在三件事：

- **能聊**：流式输出、思考过程、Markdown 渲染、上下文压缩、会话加密存储、图片输入；
- **能动手**：9 个工具覆盖读文档、汇总表格、改代码、跑命令，单轮最多自动调用 8 轮，干完会自己收尾；
- **有护栏**：写文件有 diff 预览、自动备份、语法检查和失败回滚；跑命令先亮出目的和完整命令；信息不足时模型会给你 2–4 个选项让你选，而不是自说自话。

## 整套工具

| 工具 | 作用 |
|---|---|
| `scripts/butler-srv-start` | **用户主入口**：一条命令启动模型 + 私有接入层；无参数启动全部实例，`--name X` 指定单个，`--add` 新增实例 |
| `scripts/butler-srv-stop` | **用户主入口**：一条命令同时停止接入层与模型；无参数停全部实例，`--name X` 停单个 |
| `scripts/butler-srv-status` | 中文状态结论第一层：无参数给主机级总览（每实例一行），`--name X` 展开单实例，`--details` 展开技术指标 |
| `scripts/butler-srv-connect` | 显示扫码连接串与二维码；多实例用 `--name X` 指定；`--new-device` 为新增设备生成独立令牌 |
| `scripts/butler-srv-admin` | 本机免手输口令直达管理页；多实例用 `--name X` 指定 |
| `qwen4-chat.py` | 终端聊天 / 轻量 agent 客户端（本仓库主程序） |
| `scripts/qwen4-start.sh` | 仅启动本地 llama-server（排障/单独启停用）。默认文本档 96K 上下文；`--vision` 加载视觉投影 |
| `scripts/qwen4-stop.sh` | 停止 llama-server（先看 PID 文件，再按进程名兜底；同时清理接入层） |
| `scripts/qwen4-vstart.sh` | 等价于 `qwen4-start.sh --vision`（兼容旧入口） |
| `scripts/butler-srv-stat` | 从服务日志统计最近请求的生成速度与 token 数；`-w` 每 2 秒刷新 |
| `scripts/butler-srv-mem` | macOS 内存 / swap 速览（只读）；`-w` 每 2 秒刷新 |
| `scripts/butler-srv-cc` | 用本地模型启动 Claude Code：自动对齐上下文窗口，避免撞限 |
| `scripts/qwen4-gateway.py` | 接入层底层入口（由 `butler-srv-*` 内部调用，排障用） |

所有脚本都支持环境变量覆盖默认路径与端口（见下文"环境变量"），不写死个人目录。

## 技术栈

| 层面 | 选型 |
|---|---|
| 推理引擎 | [llama.cpp](https://github.com/ggml-org/llama.cpp) 的 `llama-server`，OpenAI 兼容 `/v1/chat/completions`（SSE 流式） |
| 主模型 | Qwen4-35B-A3B-abliterated，GGUF 量化 `UD-IQ4_XS`（分片 00001/00002） |
| 视觉投影 | `mmproj-BF16.gguf`（仅视觉档加载） |
| 客户端 | Python 3.10+，**仅标准库**，零第三方依赖 |
| 文档读取 | 优先 PyMuPDF / pdfplumber / pypdf / pdftotext / python-docx / openpyxl / python-pptx；缺库时用内置 `zipfile` + XML 兜底；旧格式走 macOS `textutil` 或 `libreoffice` |
| 测试 | 标准库 `unittest` + `pty` + `ThreadingHTTPServer` mock SSE + 迷你 VT 模拟器，316 项 |
| 平台 | macOS / Linux（Windows 未验证） |

## 快速开始

```sh
git clone https://github.com/seeker0733/llm-butler.git
cd llm-butler

# 1. 启动私有服务（模型 + 接入层，默认文本档）
./scripts/butler-srv-start
# 或视觉档（加载 mmproj，支持拍照/图片提问）
./scripts/butler-srv-start --vision

# 2. 手机 App 扫码绑定（二维码已自动生成）
./scripts/butler-srv-connect

# 3. 本机启动聊天客户端
./qwen4-chat.py
./qwen4-chat.py --preset code --load last
# 远端实例（把 butler-srv-connect 输出的直签连接串登记为本机可用端点）
./qwen4-chat.py --bind "llmbutler://connect?host=…&port=…&token=…"
# 会话内 /model 切换真实实例（按用途名 / 实例 ID / host:port），重探 ctx 与视觉

# 4. 查看状态 / 管理页 / 停止服务
./scripts/butler-srv-status
./scripts/butler-srv-admin
./scripts/butler-srv-stop
```

默认约定路径（均可被环境变量覆盖）：

```text
llama-server : ~/tools/llama.cpp/llama-server
主模型        : ~/gguf/Qwen4-35B-A3B-abliterated-UD-IQ4_XS-00001-of-00002.gguf
视觉投影      : ~/gguf/mmproj-BF16.gguf（仅 --vision 需要）
```

可选：把脚本软链到 `~/tools`，就能在任意目录直接敲 `butler-srv-start` / `qwen4-chat.py`：

```sh
for f in butler-srv-start butler-srv-stop butler-srv-status butler-srv-connect butler-srv-admin \
         butler-srv-stat butler-srv-mem butler-srv-cc \
         qwen4-start.sh qwen4-stop.sh qwen4-vstart.sh qwen4-gateway.py; do
  ln -sf "$(pwd)/scripts/$f" ~/tools/$f
done
ln -sf "$(pwd)/qwen4-chat.py" ~/tools/qwen4-chat.py
```

## 怎么用

启动后直接说人话即可：

```text
帮我把这个月的销售表汇总一下：~/Desktop/销售.xlsx
把 utils.py 里的 parse_date 改成支持 2026/01/01 这种写法
看看最近的 llama 日志里为什么有 500 报错
帮我修一下这张图：~/Pictures/a.png，调亮一点
```

模型会自己决定用哪个工具；要动文件或跑命令时，会先弹确认框：

```text
╭─ 目的：把 parse_date 改为同时支持斜杠日期 ───────────────╮
│ $ python3 -c "..."                                        │
│ 1. 允许本次   2. 本会话总是允许   3. 拒绝并说明原因        │
╰───────────────────────────────────────────────────────────╯
```

`↑↓` 或数字键选择，`Enter` 确认，`Esc` 取消；选 3 可以写拒绝原因，模型会收到并换方案，而不是硬来重试。

几个值得知道的交互细节：

- **先请示再动手**：`run_command` / `write_file` / `table(export)` 的确认框第一行永远是"目的"；没写目的会标"（未说明）"。
- **长命令提醒**：命令超过 200 字符或含 3 个以上子命令时黄色警告，建议拆成小步。
- **长输出提醒**：工具输出超过 2000 字符时提示模型先提炼成中文结论，不要原样粘贴给你。
- **安装类命令警告**：命中 `pip` / `brew` / `npm` / `conda` 等 `install` 时额外标黄。
- **选择题**：模型信息不足时用 `ask_user` 给你 2–4 个互斥选项（可带推荐项），终端里 ↑↓/数字键选择。
- **写入安全**：写前备份到 `~/.qwen4-chats/backups/`（每个目标保留 20 份），原子写入并保留权限；写后按扩展名做语法检查，不通过自动回滚并把错误告诉模型。
- **改自己会提醒**：修改正在运行的客户端源码时，确认框、工具结果、退出时三处提醒重启。

## 文档读取

`read_document` 把 PDF / Word(.docx/.doc) / Excel(.xlsx/.xls) / PPT(.pptx/.ppt) / RTF / ODT 转成文本，按需只读指定页/工作表/幻灯片：

| 格式族 | 首选 | 兜底 |
|---|---|---|
| PDF | PyMuPDF → pdfplumber → pypdf → `pdftotext` | 无（缺失时给安装命令） |
| Word `.docx` | `python-docx` | 内置 zip + XML 解析 |
| Excel `.xlsx` | `openpyxl` | 内置 zip + XML 解析 |
| PPT `.pptx` | `python-pptx` | 内置 zip + XML 解析 |
| 旧版 `.doc/.rtf/.odt` | `textutil` / `libreoffice` | — |
| 旧版 `.xls/.ods` | `libreoffice` | `.ods` 也可由 `table` 纯标准库直读；`.xls` 由 `table` 经 libreoffice 转 .xlsx 后结构化读取 |
| 旧版 `.ppt/.odp` | `libreoffice` | — |

完全缺少工具时，返回的错误里直接带当前解释器对应的安装命令；模型会告诉你缺什么，经你同意后在确认框里执行安装并重试。随时可以用 `/docs` 体检，`/file` 也能直接读文档。

## 表格汇总

**你只需说自然语言**，例如：「把销售表按月份汇总北京地区的金额，算一下平均，再把结果存成新表」。
`filters`、`agg`、`group_by`、`overview/query/export` 等参数与操作名都是**模型内部调用细节**，不需要你输入、也不该出现在对话里；口径不清时助手会用中文选择题跟你确认。

| 你这样说（自然语言） | 助手内部做什么（不需你操作） |
|---|---|
| 「按月份汇总北京地区的金额，顺便算平均」 | 看表头 → 筛选地区 → 按月份分组求和/均值 → 先用中文说明口径再给结论 |
| 「把金额超过 1000 的明细另存到桌面新表」 | 筛选后导出新的 `.xlsx`/`.csv`，弹确认框让你看目的、列和前几行 |
| 「这份表有哪些列、多少行」 | 看工作表、行列数与列概况 |

**场景分工**（系统提示已内置相同选型规则）：

| 你要做什么 | 助手选用的工具 |
|---|---|
| 求和 / 均值 / 计数 / 极值、按列筛选、分组统计、导出汇总表（**不论表大小**） | `table`（内部按 `overview → query → export` 执行）；不用 `read_document` 读表再心算 |
| 看 PDF / Word / PPT，或要浏览表格原文明细 / 备注（不做计算） | `read_document` |
| 只想快速瞄一眼 CSV 前几行原文 | `read_file` |

支持 `.csv` / `.tsv` / `.xlsx` / `.xlsm` / `.ods` / `.xls`：`.xlsx`/`.xlsm` 读优先 `openpyxl`、缺库用内置 zip/XML 兜底；`.ods` 纯标准库 zip/XML 直读（多工作表）；`.xls` 需本机 LibreOffice 无头转 `.xlsx` 后读取，缺转换器时给出安装或另存提示。**写 `.xlsx` 用纯标准库最小 OOXML 生成器，零依赖**。

导出只写单元格值，不含样式、公式、合并单元格与多工作表；**目标已存在则拒绝覆盖，原始表格始终不动**。确认框仅扫描前 2,000 行做有界预览，确认后按全表计算写入；读取时裁掉末尾整行空白，避免行数虚高。

## 私有接入层（移动端入口）

最终用户只需要记住 `butler-srv-*` 五条命令，不需要填写令牌、口令或大写环境变量：

```sh
~/tools/butler-srv-start                    # 启动模型 + 接入层（默认含接入层；多实例时启动全部实例）
~/tools/butler-srv-start --vision           # 视觉档（单实例）
~/tools/butler-srv-start --name 财务         # 只启动指定实例
~/tools/butler-srv-start --add              # 新增实例（交互式：用途名/模型/视觉档，自动分配端口）
~/tools/butler-srv-start --local            # 仅本机（默认优先 Tailscale，不可用时自动退回本机）
~/tools/butler-srv-status                   # 主机级总览：每个实例一行中文结论
~/tools/butler-srv-status --name 财务 --details  # 展开单实例 + 技术指标
~/tools/butler-srv-connect                  # 本机初始连接串 + 二维码路径（多实例逐个列出）
~/tools/butler-srv-connect --name 财务 --request "我的手机"  # 生成 10 分钟一次性申请二维码（推荐）
~/tools/butler-srv-connect --pending        # 查看待批准设备（多实例需 --name 指定）
~/tools/butler-srv-connect --approve <ID>   # 批准绑定申请（--reject 拒绝）
~/tools/butler-srv-admin                    # 本机免密直达管理页（多实例逐个打开）
~/tools/butler-srv-stop                     # 一起停止（无参数停全部实例）
```

**多主机、多实例（P2-0）**：每台主机有稳定 `host_id` 与可读 `host_name`（`host.json`）；实例是运行与管理单元（llama-server 进程 + 接入层 + 凭证），清单在 `servers.json`，用途名（如「财务」「合同看图」）由用户显式设置，同一模型可起多个实例。旧部署零迁移：已有 `gateway.json` 的目录自动生成默认实例记录（`dir=""`），凭证与已绑定设备不受影响。新实例用 `instances/<instance_id>/` 隔离状态目录并自动分配端口。

首次启动自动完成：探测网络（Tailscale → 本机，绝不默认公网暴露）、生成独立设备令牌与管理口令、写入 `~/.qwen4-chats/gateway.json`（仅 SHA-256 摘要）与 `gateway-access.txt`（0600）、生成 `connect.png` 二维码（零第三方依赖）。非本机监听时还会附加 `127.0.0.1` 回环监听，保证 Tailscale 断开时本机管理页与本机访问仍可用。

**设备准入需 owner 批准**：`--request` 生成的 `request.png` 只含一次性申请码（10 分钟有效），不含可用令牌；手机扫码提交申请后进入 `pending`，业务请求一律 403「等待主机所有者批准」。owner/管理员在管理页点「批准」（或 `butler-srv-connect --approve`）后，设备凭申请码 + 本机 nonce 一次性领取正式令牌。owner 由主机侧部署确立，管理员由 owner 从已批准设备提升（可撤销），管理员不能变更角色或 owner 凭证。

`qwen4chat/gateway.py` 是给手机 App 用的极轻转发层：**只转发** OpenAI 兼容接口（`/v1/chat/completions` SSE、`/v1/models`、`/props`、`/health`），不执行工具、不跑模型、不落盘会话或正文；llama-server 仍只监听 `127.0.0.1`，本机 CLI 行为不变。**控制面与业务面故障域隔离**：`/v1/status` 与 `/admin/*` 不占模型槽位、不排队、使用独立短超时，模型卡死或未启动时仍可看中文状态、审批设备与踢人。管理页提供待批准审批、角色管理、设备启停/吊销、当前占用与「踢出让出通道」（关闭上游连接，让 llama-server 释放槽位）。日志默认只记元数据（L0），诊断模式限时开启（L1），正文排障模式永不默认开启（L2），可用 `clear-debug-logs` 一键清除。

排障时仍可单独起停模型（`qwen4-start.sh` / `qwen4-stop.sh`）或手动调用 `qwen4-gateway.py`；`QWEN4_GATEWAY_*` 环境变量仅作为可选覆盖保留，不属于用户主流程。

## 斜杠命令

| 命令 | 说明 |
|---|---|
| `/new [名字]`、`/save [名字]`、`/load [名字]`、`/list` | 新会话、保存、加载、列出 |
| `/system [文本\|clear]`、`/preset [code\|review\|translate\|explain]` | 系统提示与预设 |
| `/file <路径> [问题]`、`/img [路径…] [问题]`、`/paste` | 文件（含文档）、图片、多行粘贴 |
| `/docs`、`/tools [on\|off]`、`/ctx`、`/args` | 文档工具体检、工具开关、上下文用量、服务端参数 |
| `/compact`、`/undo`、`/retry` | 压缩历史、撤销一轮、重发 |
| `/think`、`/model [名字]`、`/export [路径]`、`/help`、`/exit` | 思考开关、模型、导出、帮助、退出 |

输入 `/` 即时弹出命令菜单，继续输入按前缀过滤；`↑↓` 选择，`Enter` 执行，`Tab` 补全。完整说明见 [qwen4-chat-手册.md](qwen4-chat-手册.md)。

## 工具与安全策略

| 工具 | 确认 | 说明 |
|---|---|---|
| `read_file` | 免确认 | 带行号返回文本；可指定起止行与最大字符数；遇到文档提示改用 `read_document` |
| `read_document` | 免确认 | 文档转文本；可指定 `pages` / `sheets` / `slides` / `max_chars` |
| `table` | 按需确认 | `overview` / `query` 只读免确认；`export` 导出新 `.xlsx`/`.csv` 弹确认框，显示目的、目标路径与前几行预览，拒绝覆盖已有文件 |
| `list_dir` | 免确认 | 目录在前、文件在后，默认隐藏点文件 |
| `search_text` | 免确认 | 子串或正则，返回 `文件:行号: 内容`，跳过缓存与二进制 |
| `fetch_url` | 免确认 | 仅 http/https，15 秒超时 |
| `ask_user` | 免确认 | 向用户提 2–4 个互斥选项；Esc 取消；非交互环境返回"请选最保守方案" |
| `write_file` | **确认框** | 显示目的与着色 diff；备份、原子写、语法检查、失败回滚 |
| `run_command` | **确认框** | 显示目的、`$ 命令`、超时、工作目录；返回退出码与输出；默认超时 30 秒（上限 120 秒） |

- 确认框选项：`1` 允许本次、`2` 本会话总是允许该工具、`3` 拒绝并说明原因（原因回传模型）。非 TTY 环境默认拒绝。
- 语法检查覆盖 `.py`、`.sh`/`.bash`、`.zsh`、按 shebang 识别的无扩展名脚本、`.json`、`.toml`；其他类型直接写入。
- 当前进程不热重载自身源码，改完需重启。

## 目录结构

```text
llm-butler/
├── qwen4-chat.py           # 入口（转发到 qwen4chat 包）
├── qwen4chat/
│   ├── __init__.py         # 版本号
│   ├── config.py           # 环境变量、预设、命令表、内置系统提示、全局 state
│   ├── ui.py               # 颜色、Markdown 渲染、滚动区/状态栏、显示宽度
│   ├── store.py            # 会话与输入历史（Q4C1 加密）、导出
│   ├── server.py           # /props /health 探测、/args 启动参数
│   ├── client.py           # 流式请求、错误装饰、token 估算、消息组装
│   ├── media.py            # 图片路径/剪贴板读取、image_url 编码
│   ├── tools.py            # 9 个工具、确认框、备份/原子写/语法检查/回滚
│   ├── docs.py             # 文档转文本、多级兜底、环境体检
│   ├── table.py            # 表格概览/筛选分组统计、最小 OOXML 写入
│   ├── gateway.py          # 轻量私有接入层：转发/令牌/通道控制/主机状态/分层日志
│   ├── service.py          # 产品化 butler-srv-* 编排：自动配置/凭证/网络探测/扫码/状态/多实例
│   ├── endpoints.py        # CLI 多端点注册表：本机直连 + 远端实例（endpoints.json，0600）
│   ├── qr.py               # 零第三方依赖二维码生成（PNG，供 App 扫码绑定）
│   ├── lineedit.py         # 行编辑器（菜单、补全、历史、多行、kitty 协议）
│   ├── commands.py         # 斜杠命令、compact/undo/retry
│   └── app.py              # 工具循环、CLI 解析、main
├── scripts/                # butler-srv-* 用户命令 + qwen4-* 兼容/排障脚本
├── tests/                  # 316 项回归测试
├── .github/workflows/      # GitHub Actions：每次推送自动跑全量测试
├── qwen4-chat-手册.md      # 详细使用手册
├── LICENSE                 # MIT
└── README.md
```

> **关于名字**：项目 2027-01-01 由 `qwen4-chat` 改名为 `llm-butler`，旧仓库地址会自动跳转。为了不破坏已有软链、环境变量和会话记录，命令前缀 `qwen4-*`、包名 `qwen4chat`、环境变量 `QWEN4_*`、会话目录 `~/.qwen4-chats` 保持不变。

## 环境变量

客户端：

| 变量 | 默认 | 说明 |
|---|---|---|
| `QWEN4_URL` | `http://127.0.0.1:8080/v1` | 服务地址（OpenAI 兼容） |
| `QWEN4_MODEL` | `qwen4-35b-a3b-abliterated` | 模型名 |
| `QWEN4_CHAT_DIR` | `~/.qwen4-chats` | 会话、输入历史、备份目录 |
| `QWEN4_INPUT_HIST=1` | 关 | 加密保存输入历史（`<CHAT_DIR>/.history`） |

配套脚本（均可选）：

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
| `BUTLER_STATE_DIR` | `~/.qwen4-chats` | 产品化服务配置与凭证目录 |

> `QWEN4_GATEWAY_*` 仅作为排障时的可选覆盖保留：`butler-srv-*` 会自动生成并保存监听地址、设备令牌与管理口令，用户主流程无需接触。

## 测试

```sh
python3 -m unittest discover -s tests          # 316 项，约 100 秒
python3 -m unittest discover -s tests -p "test_tools.py"
```

测试不依赖真实模型服务：用 `ThreadingHTTPServer` 搭 mock SSE 服务，用 `pty` 驱动真实入口进程，用内置迷你 VT 模拟器验证滚动区、状态栏与菜单渲染。每次推送由 GitHub Actions 在 macOS 上自动跑全量测试。

## 设计取舍

这个工具刻意保持小：

- **不内置 skill / plugin 框架**：本地模型资源紧张，框架越重越抢资源；只做具体的小工具。
- **不追求全功能**：覆盖本地模型日常使用的 50–60% 核心场景即可，交互友好优先。
- **工具少而硬**：9 个工具都带明确边界和确认策略，模型不容易"自由发挥"。
- **缺依赖先说明**：不偷偷装包，缺什么、装什么、为什么，都让你确认。

## 已知限制

- 单进程同步执行工具：`run_command` 执行期间界面不刷新，超时即终止。
- 语法检查只查语法不查语义，不做类型检查或测试。
- 视觉档在 32GB 内存机器上建议 64K 上下文并限制图片 token，否则可能 Metal OOM。
- 仅 macOS / Linux 验证；Windows 未验证。

## 许可

[MIT](LICENSE) © seeker0733
