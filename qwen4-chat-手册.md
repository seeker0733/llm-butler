# llm-butler 使用手册

> 适用版本：llm-butler 0.2.0（GitHub `seeker0733/llm-butler`，本地仓库 `~/projects/qwen4-chat`，`~/tools/` 下为符号链接；约 4900 行、13 个模块，零第三方依赖）
> 对接服务：本地 llama.cpp `llama-server`（默认 `http://127.0.0.1:8080/v1`）
> 关于名字：项目 2027-01-01 由 `qwen4-chat` 改名为 `llm-butler`；命令前缀 `qwen4-*`、包名 `qwen4chat`、环境变量 `QWEN4_*`、会话目录 `~/.qwen4-chats` 保持不变。

---

## 1. 简介

`qwen4-chat.py` 是一个终端对话 / 轻量 agent 客户端，用于和本地运行的 Qwen4 模型交互。主要能力：

- 多轮对话、流式输出、思考开关、速度统计
- 上下文用量查看与摘要压缩
- 会话保存 / 恢复 / 列表 / 导出（Q4C1 非明文格式）
- 文件上下文、图片输入（路径或剪贴板，需视觉档）
- 工具 / 函数调用（9 个工具：读文件、读文档、表格汇总、列目录、搜文本、抓网页、向用户提选择题、写文件、执行命令；CC 风格确认框；写入前 diff、自动备份、语法检查与失败回滚）
- 系统提示与预设、模型切换
- 服务端启动参数查询
- 输入历史（默认仅内存，可选加密持久化）

---

## 2. 启动方式

```bash
~/tools/qwen4-chat.py
```

### 2.1 命令行参数

| 参数 | 说明 |
|---|---|
| `--load 名字` / `--session 名字` | 启动时直接加载指定会话 |
| `--preset 名字` | 启动时应用系统提示预设：`code` / `review` / `translate` / `explain` |
| `--no-think` | 启动时关闭思考模式 |
| `--no-tools` | 启动时关闭工具调用 |
| `--system 文本` | 启动时设置系统提示 |
| `--model 名字` | 启动时指定模型别名 |
| `--endpoint 端点` | 启动时切换到指定端点/实例（按用途名、实例 ID 或 `host:port`） |
| `--bind 连接串` | 登记 `llmbutler://connect?…` 直签连接串为远端实例并设为当前（写入 `endpoints.json`，0600；申请码连接串会被拒绝） |
| `-h` / `--help` | 显示帮助 |

### 2.2 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `QWEN4_URL` | `http://127.0.0.1:8080/v1` | llama-server 的 OpenAI 兼容接口地址 |
| `QWEN4_MODEL` | `qwen4-35b-a3b-abliterated` | 请求中使用的模型别名 |
| `QWEN4_CHAT_DIR` | `~/.qwen4-chats` | 会话与导出文件目录（可用于隔离测试） |
| `QWEN4_INPUT_HIST` | 未设置（关闭） | 设为 `1` 时把上下键输入历史加密保存到 `<会话目录>/.history` |

### 2.3 启动时自动检查

- 读取 `/props` 获取 `n_ctx`（取不到时按 98304 估算）
- 检测 `/health`，服务未启动会打印警告并提示先运行 `~/tools/qwen4-start.sh`
- 若服务为视觉档（`modalities.vision=true`），打印「视觉：已启用」
- 打印工具调用状态（默认已启用）
- 若存在上次会话，提示 `/load last` 可恢复

---

## 3. 基本对话

- 直接输入文字回车即发送；回复流式输出。
- 提示符为青色 `❯`。思考内容（`reasoning_content`）在终端中以暗色显示；思考结束进入正文时自动换行，正文恢复为正常颜色。
- 正文里的 Markdown 轻量渲染（仅显示层，历史与导出仍存原文）：行首 `#`～`######` 标题显示为青色加粗并隐藏 `#` 号；`**粗体**` 显示为加粗；落单的 `*` 原样保留。非 TTY 输出不做任何转换。
- 回复生成中按 `Ctrl+C` 可中断：已生成的部分会写入历史并标注「…[回复被中断]」；若一个字都没生成，则本轮回滚，输入保留供 `/retry` 重发。
- 提示符处按 `Ctrl+C` 只取消当前行、不退出；`Ctrl+D` 退出。
- 每轮结束显示统计：prefill token 数与速度、decode token 数与速度、总耗时。
- 生成期间终端底部显示实时状态栏（已生成 token 数与 tok/s），仅在 TTY 下显示。实现上运行期间把终端滚动区限制在前 `rows-1` 行（DECSTBM），最后一行专供状态栏，因此正文滚动不会把状态栏卷进对话记录；终端少于 8 行时不启用状态栏，退出时恢复整屏滚动（光标留在原处）。建立滚动区时会把光标夹回区域内：即使启动时 shell 提示符停在最后一行、或中途缩放窗口导致终端把光标重排到最后一行，输出也不会卡在最后一行。

---

## 4. 斜杠命令总表

| 命令 | 作用 |
|---|---|
| `/new [名字]` | 新会话：清空历史与摘要，可同时命名 |
| `/save [名字]` | 保存当前会话到 `~/.qwen4-chats/<名字>.json` |
| `/load [名字]` | 加载会话；不带名字时列出已保存会话 |
| `/list` | 列出已保存会话（条数、更新时间） |
| `/system [文本]` | 查看 / 设置系统提示；`/system clear` 清除 |
| `/preset [名字]` | 应用系统提示预设：`code` / `review` / `translate` / `explain` |
| `/file <路径> [问题]` | 把文件内容加入对话并提问；文本与 PDF/Word/Excel/PPT 等文档均可；路径含空格用引号；按上下文预算截断 |
| `/img [路径…] [问题]` | 发送图片提问；不带参数或 `--clip` 读取剪贴板图片 |
| `/docs` | 检查文档读取工具（PDF/Word/Excel/PPT）并给出安装建议 |
| `/tools [on\|off]` | 查看工具清单与状态 / 开关工具调用 |
| `/paste` | 多行粘贴输入，单独一行 `.end` 结束并发送 |
| `/compact` | 把当前历史压缩成摘要（摘要存入 system 层） |
| `/undo` | 撤销最近一轮（用户提问 + 助手回复） |
| `/retry` | 重发上一条提问；请求失败或中断后也可用 |
| `/ctx` | 查看上下文用量估算与各开关状态 |
| `/args`（别名 `/info`） | 查看服务端 PID、构建号、模型、上下文、启动命令与关键参数 |
| `/think` | 开 / 关思考模式 |
| `/model [名字]` | 查看 / 切换实例或模型：匹配端点/实例名时切换真实实例并重探 ctx 与视觉；不匹配时视为模型别名（兼容旧行为） |
| `/export [路径]` | 导出当前会话为明文 Markdown（默认 `~/.qwen4-chats/<会话名>.md`） |
| `/help` | 显示帮助 |
| `/exit`（`/quit`） | 退出并保存会话 |

交互增强（TTY 终端下由脚本自绘行编辑器提供，不依赖 readline/libedit）：

- **按 `/` 即时弹出命令菜单**：在输入行下方列出全部 21 条命令及中文说明；继续输入按前缀实时过滤（如 `/co` 只剩 `/compact`）；无匹配显示「（没有匹配的命令）」；输入空格或删除 `/` 后菜单自动收起
- **菜单上下键选择**：菜单打开时 `↑`/`↓` 在候选间移动高亮（首尾环绕），`Enter` 执行选中命令；需要参数的命令（`/system`、`/preset`、`/file`、`/img`、`/save`、`/load`、`/export`、`/model`、`/tools`）会填入命令名并留出空格，补完参数再回车；继续输入、退格、`Esc` 会取消选中，回到“按输入内容直接提交”；菜单未打开时 `↑`/`↓` 仍是翻输入历史
- Tab 补全：命令名、`/preset` 预设名、`/load` 会话名、`/file` 与 `/img` 的文件路径；候选多于一个时列出候选（最多 15 条）
- 上下键浏览输入历史；左右键、Home/End、退格、Delete、Ctrl+A/E/U/K/W 编辑
- 括号粘贴（bracketed paste）：多行粘贴原样进入输入行，不会在粘贴中途误触发发送
- **多行输入**：`Enter` 提交；`Shift+Enter`、`Alt/Option+Enter`、`Ctrl+J` 换行。第二行起以暗色 `│ ` 续行显示，提交后整段文本（保留换行）发给模型；`↑` 取回的多行历史也会还原成多行
- **通用续行**：任何终端都可用行尾单个 `\` + `Enter` 换行（反斜杠被替换为换行）；若确实要以反斜杠结尾提交，在反斜杠后加一个空格再回车
- **Shift+Enter 无需改终端配置**：行编辑器启动时自动启用 kitty 键盘协议 flag 1（输出 `CSI > 1 u`，退出时 `CSI < u` 弹出），Ghostty、kitty、WezTerm、iTerm2 3.5+、Warp 等支持该协议的终端随后把 Shift+Enter 报为 `CSI 13;2u`，`Alt/Option+Enter` 报为 `CSI 13;3u`；同时 Esc、Ctrl+字母也改以 `CSI u` 上报，编辑器已统一映射（Ctrl+C 取消当前行、Ctrl+D 退出、Ctrl+A/E/U/K/W 行编辑、Esc 取消菜单选中、方向键翻历史/选菜单等行为不变）
- 不支持该协议的终端（如 macOS 终端.app）会自动忽略该请求，Shift+Enter 仍与 Enter 无法区分，可用 `Ctrl+J`、`Option+Enter` 或行尾 `\` + Enter 续行
- Ctrl+C 取消当前行（不退出），Ctrl+D 在空行时退出
- 非 TTY（管道 / 重定向）自动退回标准 `input()`，输出不含控制序列

---

## 5. 图片与视觉输入

### 5.1 用法

```text
/img ~/shot.png 这个报错什么意思
/img a.png b.jpg 比较两张图
/img "~/My Pictures/shot 1.png" 图里是什么
/img                       # 读取剪贴板图片，默认问“请描述这张图片。”
/img --clip 这张图什么意思  # 读取剪贴板图片并附带问题
```

- 前置的图片路径会被识别为图片（可多张），其余文字作为问题。
- 不写问题时默认问「请描述这张图片。」/「请描述这些图片。」。
- 支持格式：`png`、`jpg`、`jpeg`、`webp`、`gif`、`bmp`；单张上限 20MB。

### 5.2 粘贴图片（剪贴板）

终端本身不能把二进制图片粘贴进输入行，因此由脚本读取系统剪贴板：

- **macOS**：优先用 `pngpaste`（若已安装）；否则用系统自带 `osascript` 读取剪贴板中的 `PNGf` / `TIFF` / `JPEG` 数据；TIFF/JPEG 会自动用 `sips` 转成 PNG。
- **Linux**：依次尝试 `wl-paste --type image/png`、`xclip -selection clipboard -t image/png -o`。
- 使用方式：`/img`（无参数）或 `/img --clip [问题]`。
- 典型流程：截图到剪贴板（如 `Cmd+Ctrl+Shift+4` 或截图工具的“复制到剪贴板”）→ 输入 `/img 这是什么`。
- 剪贴板没有图片时会提示：`[图片不可用] 剪贴板里没有图片（支持 PNG/TIFF/JPEG）…`。
- 也可以把图片文件拖进终端（会粘贴出文件路径），再补上 `/img` 前缀发送。

### 5.3 视觉档要求

- 发送前会查询 `/props` 的 `modalities.vision`。若当前是**文本档**（未加载 mmproj），脚本会拒绝发送并提示：

  ```bash
  ~/tools/qwen4-stop.sh && ~/tools/qwen4-start.sh --vision
  ```

  `qwen4-start.sh` 默认是文本档（不加载视觉）；`--vision` 切视觉档（加载 `~/gguf/mmproj-BF16.gguf`，等价于 `~/tools/qwen4-vstart.sh`），`--no-vision` 仍可显式指定文本档。
- 图片消息与普通消息共用历史、`/undo`、`/retry`、会话保存与 `/compact`。
- `/export` 与压缩转录中图片显示为 `[图片]`，不会把 base64 写进摘要或 Markdown。
- token 估算：每张图片按 2048 tokens 保守估算；实际用量以服务端 `usage` / 统计行为准。`/ctx` 会显示图片张数并注明是估算值。
- 图片以 base64 存入会话历史，包含图片的会话文件会明显变大。

---

## 6. 工具 / 函数调用

### 6.1 工作原理

模型只负责决定“调用哪个工具、传什么参数”，工具由本脚本在本地执行，结果再回传给模型，模型据此继续回答或再次调用，直到给出最终文本回答（或达到轮数上限）。

请求使用 OpenAI 兼容的 `tools` / `tool_calls` 协议；服务端模板（Qwen）会把工具定义渲染成 `<tools>` 提示，并把模型输出解析为结构化的工具调用。流式响应中的 `delta.tool_calls` 分片由脚本拼接成完整调用。

### 6.2 内置工具

| 工具 | 作用 | 确认 | 参数 |
|---|---|---|---|
| `read_file` | 读取文本文件，返回带行号内容；拒绝二进制文件（文档会提示改用 `read_document`） | 免确认 | `path`（必填）、`start_line`、`end_line`、`max_chars`（默认 20000，上限 40000） |
| `read_document` | 读取 PDF/Word/Excel/PPT/RTF/ODT 并转成文本；自动选工具，缺库时给安装命令 | 免确认 | `path`（必填）、`max_chars`（默认 12000，上限 15500）、`pages`（PDF）、`sheets`（Excel 表名或序号）、`slides`（PPT 页码） |
| `table` | 对 .csv/.tsv/.xlsx/.xlsm/.ods/.xls 做概览、筛选与分组汇总，并可导出新的 .xlsx/.csv（只写新文件，不覆盖原表） | 汇总免确认；**导出需确认** | `path`（必填）、`operation`（overview/query/export，默认 overview）、`sheet`、`filters`、`group_by`、`agg`、`columns`、`sort_by`、`desc`、`limit`（默认 20，上限 200）、`output`（export 新文件路径）、`source`、`purpose`（export 建议必填） |
| `list_dir` | 列出目录内容（目录以 `/` 结尾） | 免确认 | `path`（默认 `.`）、`show_hidden`（默认 false） |
| `search_text` | 在目录或单文件中逐行搜索文本，返回 `文件:行号: 内容` | 免确认 | `query`（必填）、`path`、`max_results`（默认 50，上限 200）、`regex`、`case_sensitive` |
| `fetch_url` | HTTP GET 抓取 http/https 链接的文本内容 | 免确认 | `url`（必填）、`max_chars`（默认 20000，上限 40000） |
| `ask_user` | 向用户提一个问题和 2–4 个互斥选项（可指定推荐项），↑↓/数字键选择，Esc 取消；非 TTY 返回“请选最保守方案” | 免确认 | `question`（必填）、`options`（必填，2–4 项字符串数组）、`recommended`（可选，1 起） |
| `write_file` | 写入或覆盖本地文件：写前看目的与 diff、自动备份、写后语法检查，失败自动回滚 | **需确认** | `path`（必填）、`content`（必填）、`purpose`（建议必填：一句话目的） |
| `run_command` | 在本机执行一条 shell 命令，返回退出码、stdout、stderr | **需确认** | `command`（必填）、`timeout`（默认 30 秒，上限 120 秒）、`purpose`（建议必填：一句话目的） |

> 上表「参数」列是**模型内部调用字段**，供实现与排查参考；**用户只使用自然语言**，不需要输入工具名、参数名、JSON 或命令语法。

限制与保护：

- 单轮对话最多自动调用 **8 轮**工具；达到上限后会再做一次不带工具的请求，强制模型用文本收尾。
- 单条工具结果最多回传 8000 字符（超出截断）；`read_file` 单次最多读取 2MB；`fetch_url` 15 秒超时、最多读取 2MB、仅允许 http/https，非文本响应会报错。
- `search_text` 跳过 `.git`、`node_modules`、`__pycache__`、`.venv`、`venv`、隐藏目录等，单文件超过 2MB 跳过，最多扫描 20000 个文件。
- 工具参数必须是合法 JSON 对象；解析失败或未知工具会把错误文本回传给模型，让模型自行修正。
- 交互规则（内置在系统提示里，工具开启时生效）：调用 `run_command` / `write_file` 时用 `purpose` 说明目的；一次只做一件事，多个检查拆成短命令逐条确认；工具输出先消化成中文结论再回答，不要原样粘贴原始输出；信息不足时用 `ask_user` 给 2–4 个选项（各自说明代价）；失败或被拒绝后不硬来，先解释原因、给替代方案或询问用户，同一目的最多尝试 2 次。
- `run_command` 输出超过 2000 字符时，工具结果尾部会附一行“（输出较长，请先提炼要点再回答，不要原样粘贴给用户）”；超过 8000 字符仍按原规则截断。
- 用户拒绝工具调用时，回传给模型的消息为“用户已拒绝该工具调用。不要立即换一条命令重试同一目的；先用中文解释原因并给出替代方案或询问用户。”并附用户填写的原因。

### 6.2.1 文档读取（read_document）与缺工具安装

模型本身只能读文本，二进制文档由本脚本里的转换工具“翻译”成文本再交给模型：

| 格式 | 优先工具 | 缺库时的兜底 | 完全缺失时的安装命令 |
|---|---|---|---|
| PDF `.pdf` | PyMuPDF (`fitz`) → pdfplumber → pypdf → `pdftotext` | 无（需要至少一个后端） | `pip install pymupdf` / `brew install poppler` |
| Word `.docx` | `python-docx` | 内置 `zipfile` + XML 解析（段落、表格；批注/文本框可能缺失）→ macOS `textutil` | `pip install python-docx` |
| Excel `.xlsx` | `openpyxl` | 内置 `zipfile` + XML 解析（共享字符串、内联字符串、布尔；合并单元格/公式值等可能不完整） | `pip install openpyxl` |
| PPT `.pptx` | `python-pptx` | 内置 `zipfile` + XML 解析（按幻灯片文本段落；备注页/表格结构可能缺失） | `pip install python-pptx` |
| 旧格式 `.doc/.rtf/.odt` | macOS `textutil` → `libreoffice` | — | `brew install --cask libreoffice` |
| 旧格式 `.xls/.ods` | `libreoffice`（仅第一个工作表） | — | `brew install --cask libreoffice` |
| 旧格式 `.ppt/.odp` | `libreoffice` 转 PDF 再提取文本 | — | `brew install --cask libreoffice` |

- 每次调用都重新探测环境（不缓存）：会话中途装上库，下一次 `read_document` 立刻用上新库，无需重启。
- 工具结果头部标明格式、范围、实际使用的工具与文件大小；兜底解析会附提示“未安装 X，已用内置 zip/XML 解析兜底…安装后更完整：<命令>”。
- 输出超过 `max_chars` 会截断并提示可用 `pages` / `sheets` / `slides` 分段读取；扫描件/图片型 PDF 提取不到文本时会提示可能原因与 OCR 建议（如 `brew install tesseract-lang ocrmypdf`）。
- 内置系统提示（工具开启时自动附加在用户系统提示之前，`/system` 里不会显示）规定了流程：读文档先调 `read_document`；返回缺依赖时把安装命令告诉用户，经同意后用 `run_command` 安装（确认框）并重试；兜底结果不完整或扫描件读不出时如实说明，不编造内容。
- `run_command` 命中安装类命令（`pip`/`pip3`/`python -m pip install`、`brew install/upgrade`、`npm install`、`conda install`、`apt install`、`uv pip install` 等）时，确认框会多出一行黄色警告“⚠ 疑似安装软件包：会修改本机 Python 环境或系统软件，请确认命令与来源可信”。
- `/docs` 随时体检：按格式族列出 ✅ 可用（专用工具）/ ⚠️ 兜底（内置解析 + 可选增强命令）/ ❌ 缺失（安装命令），并显示当前解释器路径（pip 命令针对该解释器生成）。
- `/file <文档> [问题]` 也走同一套转换：结果以 `[文档: 路径｜格式｜范围｜工具: xxx]` 块加入对话，按上下文预算截断；失败时给出 `[文档读取失败: …]` 与安装提示。

### 6.2.2 表格汇总（table）

**用户只说自然语言**，例如：「把销售表按月份汇总北京地区的金额，算一下平均，再把结果存成新表」。
`filters`、`agg`、`group_by`、`overview/query/export` 等参数与操作名都是**模型内部调用细节**，用户不需要了解或输入；口径不清时助手会用中文选择题确认，不会要求用户提供参数语法或代码。

| 用户这样说（自然语言） | 助手内部做什么（不需用户操作） |
|---|---|
| 「按月份汇总北京地区的金额，顺便算平均」 | 看表头 → 筛选地区 → 按月份分组求和/均值 → 先用中文说明口径再给结论 |
| 「把金额超过 1000 的明细另存到桌面新表」 | 筛选后导出新的 `.xlsx`/`.csv`，弹确认框显示目的、列与前几行 |
| 「这份表有哪些列、多少行」 | 看工作表、行列数与列概况 |

**工具选型（系统提示【工具选型规则】已内置，与下表一致）**：

| 需求 | 用哪个工具 | 说明 |
|---|---|---|
| 求和 / 均值 / 计数 / 极值、按列筛选、分组统计、导出汇总表 | `table` | **不论表大小**一律用 `table` 确定性计算，禁止用 `read_document` 读原文再心算 |
| 看 PDF / Word / PPT，或浏览表格原文明细 / 备注（不做计算） | `read_document` | 文档转文本，受字符上限约束 |
| 只想瞄一眼 CSV 前几行原文 | `read_file` | 轻量文本读取 |

**模型内部参数参考（用户无需输入；实现位于 `qwen4chat/table.py`）**：按 `overview → query → export` 三步执行：

| operation | 作用 | 确认 |
|---|---|---|
| `overview` | 返回工作表、行列数、表头、前 5 行与每列空值/唯一值概况（数值列会标注） | 免确认 |
| `query` | 按 `filters` 筛选，按 `group_by` 分组，按 `agg` 做 `sum/count/avg/min/max`，可 `sort_by`/`desc`/`limit` | 免确认 |
| `export` | 把结果另存为新的 `.xlsx` 或 `.csv`，弹确认框显示目的、目标路径、前几行预览 | **需确认** |

- 支持 `.csv` / `.tsv` / `.xlsx` / `.xlsm` / `.ods` / `.xls`。`.xlsx`/`.xlsm` 读优先 `openpyxl`、缺库用内置 zip/XML 兜底；`.ods` 用纯标准库 zip/XML 直读（多工作表、`number-columns-repeated`/`number-rows-repeated` 展开、折叠巨型重复空行）；`.xls` 是 OLE2/BIFF 旧二进制格式，检测本机 `soffice`/`libreoffice` 无头转 `.xlsx` 后读取，缺转换器时提示 `brew install --cask libreoffice` 或先另存为 `.xlsx`/`.csv`。CSV 自动识别 UTF-8（含 BOM）与 GBK。
- `filters` 两种写法：简写字符串 `'地区=北京; 金额>=1000; 备注非空'`，或对象数组 `[{"column": "金额", "op": ">", "value": "1000"}]`；运算符 `=` `!=` `>` `>=` `<` `<=` `contains` `empty` `not_empty`。大小比较时两边都能转数字就按数值比，否则按文本比；`>`/`>=`/`<`/`<=` 遇到不可比值直接判不匹配。
- `agg` 形如 `{"金额": ["sum", "avg"], "*": "count"}`；`group_by` 有值而 `agg` 未填时默认按分组行数统计。非数值单元格在数值聚合中会被跳过并在结果中注明数量。
- 导出 `.xlsx` 用纯标准库最小 OOXML 生成器（inlineStr + 数值单元格，单工作表「汇总」），**不依赖 openpyxl**；导出 `.csv` 带 UTF-8 BOM 方便 Excel 打开。只写单元格值，不含样式、公式、合并单元格与多工作表。
- **安全边界**：`export` 的目标必须尚不存在，已存在直接拒绝并提示换名，绝不覆盖原始表格；确认框第一行显示 `purpose`，非 TTY 默认拒绝。导出最多 20,000 行，单表读取最多 100,000 行 / 200 列。
- **确认框性能与行数口径**：弹框前只扫描源表前 2,000 行做预览、展示前 5 行结果，且不预生成完整导出文件；确认后才按全表重新计算并写入，框内会提示预览口径。读取时自动裁掉表格末尾的整行空白（Excel 格式化空行、CSV 末尾空行），中间空行保留，避免行数与统计口径虚高。
- 内置系统提示包含【工具选型规则】、【表格汇总规则（table）】与【交互规则】：明确「用户只用自然语言、参数由模型内部生成、绝不向用户展示参数语法」；按场景选工具，先 `overview` 再 `query`，用中文说明分组口径与过滤/忽略情况，需留文件时再 `export`，并附带仅供模型使用的参数示例。

### 6.3 确认交互（CC 风格）

调用 `write_file`、`run_command` 或 `table(operation=export)` 时会暂停，用带颜色的边框展示将要执行的操作，下方是编号选项：

```text
╭─ 写入文件 ────────────────────────────────────────────────────────────────╮
│ demo.py · 覆盖已有文件（32 字节 → 36 字节）                               │
│ 改动 +1 -1                                                                │
│ --- 原文件                                                                │
│ +++ 修改后                                                                │
│ @@ -1,2 +1,2 @@                                                           │
│  def add(a, b):                                                           │
│ -    return a + b                                                         │
│ +    return a + b + 1                                                     │
╰───────────────────────────────────────────────────────────────────────────╯
  ❯ 1. 允许本次
    2. 本会话总是允许 write_file（仍会备份并做语法检查）
    3. 拒绝并说明原因
↑↓ 选择 · 数字键直选 · Enter 确认 · Esc 取消
```

- 操作键：`↑↓` 移动高亮（默认在第 1 项）、数字键 `1/2/3` 直选、`Enter` 确认、`Esc` 取消（视为拒绝）；也兼容旧习惯的 `y`=允许本次、`a`=本会话总是允许、`n`=拒绝
- `run_command` 的框内第一行显示模型填写的 `purpose`（目的），没填时显示“目的：（未说明）”；随后是 `$ 命令`、超时时间与工作目录。疑似安装软件包的命令加黄色警告“⚠ 疑似安装软件包：…”；命令超过 200 字符或含 3 个及以上子命令（2 个以上 `;`/`&&`/`||`）时加黄色警告“⚠ 命令较长（N 字符，k 个子命令），建议拆成小步逐条确认”
- `write_file` 的框内同样第一行显示目的，随后是路径/字节数、改动统计与着色 unified diff
- `table(export)` 的框内第一行显示目的，随后是新文件路径、结果行列数、列名与前几行预览，并黄色提示“仅写新文件，不覆盖原表；导出内容不含样式、公式与合并单元格”；目标已存在时直接显示“⚠ 目标文件已存在，拒绝覆盖”
- `write_file` 的框内显示着色 unified diff：`+` 绿色、`-` 红色、`@@` 青色、上下文暗色；超过 80 行时只显示前 80 行并注明“还有 N 行未显示”；新建文件时 `--- /dev/null`、全部为 `+` 行；原文件是二进制或超过 400KB 时不显示 diff；内容无变化会注明“（内容无变化）”
- 选 `3`（拒绝）后会提示输入拒绝原因（可留空，直接回车跳过）；模型会收到「用户拒绝执行该工具调用」以及「用户说明：<原因>」，可据此换方案
- 选 `2`：本会话内该工具不再询问（只保存在内存，不写入会话文件）；`write_file` 自动允许后**仍会**备份并做语法检查与回滚
- 非交互环境（管道、脚本）下，写文件与执行命令默认拒绝
- 工具执行期间按 `Ctrl+C` 可中断；后续未执行的工具会标记为未执行，并结束本轮

### 6.3.1 write_file 的写入安全

模型写代码时的四道保护：

1. **写入前看 diff**：确认框里显示将要发生的精确改动（见上），不是只看“字节数 + 预览前 100 字”。
2. **自动备份**：覆盖已有文件前，先把原文件复制到 `~/.qwen4-chats/backups/<文件名>.<路径哈希>.<时间戳>.bak`；每个目标只保留最近 **20** 份，旧备份自动清理。同名但不同目录的文件用路径哈希区分，互不覆盖。
3. **原子写入**：先写同目录临时文件（`.q4write-*.tmp`）并 `fsync`，再 `os.replace` 替换；已有文件保留原权限位，新文件权限 0644。写入中断不会留下半截文件。
4. **写入后语法检查，失败自动回滚**：
   - `.py`：`compile()` 检查 Python 语法
   - `.sh` / `.bash`：`bash -n`；`.zsh`：`zsh -n`；无扩展名但首行是 `#!/bin/bash`、`#!/bin/sh`、`#!/bin/zsh` 的脚本也按对应 shell 检查
   - `.json`：`json.load` 解析；`.toml`：`tomllib` 解析
   - 检查不通过时：已有文件从备份恢复原内容，新建文件直接删除；工具结果以 `[已回滚]` 开头并附上具体报错，模型能看到错误并自行修正后重写

**修改运行中的 qwen4-chat 本身**：当 `write_file` 的目标是入口脚本 `qwen4-chat.py` 或 `qwen4chat/` 包内源码时，确认框顶部会多出一行黄色警告“⚠ 正在修改运行中的 qwen4-chat：改动重启后生效”，工具结果也会提示重启；退出时若本次会话改过自身代码，会再提醒一次“请重新启动后使用新代码”。当前进程不会热重载。

### 6.4 开关与查看

- `/tools`：查看当前开关、轮数上限和工具清单
- `/tools off` / `/tools on`：关闭 / 开启工具调用（关闭后请求中不携带 `tools`）
- 启动参数 `--no-tools`：本次启动默认关闭
- 开关状态随会话保存（`tools` 字段）

### 6.5 历史与导出

- 工具调用记录以标准格式保存在会话历史中：`assistant` 消息含 `tool_calls`，工具结果以 `role="tool"` 消息保存（含 `tool_call_id` 与 `name`）。
- `/export` 会把工具调用渲染为“工具调用：- 调用 `xxx`：`参数`”，工具结果渲染为“## 工具结果 xxx”。
- `/compact` 的转录中工具调用显示为 `[调用工具] name(args)`，工具结果显示为“工具结果: …”。
- 请求失败或空回复时，本轮所有消息（含工具消息）会整体回滚，可用 `/retry` 重发。

### 6.6 安全提示

- 工具以当前用户权限运行；`run_command` 可执行任意 shell 命令，`write_file` 可覆盖文件——确认前请看清框内的命令 / 路径 / diff。`write_file` 有备份、原子写、语法检查与自动回滚，但语法正确不等于逻辑正确，改动仍应自行复核（备份在 `~/.qwen4-chats/backups/`）。
- 模型可能被对话或文件内容中的提示注入诱导调用工具；不需要时用 `/tools off` 或 `--no-tools` 关闭。
- 需要更严格的隔离时，可在受限用户或容器内运行本脚本。

---

## 7. 上下文管理

### 7.1 `/ctx`

输出示例：

```text
上下文：约 1,234 tokens / 98,304（1.3%）· 剩余约 97,070 tokens
消息数：4 · 历史摘要：无 · 系统提示：有 · 思考：开 · 视觉：关 · 工具：开 · 模型：qwen4-35b-a3b-abliterated
```

- 估算口径：CJK 1 字≈1 token，ASCII 4 字符≈1 token，另加每条消息与工具调用的结构开销；图片按每张 2048 tokens 估算。
- 有图片时会额外显示图片张数与估算说明。
- 估算占用 ≥ 80% 时提示用 `/compact` 或 `/new`。

### 7.2 发送前告警

发送前若“历史 + 新输入”预计超过 `n_ctx` 的 85%，会打印提示建议先 `/compact` 或 `/new`。

### 7.3 `/compact`

- 把当前历史压缩成中文摘要；摘要保存在 `summary` 字段并拼进 system 层（不再占用 user 消息位，避免连续 user 消息导致模板报错）。
- 转录按 `n_ctx` 的 70% 预算自适应截断：先缩小每条消息的字符上限，仍超预算时丢弃最旧的消息。
- 压缩请求静默执行（不把摘要流式打到终端）、关闭思考；中断或失败时历史保持不变。
- 压缩成功后清空 `history`，后续提问基于“系统提示 + 摘要 + 新对话”。
- 再次压缩时会把已有摘要一并带入，避免信息丢失。

### 7.4 `/undo` 与 `/retry`

- `/undo`：撤销最近一轮（到上一个 user 消息为止），并立即保存会话状态。
- `/retry`：重发上一条提问。请求失败或空回复时输入会暂存在内存中，`/retry` 可直接重发；也会从历史末尾找出上一轮 user 提问重新发送。

---

## 8. 会话管理

- 保存位置：`~/.qwen4-chats/<名字>.json`（可用 `QWEN4_CHAT_DIR` 改目录）。
- 自动保存：每轮成功回复后自动保存；退出时若历史或摘要非空也会保存；未命名会话保存为 `last`。
- `/save 名字` 会同时把当前会话名设为该名字；`/load 名字` 恢复历史、系统提示、摘要、思考开关、工具开关与模型。
- 会话文件字段：`name`、`model`、`system`、`summary`、`thinking`、`tools`、`updated`、`messages`。

### 8.1 存储格式（Q4C1）

- 写入前：UTF-8 JSON → zlib 压缩 → 与固定密钥 `qwen4-local-chat-v1` 逐字节 XOR → base64 → 加 `Q4C1:` 前缀。
- 文件内容不是明文 JSON，直接查看或搜索看不到对话内容。
- 权限：文件创建即 `0600`；写入采用“临时文件 + `os.replace`”原子替换，避免中断留下半个文件。
- 兼容：读取时若文件不带 `Q4C1:` 前缀，按旧版明文 JSON 解析；旧版把摘要存为第一条 user 消息的格式会自动迁移到 `summary` 字段。
- 注意：这是固定密钥混淆，不是强加密——能读取脚本的人即可解密，定位是“防君子不防小人”。

### 8.2 导出

- `/export [路径]` 生成**明文** Markdown（含会话名、模型、导出时间、系统提示、历史摘要、对话、工具调用与结果），提示语为「已导出（明文 Markdown）」。
- 默认路径 `~/.qwen4-chats/<会话名>.md`。

---

## 9. 输入历史（上下键）

- 默认：只保存在当前进程内存中，退出即失，不写入磁盘；本次会话内上下键可用。
- 开启持久化：启动前设置环境变量

  ```bash
  QWEN4_INPUT_HIST=1 ~/tools/qwen4-chat.py
  ```

  启动时从 `<会话目录>/.history` 读取最近 200 条到内存（供上下键使用）；退出时把最近 200 条写入。历史记录在提交输入时追加（含 `/` 命令、粘贴内容与多行输入）。
- 存储格式：与会话相同的 Q4C1 格式（zlib + XOR + base64），权限 `0600`，原子写入；文件里看不到明文输入。明文内容是 JSON 数组，多行输入里的换行原样保留；旧版按行保存的 `.history` 仍可读入。
- 旧版明文 `.history` 在开启后首次读取仍可识别，下次退出保存时自动转为加密格式。
- 关闭方式：不设置 `QWEN4_INPUT_HIST`（默认）；删除 `.history` 文件即可清空已保存历史。
- 提示：输入历史包含你敲过的所有原始行（含 `/` 命令、误输入、粘贴内容），如担心敏感内容请保持默认关闭。

---

## 10. 系统提示、预设与模型

- `/system 文本` 设置系统提示；`/system` 查看；`/system clear` 清除。
- `/preset` 预设：
  - `code`：资深软件工程师，先结论后解释，代码完整可运行
  - `review`：严格代码审查员，按 Critical/Important/Minor 列问题并给修复建议
  - `translate`：专业翻译，只输出译文并保持格式
  - `explain`：技术讲师，先一句话定义再给具体例子
- `/model [名字]` 查看或切换模型别名（切换后影响后续请求，随会话保存）；参数匹配已登记端点/实例（用途名、实例 ID、`host:port`）时改为切换真实实例：更新请求地址与令牌、重探上下文与视觉，并显示实例信息与可用端点列表。会话保存时记录端点，跨端点加载会提示（可 `/model <端点>` 切回）。远端实例经接入层携设备令牌，本机直连免令牌。

---

## 11. `/args` 服务端参数查询

输出内容：

- 服务：运行中 / PID / 构建号
- 模型：别名 · 量化类型（如 `IQ4_XS - 4.25 bpw`）
- 文件：模型文件路径
- 上下文：`n_ctx` · 槽位数 · 视觉开/关
- 启动命令：完整命令行自动折行
- 关键参数：带中文说明的参数表（共 21 项：`-m`、`--alias`、`-ngl`、`-fa`、`--jinja`、`-np`、`-ot`、`-c`、`-ctk`、`-ctv`、`--cache-ram`、`--cache-disk`、`--cache-disk-max-size`、`--cache-disk-min-tokens`、`--temp`、`--top-p`、`--top-k`、`--min-p`、`--no-reasoning-preserve`、`--host`、`--port`）

数据来源与降级：

- `/props`：构建号、模型别名与量化类型、模型路径、`n_ctx`、槽位数、`modalities.vision`
- `~/tools/qwen4.cmd`：`qwen4-start.sh` 启动时逐行记录的参数
- `~/tools/qwen4.pid`：进程号
- 若 `qwen4.cmd` 缺失：用 `pgrep -f llama-server` + `ps -p PID -o args=` 兜底
- 若 `/props` 无响应但进程仍在：显示「服务：/props 无响应，仅显示进程命令行」并继续显示启动命令

---

## 12. 文件与目录一览

| 路径 | 说明 |
|---|---|
| `~/projects/qwen4-chat/` | 代码仓库（git，MIT，GitHub 仓库名 `llm-butler`）：`qwen4-chat.py` 入口、`qwen4chat/` 包（13 个模块）、`scripts/`、`tests/`、`.github/workflows/`、README、本手册 |
| `~/tools/qwen4-chat.py`、`~/tools/qwen4-*.sh` | 指向仓库文件的符号链接（旧命令照常可用） |
| `~/tools/qwen4-chat.py.bak-*` | 拆分前的单文件备份（保留不动） |
| `~/tools/qwen4.pid` / `qwen4.cmd` | 服务 PID 与启动参数记录 |
| `~/tools/qwen4.log` | 服务日志 |
| `~/tools/qwen4-cache/` | 磁盘 prompt 缓存（可删） |
| `~/.qwen4-chats/*.json` | 会话文件（Q4C1 非明文） |
| `~/.qwen4-chats/*.md` | `/export` 导出的明文 Markdown |
| `~/.qwen4-chats/.history` | 输入历史（仅 `QWEN4_INPUT_HIST=1` 时写入，Q4C1 格式） |
| `~/.qwen4-chats/backups/` | `write_file` 覆盖前的原文件备份（每个目标保留最近 20 份） |

---

## 13. 常见问题

**Q1：提示“服务未响应 / 无法连接服务”？**
先运行 `~/tools/qwen4-start.sh`（默认文本档，约 40 秒加载；需要图片时用 `--vision`）。服务未启动时脚本仍可进入，但发送会失败并保留输入供 `/retry`。

**Q2：`/img` 提示“当前服务为文本档”？**
当前实例未加载视觉模块。执行 `~/tools/qwen4-stop.sh && ~/tools/qwen4-start.sh --vision` 切到视觉档；mmproj 不支持热加载。

**Q2b：视觉档下出现 `Compute error` / `Insufficient Memory`？**
32GB 内存的机器上，视觉档 64K 上下文可能触发 Metal 显存不足（日志中为 `kIOGPUCommandBufferCallbackErrorOutOfMemory`）。一旦出现，服务端计算后端会保持错误状态，`/retry` 也无效，必须先重启服务。建议降低上下文并限制图片 token：
`QWEN4_CTX=32768 LLAMA_ARG_IMAGE_MAX_TOKENS=1024 ~/tools/qwen4-start.sh --vision`；仍不稳定时用 `~/tools/qwen4-start.sh` 回到文本档 96K（稳定，但图片不可用）。
脚本已能识别这类 SSE 错误并打印真实原因与处理建议（旧版只会显示“[已中断或请求失败]”）。

**Q3：`/img` 读取剪贴板提示没有图片？**
确认剪贴板里是图片（PNG/TIFF/JPEG），或安装 `pngpaste`（macOS）。也可以先保存为文件再用 `/img <路径>`。

**Q4：工具调用被拒绝？**
`write_file`、`run_command` 在非交互环境（管道/脚本）默认拒绝；交互式下在确认框里用 `↑↓`/数字键选择后回车（默认第 1 项“允许本次”，`Esc` 取消）。不想用工具时 `/tools off`。

**Q5：模型一直循环调用工具？**
单轮最多 8 轮，达到上限会自动停止并强制文本收尾；也可随时 `Ctrl+C` 中断。

**Q6：上下文超限报错？**
先 `/compact` 压缩历史，或 `/new` 开新会话；长文件用 `/file` 会按预算截断。

**Q7：如何查看当前服务的视觉/工具/上下文状态？**
输入 `/ctx`（含视觉、工具开关与估算用量）和 `/args`（服务端启动参数）。

**Q8：旧版会话打不开？**
直接 `/load 名字`，脚本兼容旧版明文 JSON 与旧版摘要格式；加载后首次保存会自动转为 Q4C1 格式。

**Q9：输入历史会泄露吗？**
默认不落盘；只有设置 `QWEN4_INPUT_HIST=1` 才会写入 `.history`，且为 Q4C1 格式、权限 `0600`。注意 Q4C1 是固定密钥混淆，不是强加密。

**Q10：想恢复优化前的脚本？**
```bash
cp ~/tools/qwen4-chat.py.bak-20270101-0220 ~/tools/qwen4-chat.py
```

**Q11：回答文字错位、被截成碎片，或 `⚡ … tok/s` 状态栏夹在对话里？**
这是旧版状态栏的缺陷：状态栏直接画在最后一行并用保存/恢复光标定位，正文写满屏幕触发滚动后状态栏会被卷入正文，恢复的光标行列也随之错位，后续文字被清行序列擦掉。现已改为运行期间用 DECSTBM 把滚动区限制在 `1..rows-1`，状态栏独占最后一行，退出时恢复。若终端仍显示异常，可执行 `printf '\033[r'` 或 `reset` 恢复终端状态。

**Q12：聊了一阵子后“刷不动”，回答只在最后一行刷新、答完又清掉？**
不是缓冲区限制，而是光标落在了滚动区之外的最后一行（状态栏行）。滚动区是 `1..rows-1`，终端只在滚动区内换行滚动；光标在最后一行时 `\n` 不会滚动，正文每行都叠在同一行覆盖，结束时 `clear_status()` 又把它擦掉，于是什么也看不清。触发条件有两个：启动时 shell 提示符停在最后一行；或中途缩放终端窗口（终端缩放会把滚动区重置为整屏并把光标重排到屏幕底部）。旧实现用 DECSC/DECSTBM/DECRC 保存和恢复光标，恢复的位置可能正好在最后一行。现已在建立滚动区后加 `CSI 1 A` + `CSI 1 B` 把区域外的光标夹回区域底行（区域内等价于不动），并在行编辑器重绘、每次请求开始、状态栏刷新时检测尺寸变化重建滚动区；退出时 `CSI r` 之后也会恢复光标，不再跳回左上角。若旧版本仍出现，缩放一下窗口或重开即可恢复。

**Q13：模型说读不了 PDF / Excel / PPT，或提示缺工具？**
先输入 `/docs` 看当前解释器下各格式的体检结果：✅ 可用 / ⚠️ 仅兜底 / ❌ 缺失，以及对应的安装命令。缺库时模型调用 `read_document` 会收到带安装命令的错误，它会告诉你需要装什么，并请求用 `run_command` 执行安装——确认框里核对命令（安装类命令会有黄色警告）后选“允许本次”，装完它会自动重试 `read_document`。也可以自己按 `/docs` 给出的命令安装，安装后无需重启（每次调用重新探测）。`.xlsx` / `.pptx` 没有专用库时仍可用内置 zip/XML 兜底读取，只是备注页、合并单元格、公式计算值等细节可能缺失。扫描件/图片型 PDF 没有文本层，需要先 OCR（如 `brew install tesseract-lang ocrmypdf`）或换可复制文字的版本。

---

## 14. 快速示例

```text
❯ /preset code
❯ /file ~/tools/qwen4-chat.py 解释 stream() 的流程
❯ /img ~/Desktop/error.png 这个报错什么意思
❯ 帮我看看 /tmp 下有哪些日志文件，并统计每个文件行数
  → 工具 list_dir {"path": "/tmp"}
  → 工具 run_command {"command": "wc -l /tmp/*.log"}
  ╭─ 执行命令 ────────────────────────────────────────────────────────────╮
  │ $ wc -l /tmp/*.log                                                    │
  │ 超时 30s · 工作目录 /Users/you                                        │
  ╰───────────────────────────────────────────────────────────────────────╯
    ❯ 1. 允许本次
      2. 本会话总是允许 run_command（不再逐条确认）
      3. 拒绝并说明原因
  （回车 = 允许本次）
❯ /compact
❯ /export ~/Desktop/chat.md
❯ /exit
```

---

## 15. 仓库、测试与二次开发

### 15.1 仓库与模块

代码在 `~/projects/qwen4-chat`（git 仓库，公开于 GitHub `seeker0733/llm-butler`，MIT 许可；旧名 `qwen4-chat` 自动跳转），`~/tools/` 下的 `qwen4-chat.py`、`qwen4-*.sh` 与 `butler-srv-*` 是指向仓库文件的符号链接。每次推送由 `.github/workflows/tests.yml` 在 macOS 上自动跑全量测试。模块划分见仓库 `README.md` 的“目录结构”：`config`（配置/state）、`ui`（样式/渲染/状态栏）、`store`（会话/历史）、`server`（服务探测/参数）、`client`（流式请求/消息组装）、`endpoints`（CLI 多端点注册表：本机直连 + 远端实例，`endpoints.json` 0600）、`media`（图片）、`tools`（工具/确认框/写入安全）、`docs`（文档转文本与工具探测）、`table`（表格概览/筛选分组统计/最小 OOXML 写入）、`gateway`（轻量私有接入层：转发/令牌/通道控制/主机状态/分层日志）、`service`（产品化 `butler-srv-*` 编排）、`qr`（零依赖二维码 PNG）、`lineedit`（行编辑器）、`commands`（斜杠命令）、`app`（主流程）。`app` 与 `commands` 互相引用，用函数内延迟导入避免循环依赖。

### 15.2 运行回归测试

```sh
cd ~/projects/qwen4-chat
python3 -m unittest discover -s tests        # 320 项，约 100 秒
python3 -m unittest discover -s tests -p "test_tools.py"   # 只跑某个文件
```

测试不依赖真实模型服务：`tests/helpers.py` 提供临时会话目录、mock llama-server（可编排流式分片/思考/工具调用/错误/慢速延迟）、`pty` 会话驱动和迷你 VT 模拟器。覆盖：

| 文件 | 覆盖内容 |
|---|---|
| `test_store.py` | Q4C1 往返、会话保存/加载/旧格式迁移、输入历史 JSON 持久化、导出 |
| `test_ui.py` | 去色、显示宽度、Markdown 渲染跨分片、非 TTY 不启用滚动区 |
| `test_tools.py` | 9 个工具的实现与错误、`run_tool_call` 参数校验/非 TTY 拒绝/中断、安装类命令与长命令检测、purpose 显示、长输出提醒、拒绝模板、`ask_user` 校验与非 TTY 分支 |
| `test_docs.py` | 文档转文本：docx/xlsx/pptx 的 zip/XML 兜底（段落、表格、多表、幻灯片排序）、PDF 后端选择/分页/截断/加密、旧格式缺工具提示、`probe` 体检、`read_document` 工具、`read_file` 拒绝文档、`/docs`、`/file` 文档块、内置系统提示 |
| `test_gateway.py` | 令牌存储（仅摘要）、L0/L1/L2 分层日志与过期、排队与踢人释放槽位、主机状态中文结论与指标、HTTP 鉴权/SSE 转发/上游鉴权/设备管理/踢人后排队请求继续执行 |
| `test_qr.py` | 二维码定位/时序/格式结构、PNG 生成、版本 1–9 真实解码（有 OpenCV 时）、容量与中文 UTF-8 |
| `test_service.py` | 自动配置与 0600 凭证、网络自动探测、沙箱变量剥离、真实接入层起停、中文状态与指标、本机免密管理页、扫码与新增设备令牌 |
| `test_approval.py` | 申请码一次性与过期清理、pending 业务请求 403、owner 批准与设备 nonce 一次性领取、管理员角色与 owner 边界、模型宕机时控制面仍可用、`butler-srv-connect` 审批辅助 |
| `test_multinode.py` | 旧部署零迁移（默认实例 `dir=""`、端口沿用）、实例按用途名/ID 解析与歧义报错、新增实例自动分配端口与隔离目录、用途名持久化、`status_all` 主机级总览与单实例展开、命名引导（已命名跳过/非交互不阻塞）、CLI 多端点（local 动态跟随 BASE、直签连接串登记与 0600、申请码串拒绝、歧义、切换/移除回退 local）、会话端点绑定与跨端点加载提示、协议身份块（`/v1/me` 与 `/v1/status`、`/admin/status` 携带 host/instance/protocol_version、pending 可查自身角色不可用业务面、L0 日志关联 host_id+instance_id、实例接入层端到端身份注入） |
| `test_table.py` | CSV/TSV/XLSX 读取（共享字符串、内联字符串、多表、缺 `r` 属性、GBK/BOM、错误）、overview、筛选/分组/聚合/排序/截断、导出 `.xlsx` 与 `.csv`、拒绝覆盖、`docs.extract` 回读、`table` 工具按需确认与确认框预览 |
| `test_write_safety.py` | 备份与保留份数、权限保留、原子写、语法检查与回滚、自改检测、diff 预览、确认框布局 |
| `test_commands.py` | 各斜杠命令、`/compact` `/undo` `/retry`、CLI 解析 |
| `test_chat.py` | 流式/思考分隔/错误负载/HTTP 错误/连接失败、工具循环与 8 轮上限、`/retry` 回滚、图片发送 |
| `test_media.py` | `/img` 参数解析、图片编码与大小限制、剪贴板读取 |
| `test_pty.py` | 命令菜单（21 条/前缀过滤/无匹配/↑↓ 选择/Esc）、Tab 补全、光标编辑、宽字符、窄终端、历史跨会话 |
| `test_multiline.py` | Shift/Alt/Ctrl+Enter（CSI u）、`ESC CR`、`Ctrl+J`、modifyOtherKeys、`\` 续行、跨行退格、括号粘贴、多行历史、管道模式 |
| `test_confirm.py` | 确认框真实按键：默认允许、数字键 2 总是允许、3 拒绝并回传原因、↑↓ 与 Esc、`y/a/n`、语法错误回滚、长命令下上下键重绘不漂移/不重复提示、purpose 显示、`ask_user` 选择题（推荐项高亮/数字键 4 直选/↑↓/Esc 取消） |
| `test_screen.py` | DECSTBM 建立/恢复、长回答滚动无状态栏残留、慢流时状态栏显示与清除、光标在最后一行时夹回区域内（启动/缩放）、退出不跳回左上角 |

### 15.3 私有服务的用户命令（butler-srv-*）

面向日常使用与交付，用户只需记住五条命令，不需要理解令牌、口令、`QWEN4_GATEWAY_*` 变量：

```sh
~/tools/butler-srv-start [--name 实例] [--add] [--vision] [--local|--lan|--tailscale] [--port N]
~/tools/butler-srv-status [--name 实例] [--details]
~/tools/butler-srv-connect [--name 实例] [--request "备注"] [--pending] [--approve ID | --reject ID] [--new-device "备注"] [--open]
~/tools/butler-srv-admin [--name 实例] [--print]
~/tools/butler-srv-stop [--name 实例]
```

- `start` 默认同时启动模型与接入层；首次运行自动生成 `~/.qwen4-chats/gateway.json`（仅摘要）、`gateway-access.txt`（0600，含连接串与管理口令）、`connect.png`（App 扫码二维码）。网络默认优先 Tailscale 私有网络，探测不到则退回 `127.0.0.1`，绝不默认公网暴露；监听非本机地址时另开 `127.0.0.1` 回环监听，保证本机管理不受外部网络状态影响。
- `status` 第一层只给中文结论（如「一切正常，可以随时使用」「视觉未启用，暂不能发图」「主机内存较紧张」）；`--details` 才展开模型、视觉、上下文、槽位、排队、速度、内存与缓存等技术指标。
- `connect` 显示连接串与二维码路径；推荐 `--request` 生成 10 分钟一次性申请二维码（`request.png`，不含可用令牌），手机扫码提交申请后由 owner 在管理页批准或 `butler-srv-connect --approve <ID>` 批准，设备凭申请码与本机 nonce 一次性领取正式令牌；`--pending` 查看待批准设备；`--new-device` 为 owner 在主机前直接签发令牌（跳过审批，兼容旧用法）。owner 由主机侧部署确立，管理员由 owner 从已批准设备提升且不可变更角色或 owner 凭证。
- 控制面与业务面故障域隔离：`/v1/status` 与 `/admin/*` 不占模型槽位、不排队，模型未就绪或卡死时仍可查看中文状态、审批设备与踢人。
- `admin` 在本机默认浏览器打开 `http://127.0.0.1:<port>/admin`，由回环专用接口 `/admin/local-token` 自动填入管理口令；该接口对非本机请求返回 403，口令不出现在 URL 中。
- `stop` 一起停止接入层与模型；单独起停模型仍可用 `qwen4-start.sh` / `qwen4-stop.sh` 作排障手段。
- **多实例（P2-0）**：实例清单在 `~/.qwen4-chats/servers.json`，主机身份在 `host.json`（`host_id` 稳定、`host_name` 可读）。`start` 无参数启动全部实例、`--name X` 只启动单个（按用途名或实例 ID）、`--add` 交互新增（用途名/模型路径/视觉档，自动分配空闲端口并隔离到 `instances/<id>/`）；实例尚无用途名时启动会引导一次（非交互环境不阻塞）。`status` 无参数给主机级总览（每实例一行中文结论），`--name X --details` 展开单实例。`stop` 无参数停全部。`connect` 多实例无参数逐个列出连接串，审批类操作（`--request/--pending/--approve/--reject`）需 `--name` 指定实例。旧部署零迁移：已有 `gateway.json` 的目录自动生成默认实例记录（`dir=""`），凭证与已绑定设备不受影响。
- 同族辅助命令：`butler-srv-stat`（最近请求速度/token 统计）、`butler-srv-mem`（内存/swap 速览）、`butler-srv-cc`（用本地模型启动 Claude Code）；旧名 `qwen4-stat.sh` 等软链仍指向新文件，不影响老习惯。聊天主程序保持 `qwen4-chat.py` 不变。

### 15.4 配套脚本的参数化

`scripts/` 下脚本的所有个人路径都可用环境变量覆盖，默认值保持原样（见 `README.md` 环境变量表）。例如换模型或换端口：

```sh
QWEN4_MODEL=~/gguf/other.gguf QWEN4_PORT=8081 ./scripts/qwen4-start.sh
QWEN4_PORT=8081 ./scripts/butler-srv-cc
QWEN4_LOG=~/tools/qwen4.log ./scripts/butler-srv-stat
```

### 15.5 修改代码的注意点

- 改完先跑一遍 `python3 -m unittest discover -s tests`。
- 让模型改代码时，`write_file` 会显示 diff、自动备份并做语法检查；改到 `qwen4-chat.py` 或 `qwen4chat/` 包内文件会提示“重启后生效”，退出时再提醒一次。
- 备份在 `~/.qwen4-chats/backups/`，需要手工回退时把对应 `.bak` 复制回目标路径即可（注意备份文件名里的 8 位路径哈希用于区分同名文件）。
