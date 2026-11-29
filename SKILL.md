---
name: gemini-desktop
description: 用本机 `gemini-desktop` CLI 静默驱动 macOS 上的 Google Gemini 桌面端（`/Applications/Gemini.app`）Task 对话：提问并取回完整回复（含代码块）、新建/切换对话、挂载工作区、读历史、排查权限。不激活应用、不抢焦点，可与其他工作并行。当用户说让 Gemini 看/审/写/改、问问 Gemini、要二脑或第二意见、想换个异质模型独立出方案或审代码时使用。触发词：gemini-desktop、Gemini 桌面端、Gemini.app、让 Gemini 看、Gemini 审阅、Gemini 出方案、二脑、第二意见、独立意见、异质模型、换个模型想想。仅限 macOS 桌面应用 `Gemini.app`，不用于 Gemini API / Magpie 网关 / Gemini CLI 配置。
---

# Gemini Desktop CLI (`gemini-desktop`)

通过 macOS 原生辅助功能（`AXUIElement`）直接驱动 `/Applications/Gemini.app`（Task 模式），**零第三方依赖、不占剪贴板、不抢前台焦点**，任何终端或 Agent（Claude Code、Codex、Pi 等）都能直接调用。

CLI 位置：`~/.local/bin/gemini-desktop`（源码在本仓库根目录）。脚本化或 Agent 读取输出时**一律加 `--json`**。

## Step 0：调用前体检（必查）

首次调用或不确定桌面状态时先跑：

```bash
gemini-desktop doctor --json
```

必须满足 `ok == true`（4 项全绿才能读写 UI）：
1. `geminiApp.installed == true` 且 `probes.geminiRunning == true`（若未启动，先 `open -g -a Gemini` 后台拉起）
2. `probes.axTrusted == true`（当前终端或 `tccPython` 已获系统设置「辅助功能」授权）
3. `probes.screenLocked == false`（**macOS 锁屏期间系统会挂起 AX 访问**，返回 `screen_locked` 时停手等亮屏解锁，不要重试刷屏）

## 常用工作流

### 1. 查看边栏对话与已收藏文件夹

```bash
gemini-desktop chats --json          # 秒级扫边栏，默认只列最近 100 条（加 --all 才扫全量历史）
gemini-desktop folders --json        # 查看 Gemini.app 中已打开/收藏过的工作区目录
```

### 2. 同步提问并拿回结果（默认推荐）

`ask` 默认走 `--reply-mode ax`（拆分式防回显哨兵 `[[GEMINI_CLI_START:...]]` / `[[GEMINI_CLI_DONE:...]]`），无需在 Gemini 中预授权任何 Connected Folder 即可完整抓回正文与 Markdown 代码块：

```bash
# 发给已有对话；不存在时加 --create 直接新建（默认不重命名，真实消息即第一轮）
gemini-desktop ask --chat "二脑审阅" --create -m "请审阅以下方案的边界漏洞：..." --json

# 长提示词走文件或 stdin，避免命令行转义；结果可同时原子落盘到 --out
gemini-desktop ask --chat "二脑审阅" -f /abs/path/to/prompt.md --out /abs/path/to/reply.md --json
```

提示词编写规则：
- **不要手写哨兵标记**：`ask` 会自动包裹拆分式哨兵（防止提示词气泡回显误触发完成）；只有明确不想带任何包装指令时才加 `--raw`。`--raw --create` 不带任务标记，提示词短于 24 字符且标题被改写时轮询可能报 `conversation_not_found`（不会认错对话），需要可靠续接时用默认模式。
- 涉及本地文件时**一律传绝对路径**。
- 需要 Gemini 读写仓库文件时（默认就会挂）用 `--workspace /abs/dir` 指定目录；不传时读 `config.json` 的 `defaultWorkspace`（本机已设为 `~/agentwork`），子目录同样可访问，可读也可写。目录必须已出现在 Gemini 的「文件夹」菜单里（`gemini-desktop folders --json` 可核对），否则返回 `workspace_not_bookmarked_in_gemini`。纯问答不想挂载时加 `--no-workspace`。

### 关于新建对话的标题（默认自动标题，重命名需显式开启）

`new` 和 `ask --create` **默认使用 Gemini 自动标题**，保证全静默。`--rename` 会让 Gemini 尝试改成请求标题，但实测它可能在改名后继续用首条消息覆盖标题，部分已有对话的内联编辑器也不会出现，因此只能当作尽力而为，不能作为稳定保证。

- `ask --create` 直接建空对话、把真实消息作为第一轮发送，不再发"种子消息"等 Gemini 回答（旧流程一次多余往返约 35 秒）。
- `--title` / `--chat` 指定的是**请求标题**；CLI 把每个观察到的标题记进别名表（`<state-dir>/aliases.json`），并用任务标记校验打开的对话是不是本任务。
- 显式 `--rename` 接受一次前台激活；无论是否成功，CLI 都会尝试把原前台应用切回。

### 完成判定

有 `DONE` 哨兵且对话不忙时当轮立即完成。模型漏输出哨兵时退化为内容稳定判定，但要求文本内容和长度都不变、且稳定 12 秒（有拷贝按钮）或 25 秒（无拷贝按钮），`--raw` 模式为 4 秒 / 10 秒 —— 多步任务中途停顿不会被误判完成。

### 3. 长任务异步派单与轮询（Agent 默认用这个）

耗时较长、不想阻塞当前命令时用 `--no-wait`。**Agent 调用一律走异步 + 后台轮询**：

```bash
# 1) 立即提交并拿到 taskId
gemini-desktop ask --chat "二脑审阅" --no-wait -f /abs/path/to/spec.md --json

# 2) 单次非阻塞查询或阻塞等待完成（支持 --on-done 回调，回复从 stdin 传入）
gemini-desktop poll <taskId> --json
gemini-desktop poll <taskId> --wait --timeout 600 --out /abs/path/to/reply.md --json
```

在支持后台命令的 harness 里，把 `poll --wait` 直接放后台跑；不要前台重复执行同一个 `ask`。
可以向不同对话同时派多个 `--no-wait` 任务并交替 `poll`：窗口被切走后 Gemini 仍会继续生成（实测）；
同一个对话不要并发发送。

**常规操作不抢前台焦点是硬要求**：所有 UI 操作都走 Accessibility（`AXValue` 注入 + `AXPress`），不激活 `Gemini.app`、不移动真鼠标；窗口若原本隐藏会保持隐藏。例外只有关闭窗口后的恢复和显式 `--rename`，这两条路径可能让 Gemini 露头，`focus_guard` 会尝试把原前台应用切回；受 macOS 14+ 协作激活限制，切回是尽力而为。实测一次完整的「新建对话 → 发消息 → 取回回复」流程，以 5ms 间隔采样 2314 次前台应用，Gemini 成为前台 0 次。

注意：不要用 `lsappinfo` 子进程做高频前台采样，会因大量并发子进程产生假阳性；用 NSWorkspace 的 `frontmostApplication` 才可靠。

### 4. 查看与切换模型（默认 Neon）

```bash
gemini-desktop model --json                    # 当前模型 + 已保存的默认模型
gemini-desktop model Neon --set-default --json # 切到 Neon 并持久化为默认（后续 ask 自动对齐）
gemini-desktop model --clear-default --json    # 取消默认模型约束
```

模型切换走 `编辑 → 下一个/上一个模型` 菜单（经 System Events），需要一次性授权「自动化」。切换是全局的，会影响所有对话；找不到目标模型会自动切回原模型并报 `model_not_found`。

### 5. 只读查看对话内容与近期任务

```bash
gemini-desktop read --chat "二脑审阅" --json   # 读取指定对话全文、busy 状态与确认卡片
gemini-desktop tasks --limit 20 --json         # 查看本机近期派发的任务记录
gemini-desktop tasks --status in_flight --json # 只看仍在进行中的任务
gemini-desktop tasks --reconcile               # 列出需清理的陈旧 in_flight（dry-run；--apply 写盘）
```

## 退出码与异常处置

| 退出码 | 状态 / 错误码 | 处置方式 |
| --- | --- | --- |
| `0` | `completed` / 已入队 | 正常读取 `reply` 或 `taskId`。 |
| `1` | `timeout` / 单次 `poll` 时仍在生成 | Gemini 仍在生成，或模型没输出哨兵且尚未达到稳定门槛（无哨兵时最长需 12–25 秒）。非阻塞的单次 `poll <taskId>` 在任务仍 `in_flight` 时也返回 1。**不要重发新单**，直接 `gemini-desktop poll <taskId> --wait` 续接。超时结果里若带 `lastLookupError` / `lastSeenTitles`，说明是找不到对话而非生成慢，按这两个字段核对标题；若 `lastLookupError == "ax_tree_truncated"`，是对话太长、AX 树仍被截断，换新对话继续，不要反复重试。 |
| `2` | `ax_not_trusted` / `screen_locked` / `gemini_not_running` / `app_hidden` / `app_not_full_view` / 参数错误 | 按 `error` 字段修复前置条件（亮屏、拉起 App、补辅助功能权限或核对 `--chat` 精确标题）。`app_hidden` / `app_not_full_view` 表示 Gemini 窗口被隐藏或不是全尺寸：CLI 不会为了成功把窗口唤到前台，先点一下菜单栏的 Gemini 让窗口出现，再重试。若窗口是被关闭的（应用仍在运行），CLI 会自动恢复窗口并尝试把前台还给原应用（受系统协作激活限制，best-effort）。`fresh_chat_lost` 表示新建对话在发送前被其它进程切走，已中止发送以避免串聊，直接重试即可。 |
| `3` | `needs_attention` | `Gemini.app` 弹出了人工确认/权限卡片，或 **澄清提问卡**（`confirmationCard: "clarifying_questions"`，Task 模式常主动追问范围/交付方式）；停下来提示用户在 `Gemini.app` 选完并提交，之后再 `gemini-desktop poll <taskId> --wait` 接回结果（或一开始加 `--wait-attention`）。要减少追问，提示词开头写明「不要提问、直接给结论」。 |
| `4` | `chat_busy` | 目标对话正在生成（仅传 `--fail-if-busy` 时立即返回；默认会等最多 60s 空闲再发）。 |

## 关于 `--reply-mode` 的边界

- **`ax`（默认）**：让 Gemini 直接在聊天里回答并附上完成哨兵，通过 AX 树提取（兼容普通文本与带代码块的 `code-widget-*` 气泡，并自动滤除 Gemini 的英文思考摘要标题），零额外目录授权要求。
- **`auto` / `outbox`**：允许或要求 Gemini 往 `~/.local/share/gemini-desktop/outbox/<taskId>.json` 写结构化回执；仅当用户已在对应对话里把 `~/.local/share/gemini-desktop/outbox` 加为 Connected Folder 时文件写入才会成功，否则仍会自动回退到 AX 抓取。反过来，`poll` 一旦发现有效的 outbox 文件就优先消费，`ax` 模式也不例外。
