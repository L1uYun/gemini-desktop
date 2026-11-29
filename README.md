# gemini-desktop

用命令行驱动 macOS 上的 **Google Gemini 桌面端**（`/Applications/Gemini.app`）。

零第三方依赖（Python 3.9+ 标准库），走系统原生辅助功能（`AXUIElement`）注入和读取，
**不激活应用、不移动鼠标、不占用剪贴板**——你在别的窗口干活，Gemini 在后台跑任务。

适合把桌面版 Gemini 当成一个可以随时调用的「二脑」：脚本、Claude Code、Codex
或任何本地 Agent 都能像调普通命令行工具一样让它审代码、读文档、出方案。

## 它能做什么

```bash
# 让 Gemini 审一份方案，结果落盘
gemini-desktop ask --chat "方案审阅" --create -f /abs/path/to/spec.md --out /abs/path/to/reply.md

# 长任务丢后台，立刻拿到 taskId
TID=$(gemini-desktop ask --chat "方案审阅" --no-wait -m "逐个函数检查边界条件")
gemini-desktop poll "$TID" --wait --timeout 600

# 看边栏有哪些对话、Gemini 挂了哪些工作区
gemini-desktop chats
gemini-desktop folders

# 排查为什么调不通
gemini-desktop doctor --json
```

支持普通文本和 Markdown 代码块（Gemini 会把代码块渲染成 `code-widget-*` 气泡，CLI 会一并取回），
中英文界面都可以。

## 安装

```bash
git clone https://github.com/L1uYun/gemini-desktop.git
cd gemini-desktop
bash scripts/install.sh
```

脚本把 `bin/gemini-desktop` 软链到 `~/.local/bin/`（可用 `--bin-dir` 改），不复制源码，
`git pull` 之后立即生效。

### 前置条件

1. `/Applications/Gemini.app` 已安装并在运行，屏幕未锁定。
   （macOS 锁屏期间系统会挂起辅助功能访问，CLI 会返回 `screen_locked`。）
2. **系统设置 → 隐私与安全性 → 辅助功能** 里授权你调用它的终端应用。
   若从无终端环境运行，授权 `gemini-desktop doctor` 输出的 `tccPython` 那一项。
3. 想把本地目录挂给 Gemini 读写（`--workspace`），该目录要先在 Gemini 的「文件夹」菜单里出现过一次，
   用 `gemini-desktop folders` 可以核对。传已收藏的根目录即可，子目录同样能访问；
   挂载后 Gemini 可以读文件，也可以在该目录里创建文件。

## 命令一览

| 命令 | 用途 |
| --- | --- |
| `doctor` | 检查权限、锁屏、Gemini 是否就绪 |
| `chats [--all] [--limit N]` | 列边栏对话，默认只读最近 100 条（`--limit` 可调）；`--all` 扫全量历史并附菜单栏（慢） |
| `folders` | 列 Gemini 里已收藏的文件夹 |
| `new --title X [--workspace D]` | 新建 Task 对话 |
| `open --chat X` | 切到指定对话 |
| `read [--chat X]` | 读对话正文、忙碌状态、确认卡片 |
| `ask --chat X ...` | 提问，默认等到回复；`--no-wait` 只返回 taskId |
| `poll <taskId> [--wait]` | 查任务状态或阻塞等结果 |
| `tasks [--limit N] [--status S] [--reconcile]` | 列本机任务记录；`--reconcile` 把长时间没更新的 `in_flight` 记录标为 `abandoned`（默认 dry-run，加 `--apply` 才写盘，不删文件） |
| `model [名字] [--set-default]` | 查看/切换模型，可持久化为默认 |

`ask` 的提示词可以用 `-m "文本"`、`-f /abs/path/file.md` 或 `--stdin` 传入，三选一。
脚本和 Agent 读取输出时**一律加 `--json`**。

## 退出码

| 码 | 含义 | 怎么办 |
| --- | --- | --- |
| `0` | 成功（拿到回复，或异步提交成功） | 读 `reply` 或 `taskId` |
| `1` | 等待超时，或单次 `poll` 时任务仍在生成 | **不要重发**，用 `poll <taskId> --wait` 续接。若结果里带 `lastLookupError`：`conversation_not_found` 类说明找不到对话；`ax_tree_truncated` 说明对话太长、界面树仍被截断，当前无法可靠判断完成，建议换一个新对话继续 |
| `2` | 参数错误或环境未就绪 | 按 `error` 字段修：补辅助功能权限、亮屏、拉起 Gemini、核对对话标题。窗口被隐藏或不是全尺寸时返回 `app_hidden` / `app_not_full_view`，CLI 不会把窗口唤出来；先让 Gemini 窗口出现再重试。窗口被关闭时会自动恢复并尝试还焦点（受系统协作激活限制，best-effort）。`fresh_chat_lost` 表示新建对话在发送前被其它进程切走，已中止发送以避免串聊，直接重试即可。若 `doctor` 显示 running 但窗口一直缺失、Gemini 主进程接近 100% CPU，是应用本身卡死：退出并重开 Gemini 再试 |
| `3` | Gemini 弹了人工确认卡或澄清提问卡 | 在 Gemini 里选完提交，再 `poll <taskId> --wait` 接回结果；或一开始加 `--wait-attention` |
| `4` | 目标对话正在生成 | 只有加 `--fail-if-busy` 时才立即返回；默认会先等最多 60 秒。提交瞬间发现应用正在生成（例如另一个会话刚抢先发送）也会返回 `chat_busy` |

## 关键机制

### 前台焦点

常规 UI 操作全部走辅助功能接口，不激活应用、不动鼠标。新建或切换对话前还有一道
只读预检：窗口被隐藏或不是全尺寸时直接返回 `app_hidden` / `app_not_full_view`，
不会为了让命令成功把窗口唤出来。

例外路径有两类：窗口**已被关闭**（应用还在运行，但没有可用主窗口）时，CLI 会通过
文件 → 打开应用把窗口恢复出来；显式加 `--rename` 时 Gemini 会弹内联编辑器。这两条
路径都可能让 Gemini 露头，CLI 会在操作后尝试把原前台应用切回；受 macOS 14+ 协作激活
限制，「切回」是尽力而为，不保证瞬时完成。原本隐藏的窗口会再次隐藏。

实测：一次完整的「新建对话 → 发消息 → 等回复并取回」流程（不重命名），
以 5ms 间隔采样 2314 次前台应用，Gemini 成为前台 **0 次**；窗口叠放顺序同样 0 次变化。

### 对话寻址

Gemini 会自动给对话起标题，并在回复完成后**再改写一次**（`延迟复测五号` → `Fifth Retest Delay Scheduling`）。
所以标题不能当作稳定标识：

- CLI 把**每一个观察到的标题**都记进 `<state-dir>/aliases.json`，寻址时最近的实际标题优先，
  请求标题最后兜底；
- 排在前面的候选只查侧边栏快速区和「对话」菜单；只有最后一个候选才做全量侧边栏扫描和搜索弹窗兜底；
- 对话被改名后彻底找不到时，会核对「侧边栏最新对话的正文里有没有本任务的 id」，
  确认是目标才采纳，避免认错对话；
- 侧边栏长标题会被省略号截断：只有整批里唯一命中时才采用前缀匹配；`chats` 输出的截断标题
  也可以直接传给 `open --chat` / `ask --chat`，切换后按前缀验证。任一入口（侧栏、菜单、
  搜索、重命名）在**当前扫描范围内**发现多条候选都返回 `ambiguous_title`，不会猜一条。
- 侧边栏快速区只判断最近 80 行；快速区唯一命中且切换验证通过后，不会为了更早的同名行
  再扫全部历史。`--create` 的去重同样只比对最近 80 条与「对话」菜单。更早的同名对话
  可能被漏掉，这是为避免每次操作都做约 15 秒的全量扫描。

`--rename` 会让 Gemini 尝试把新对话改成请求标题，但它**不是稳定保证**：实测 Gemini 会在
改名后继续用首条消息生成/覆盖标题，部分已有对话的内联编辑器也不会出现。因此默认仍用
自动标题，CLI 通过任务标记校验和别名表保证寻址正确；需要固定标题时加 `--rename`，
接受一次前台激活和一次尽力而为的改名。

`--raw` 模式不携带任务标记：`ask --create --raw` 使用很短的提示词（折叠空白后不足 24 字符）时，
如果 Gemini 在 3 秒观察窗后继续改写标题，后续轮询可能找不到这个对话并返回
`conversation_not_found`（不会认错对话）。需要可靠续接时用默认模式，或让提示词更长。


### 完成判定

提示词会被包装成带哨兵的结构：开始标记是完整拼接的，完成标记则要求模型自己把两段拼起来输出，
所以**提示词回显永远不会被误判成完成**。

- 回复里出现本任务的完成哨兵且对话不忙 → 当轮立即完成（`ax_sentinel`）；哨兵之后的内容
  （例如界面树里错位出现的上一条回复尾块）不会混进本次回复；
- 模型漏输出哨兵时退化为内容稳定判定：文本内容和长度都必须不变，且稳定 12 秒
  （页面有拷贝按钮）或 25 秒（没有拷贝按钮）；`--raw` 模式为 4 秒 / 10 秒。
  门槛设这么高是因为多步任务中途的停顿不能被当成完成。

### 两种回执通道

- `--reply-mode ax`（默认）：Gemini 直接在聊天里回答，CLI 从界面提取。不需要任何目录授权。
- `--reply-mode auto` / `outbox`：允许或要求 Gemini 往 `<state-dir>/outbox/<taskId>.json`
  写结构化回执。只有该目录已在对应对话里被加成 Connected Folder 才会生效，
  否则自动回退到界面提取。反过来，只要 `poll` 发现了 outbox 文件就会优先消费它，
  `ax` 模式也不例外。

### 任务记录

`--no-wait` 派发后如果一直没人 `poll`，记录会停留在 `in_flight`。
`tasks --reconcile` 找出超过 `--older-than`（默认 2h）没有更新的记录并标为 `abandoned`：
默认只打印，加 `--apply` 才写盘，不删除任何文件，存在待消费 outbox 回执的记录会跳过。
`abandoned` 只是台账状态，显式 `poll <taskId>` 仍会继续检查，取到结果后照常变成 `completed`。

### 并发

可以同时向**不同对话**派多个 `--no-wait` 任务，然后交替 `poll`；Gemini 在窗口被切走后仍会继续生成（实测）。
同一个对话仍是一条队列，不要并发向它发送。`ask` 默认最多等目标对话空闲 60 秒，`--fail-if-busy`
会立即返回退出码 4。

只在真正读写 Gemini 界面的瞬间持有 `.gemini_ui.lock`，`ask` / `poll` 等待生成期间不占锁。
例外是 `new` 和 `ask --create --rename`：它们要等 Gemini 生成标题并稳定下来（最多约 40 秒），
这期间 UI 锁一直被占着，其它进程会排队等待。
配置文件、别名表、任务记录都走文件锁保护的原子读改写，慢进程不会覆盖别人已写入的结果。

## 环境变量

- `GEMINI_DESKTOP_STATE_DIR` — 状态、锁、回执、配置目录，默认 `~/.local/share/gemini-desktop`
- `GEMINI_DESKTOP_PYTHON` — 覆盖执行所用的 Python 解释器

## 默认模型

```bash
gemini-desktop model Neon --set-default   # 切到 Neon 并记住
gemini-desktop model --clear-default      # 取消约束
```

设置之后每次 `ask` 会在派发前自动把 Gemini 对齐到该模型。切换走「编辑 → 下一个/上一个模型」
菜单，需要一次性授权「自动化」；找不到目标模型会切回原模型并报 `model_not_found`。

## 默认工作区

在 `config.json` 里写 `defaultWorkspace`，`ask` / `new` 就会默认挂载这个目录。
目录不存在时只打印警告并按“不挂载”继续；显式传 `--workspace` 时仍会报错。

```json
{"schemaVersion": 1, "defaultWorkspace": "/Users/you/agentwork"}
```

工作区在 Gemini 界面里只按目录名匹配：两个同名但路径不同的目录无法区分，可能挂错或误判已挂载，请避免使用同名目录。挂载后 Gemini 可以读该目录（含子目录），也能在里面创建文件。纯问答不需要文件时加
`--no-workspace`；`--workspace /abs/dir` 可以临时换一个目录，前提是它已经出现在
Gemini 的「文件夹」列表里（`gemini-desktop folders` 可查）。

## 性能

在一台有 776 个历史对话的账号上实测：

| 操作 | 耗时 |
| --- | --- |
| `read --chat`（当前对话） | 0.16s |
| `read --chat`（切换到另一对话） | 约 3s（侧栏按压 + 标题验证） |
| `ask --create --no-wait` | 2.9s |
| `ask`（已有对话，同步等到回复） | 15–18s（其中任务本身 12–15s） |
| `chats`（最近 100 条） | 0.57s |
| `chats --all`（全量 776 条） | 约 15s |

## 开发

```bash
./scripts/check.sh    # 204 项离线单测，不碰真实 Gemini
```

仓库自带 `.githooks/pre-commit`，提交前会自动跑同一套检查。

## 来源与许可

派生自 [`xsj0413abc-ui/t3-gemini-bridge`](https://github.com/xsj0413abc-ui/t3-gemini-bridge)（MIT License），
剥离了其中的 T3 Code 绑定、1 对 1 配对表和强制后台守护进程，改为通用的单次调用模型。

本项目同样以 MIT License 发布，见 [LICENSE](LICENSE)。