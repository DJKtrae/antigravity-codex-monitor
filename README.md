# Antigravity Codex Monitor

**简体中文** · [English](./README.en.md) · [🎮 在线交互试玩（免安装）](https://lyl101010.github.io/antigravity-codex-monitor/)

[![Version](https://img.shields.io/badge/version-2.8.0-3D6470.svg)](https://github.com/Lyl101010/antigravity-codex-monitor/releases/latest)
[![Antigravity](https://img.shields.io/badge/Antigravity-2.x%20MCP%20App-C96442.svg)](#快速安装新用户)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-4B5563.svg)](#快速安装新用户)
[![Windows、macOS 和 Linux 验证](https://github.com/Lyl101010/antigravity-codex-monitor/actions/workflows/verify.yml/badge.svg?branch=main)](https://github.com/Lyl101010/antigravity-codex-monitor/actions/workflows/verify.yml?query=branch%3Amain)
[![Zero Patch](https://img.shields.io/badge/Zero%20CDP%20%2F%20No%20ASAR-2E7D5B.svg)](#背后是怎么跑的)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Antigravity Codex Monitor MCP server](https://glama.ai/mcp/servers/Lyl101010/antigravity-codex-monitor/badges/score.svg)](https://glama.ai/mcp/servers/Lyl101010/antigravity-codex-monitor)
[![已收录至 TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-lyl101010-antigravity-codex-monitor-df339f8a/badge.svg)](https://www.tensorblock.co/mcp/servers/github-lyl101010-antigravity-codex-monitor-df339f8a)
[![已收录至 Awesome MCP Servers（Sagargupta16）](https://sagargupta.online/awesome-mcp-servers/badge.svg)](https://github.com/Sagargupta16/awesome-mcp-servers#developer-tools)
[![已收录至 mcpHQ](https://img.shields.io/badge/Listed%20on-mcpHQ-8A2BE2)](https://github.com/mcpHQ/awesome-mcp-servers#developer-tools-and-code-intelligence)
[![已收录至 Awesome MCP ZH](https://img.shields.io/badge/Awesome%20MCP%20ZH-Listed-9D474B.svg)](https://github.com/yzfly/Awesome-MCP-ZH#-%E5%BC%80%E5%8F%91%E4%B8%8E%E4%BB%A3%E7%A0%81%E6%89%A7%E8%A1%8C)
[![Mentioned in Awesome Antigravity Plugins](https://img.shields.io/badge/Awesome-Antigravity%20Plugins-6366f1?logo=google&logoColor=white)](https://github.com/biTQ-m/awesome-antigravity-plugins)
[![Antigravity Codex Monitor publisher badge](https://img.shields.io/endpoint?url=https%3A%2F%2Fhol.org%2Fapi%2Fregistry%2Fbadges%2Fplugin%3Fslug%3Dlyl101010%252Fantigravity-codex-monitor%26metric%3Dpublisher%26style%3Dflat)](https://hol.org/registry/plugins/lyl101010%2Fantigravity-codex-monitor)
[![Antigravity Codex Monitor trust badge](https://img.shields.io/endpoint?url=https%3A%2F%2Fhol.org%2Fapi%2Fregistry%2Fbadges%2Fplugin%3Fslug%3Dlyl101010%252Fantigravity-codex-monitor%26metric%3Dtrust%26style%3Dflat)](https://hol.org/registry/plugins/lyl101010%2Fantigravity-codex-monitor)

> **别再盲猜后台 CLI 在干嘛了。**<br>
> 在 **Google Antigravity** 右侧栏里，把编码、重构、跑测试的活直接派给本机 **Codex CLI** 或 **DeepSeek Harness（DSH）**，像看直播一样盯着它敲命令、改红绿 Diff、跑进度条和算 Token；方向偏了随时**插队纠偏**，有疑问直接在卡片里拍板回复。

任务运行时，面板约每 0.8 秒从本机刷新状态。长时间空闲时，间隔逐步延长至 4.8 秒。收起面板会暂停查询，重新展开会立即刷新。**面板刷新不额外消耗模型额度**；走原生 MCP App 规范，**不改 `.asar`、不搞 CDP 注入**，Antigravity 客户端怎么升级都照样稳。

> **Windows 上已装微软商店版 Codex？无需额外安装 Codex CLI。** Monitor 从 v2.7.3 起会自动识别桌面端自带的 CLI。<br>
> 🤖 **想让 AI 直接帮你装？** 看 [`INSTALL_SKILL.md`](./INSTALL_SKILL.md) 或跳到下方 [复制一句话一键安装](#方式一让-antigravity-帮你一键装推荐)。<br>
> 💡 **还没装也想先点着玩？** 直接点开浏览器 [在线交互面板（浅色 Codex）](https://lyl101010.github.io/antigravity-codex-monitor/) / [深色 DSH 视角](https://lyl101010.github.io/antigravity-codex-monitor/?theme=dark)，或克隆仓库后用浏览器打开 `plugin/ui/app.html?demo=1`。

---

## Claude Code

安装并登录 [Claude Code CLI](https://code.claude.com/docs/en/setup) 后，在面板重新检测执行器并选择 **Claude Code**。Windows 自动检测原生安装和 WinGet 链接，也可用 `ANTIGRAVITY_MONITOR_CLAUDE_PATH` 指定 `claude.exe` 的绝对路径。

面板显示实时工具调用、结果、文件编辑、模型和 Token 用量。任务可中止，结束后可在原会话续跑。运行中提交的补充指令会排到下一轮。模型使用 Claude Code 本地配置。只读派单仅提供读取、文件名匹配和搜索工具。写入派单使用 Claude Code 的 `acceptEdits` 权限模式。启用 Monitor 的 `workspace-write` 沙盒时，Claude Code 仅支持只读派单。

## 长什么样？先看一眼

先看 **Codex** 暖纸浅色下的橙金进度条、实时红绿 Diff 与单测执行，再看切到 **DSH** 深色主题后蓝色进度条如何在命令刷屏时稳稳吸顶，跑完拉满提亮后放出总结。

![Codex 与 DSH 双执行器实时进度、吸顶跟随与完成总结动态演示](assets/demo.gif?v=2.6.0)

### ☀️ Codex · 暖纸浅色模式
顶栏一键切换下一单执行器、**Codex 模型 / Fast 速度**与**中英界面语言**，下方实时展开带语法高亮的文件 Diff 与单测结果。

![浅色面板中 Codex 的橙金色进度条、代码 Diff 与测试执行记录](assets/preview-light.png?v=2.6.0)

### 🌙 DSH · 深色书卷模式
切到 DeepSeek Harness 后自动换上深蓝主题，支持跨供应商选模与子代理开关，逐条跟进检查命令与耗时。

![深色面板中 DSH 的蓝色任务进度条与会话检查命令记录](assets/preview-dark.png?v=2.6.0)

---

## 2.6 核心功能亮点

### 1. 实时可观测（零额外额度）

- **会自己算节奏的双色吸顶进度条**<br>
  Codex 橙金火花、DSH 蓝色扫光，结合任务描述、同类历史耗时与实时工作量动态估算节奏。开启「自动跟随」后命令列表滚再长进度条也稳稳吸顶，跑完拉满提亮再展开总结。
- **命令、代码读取、红绿 Diff 与 Token 账单**<br>
  随时展开正在跑的 Shell / PowerShell 输出、源码与 Markdown 读取及红绿增删 Diff；一眼核对派单方与执行方的真实模型、思考强度，以及输入/输出 Token 与缓存命中率。超长派单或答复点击「查看完整」即可分段读到末尾。
- **Codex 上下文与手动压缩**<br>
  任务顶部的「上下文」按 Codex 最新上报的用量和窗口大小更新。70% 提醒留意余量，85% 建议压缩。点开可查看已用、剩余、上限、更新时间和压缩次数。自动压缩时机由 Codex 决定。<br>
  在 Monitor 派发的最新 Codex 任务中，点「手动压缩」并确认，Codex 会用摘要替换较早的上下文，可能消耗额度。运行中可排到本轮成功结束后执行，开始前可取消。若期间已自动压缩，排队请求会跳过。独立打开的外部会话在原客户端操作。<br>
  升级后重启 Monitor MCP 并重新打开面板。旧会话如果保留了原生会话和轮次记录，且最新任务可以续跑，就能直接手动压缩。旧记录缺少用量时，面板会等 Codex 下次上报再显示百分比。<br>
  多任务全部完成后自动收起。点击「本对话任务」可展开列表，点击「插队补充」或「回复并继续」可展开输入框，收起后会保留草稿。
- **按对话聚焦 + 跨项目全局检索**<br>
  默认只展示当前聊天的派单，不串台；切到「全部历史」即可跨项目搜索，也能直接查看你在终端独立启动的 Codex 会话（窄侧栏同样可搜）。

### 2. 面板与主对话双向操控（v2.6 全面增强）

- **Codex & DSH 双执行器，按对话记忆、随时换挡**<br>
  本机只装了其中一个时，新对话首单**免弹窗直跑**；两个都装了首单选一次，同一对话自动记住。随时可在面板顶栏切换下一单归谁，也可在聊天里直接说「后续派给 DSH / Codex」。写任务默认以完全访问运行（可按需改为工作区内沙盒），只读审阅严格锁定只读权限。
- **运行中「插队发送」（Mid-turn Steer）、卡片答题与多轮追问**<br>
  - **中途纠偏不用重跑**：任务执行期间既能在面板点「插队发送」，也能直接在主对话让 Antigravity 调用 `steer_monitor_dispatch` 注入补充指令；若任务恰好跑完，会自动继承原设置无缝续跑。
  - **卡片内直接拍板**：执行器提问时点顶部提醒直达题卡，点选或手填答案后实时显示「已送达」，重开面板随时回看（执行中也可提前写好草稿）。
  - **同会话多轮追问与失败换模重试**：任务结束后点「回复并继续」（或由主对话调用 `continue_monitor_dispatch`）即可在原会话与原目录连续追问多轮；子单超时或报错后还能自动回溯原生会话，并在重试时直接切换模型或子代理开关。
- **双模式选模、Codex Fast 与 DSH 子代理控制**<br>
  默认「**跟随配置**」走本机 CLI 默认模型或环境变量，从服务端拦住 AI 擅自换模。在顶栏点「**Codex 模型**」或「**DSH 模型**」切到「**自定义**」后，可从本机实时模型目录为当前对话（或未绑定面板下的新对话默认值）指定模型与思考档位，也支持按单传入 `codex_model` 或跨供应商 `dsh_model`（`provider/model`）。Codex 顶栏配有独立 **Fast 速度开关**；DSH 模型弹层内置对话级 **「允许调用子代理」** 开关（亦支持按单 `dsh_allow_subagents` 覆盖）。
- **事件驱动的原对话自动跟进**<br>
  在 Antigravity 标准插件目录安装或升级时，默认启用内置 **Followup Sidecar**：任务完成、失败、中止或等待回答时，等原聊天空闲后自动回传回执；切去别的聊天或关掉面板都不影响投递，等待期间**零模型轮询、无 20 次上限**（详见 [Sidecar 配置说明](https://antigravity.google/docs/sidecars/#user-configuration-configjson)）。若当前环境暂不支持 Sidecar，会自动降级为宿主 `schedule` 定时跟进（每单最多检查 20 次）。
- **开箱即用的主动派单分工规则**<br>
  启用插件后，新对话自动加载内置协作规则：Antigravity 默认担任架构师、验收官与总结撰写者，遇到功能实现、重构、写脚本、补单测、批处理、绘图与方案评审会**默认主动派单**给 Codex 或 DSH，无需每次提醒；1–3 行微小改动直接完成，你说「你直接改」「先讲方案」或「暂停」时严格遵从。

### 3. 并发隔离与免维护更新

- **多单并发与 Git 隔离工作树护航**<br>
  - **Git 项目并行开写**：同一对话可把前后端拆成两单同时派给 Codex，已有工作树被占用时会自动另建独立副本；也支持先只读查代码、拍板后无缝转入写副本。首次建副本自动带走**本地未提交的增删改**与**已初始化的 Git 子模块**（尚无首次 commit 的新仓库需 Git 2.42+），Git 或子模块异常时启动前安全拦停。
  - 在原仓库扩大 Git **稀疏检出**范围后，在同一对话中向新增目录派单即可。工作副本会补齐新纳入的文件，保留此前的修改、暂存和删除。
  - **普通文件夹分模块并行**：未用 Git 的目录可按不同子目录/文件分派多单同时写入（如 A 改 `frontend/`、B 改 `backend/`）；未选项目时双执行器共用同一临时目录。
- **随时叫停、安全清理与面板内一键更新**<br>
  既可在任务行末 `⋮ → 立即终止本单` 叫停，也可直接在主对话让 AI 中止运行中或待派任务；已结束派单可在 `⋮` 菜单预览影响范围后一键永久清理。面板打开自动检查 GitHub 最新正式版（常开每 6 小时复查），只有你主动点击「**更新到 v…**」才会在当前任务跑完后下载安装。

### 按任务难度自动匹配思考强度

Monitor 使用内置的 `monitor-dispatch` 技能。安装器会保留独立的 `codex-worker`，只在没有同名技能时提供旧名称入口。自定义派单规则若指定了旧名称，请改用 `monitor-dispatch`。

面板选择和对话中的明确指令优先。单次指定模型时使用该模型支持的档位，后续普通派单沿用本对话的选择。DSH 会将档位映射到所选模型支持的范围。

| 思考档位 | 适合做什么 | 体验效果 |
| :--- | :--- | :--- |
| `low` | 批量重命名、格式化、固定样板 | 最快，最省额度 |
| `medium`（默认） | 日常脚本、补单测、单模块修 Bug | 速度与一次通过率平衡 |
| `high` | 多文件重构、疑难排错、训练/评测流水线 | 少走弯路、少返工 |
| `xhigh` | 核心算法、安全鉴权、复杂并发 | 深度推理把关 |
| `max`、`ultra` | 超高复杂度推理任务 | 仅显示所选 Codex 模型支持的档位 |
| `persistent` | 需要持续处理的长任务 | 仅在所选模型支持时显示，由 Codex 管理执行过程 |

---

## 快速安装（新用户）

### 装之前确认 3 件事
1. **Google Antigravity 2.x** 桌面端
2. **Python 3.10+**（前端已预编译为单文件 `app.html`，**不需要装 Node.js**）
3. 准备一个可用的执行器。使用 **Codex** 时，可选已登录的桌面端（Windows 微软商店版或 macOS 版）或独立版 Codex CLI。使用 **DeepSeek Harness** 时，配置好 `dsh headless` 即可。

> 💡 **语言切换 & Codex 桌面端常见疑问**：
> - **面板中英切换**：首次打开默认简体中文。宽面板点顶栏 **Language / 语言**，窄侧栏点 **`⋯` → Language / 语言** 即可切英文，本机各对话共用且升级保留。
> - **Windows 已装 Microsoft Store 版 Codex？** 直接安装 Monitor 即可。即使终端找不到 `codex` 命令，Monitor 也能自动查找桌面端自带的 CLI。在解压目录运行 `python install.py doctor`，可查看实际选用的路径和版本。
> - **Windows 同时装了多个版本？** 读取模型和派单都优先使用最新的可用正式版。只有预发布版可用时，Monitor 会选用它。手动设置的 `ANTIGRAVITY_MONITOR_CODEX_PATH` 和自定义 PATH 入口优先。若手动指定的商店路径已失效，清除旧设置后重启 Monitor MCP。
> - **需要单独安装 CLI 时**，可参考 [Codex CLI 官方安装指南](https://developers.openai.com/codex/cli/)。
> - **macOS 用户**：官方 `Codex.app` 自带内置 CLI，插件会自动探测。
> - **登录态与桌面端会话同步**：Monitor 复用本机 Codex 登录状态。派单通过 `codex app-server` 创建原生会话，可在 Codex 桌面端的对应项目或「Monitor 派单」分组里打开。

<details>
<summary><strong>🔑 使用 DeepSeek Harness（DSH）？点这里看凭据与便携版路径配置</strong></summary>

按你本机的使用方式对号入座：

- **情况 A：本机已通过系统环境变量或全局配置跑通 `dsh headless`**（不是仅写在被 `.gitignore` 忽略的项目 `.env` 里）<br>
  无需额外配置，装好插件直接派单。
- **情况 B：只在 DSH 桌面端里保存过 API Key**<br>
  默认不读取桌面端凭据。装完插件后，打开 `~/.gemini/config/plugins/antigravity-codex-monitor/mcp_config.json`，在启动 `${PLUGIN_ROOT}/server.py` 的服务 `env` 中加上 `"ANTIGRAVITY_MONITOR_DSH_STORED_AUTH": "1"`（没有 `env` 就新建一个），保存后重启 Monitor MCP：
  ```json
  "monitor": {
    "...": "...",
    "env": {
      "ANTIGRAVITY_MONITOR_DSH_STORED_AUTH": "1"
    }
  }
  ```
  > **懒得手改 JSON？** 直接发给 Antigravity：<br>
  > `请帮我在 ~/.gemini/config/plugins/antigravity-codex-monitor/mcp_config.json 内启动 server.py 的 MCP 服务的 env 中添加 "ANTIGRAVITY_MONITOR_DSH_STORED_AUTH": "1"（保留其他已有字段），改完告诉我。`
<br>
  密钥全程由 DSH 自己的凭据服务读取，不用填进插件；后续升级自动保留。
- **情况 C：便携版 / 非默认安装路径未扫到 DSH**<br>
  跑 `python install.py doctor` 查看探测结果；便携版可在同一 `env` 中加 `"ANTIGRAVITY_MONITOR_DSH_PATH": "你的 dsh 可执行文件绝对路径"`，重启 Monitor MCP 生效。

</details>

### 方式一：让 Antigravity 帮你一键装（推荐）

把下面这段话直接发给 Antigravity，它会自动完成克隆、环境体检、安装和真实 MCP 握手验收：

> 请帮我克隆 `https://github.com/Lyl101010/antigravity-codex-monitor.git`，阅读仓库内的 `INSTALL_SKILL.md`，然后依次执行 `python -m pip install -r requirements.txt`、`python install.py doctor --json`、`python install.py install --json` 和 `python install.py verify --json` 完成部署验收。如果 `executors.codex.available` 为 `true`，直接使用检测到的 CLI，跳过独立版安装。

### 方式二：手动命令行安装

去 [Releases](https://github.com/Lyl101010/antigravity-codex-monitor/releases/latest) 下载最新版 `.zip` 解压，或 `git clone` 仓库后在目录内运行：

```bash
git clone https://github.com/Lyl101010/antigravity-codex-monitor.git
cd antigravity-codex-monitor

# 1. 安装 Python 依赖
python -m pip install -r requirements.txt

# 2. 体检 Python 与本机执行器（Codex / DSH）
python install.py doctor

# 3. 安装插件到 ~/.gemini/config/plugins/antigravity-codex-monitor
python install.py install

# 4. 真实 MCP 握手与执行器验收
python install.py verify
```

> **提示**：
> - macOS / Linux 若默认命令为 `python3`，将 `python` 换成 `python3`；只想先验面板不测执行器可加 `--panel-only`；想固定使用定时跟进可在安装时加 `--followup-mode timer`（`--followup-mode auto` 恢复默认事件优先）。
> - 若 `pip` 提示 `externally-managed-environment`（系统 Python 禁止直接装包），先创建并激活专用虚拟环境再执行上述步骤，**保留该目录供插件长期运行**：<br>
>   `python3 -m venv ~/.local/share/antigravity-monitor/venv && . ~/.local/share/antigravity-monitor/venv/bin/activate`

### 在 Antigravity 中重启 Monitor MCP

首次安装、升级插件或修改 `mcp_config.json` 后，按这 3 步加载新版服务：

1. 点 Antigravity 主窗口左侧栏 **Customizations（自定义）** → **Installed（已安装）**。
2. 往下找到 **MCP Servers**，定位到 `antigravity-codex-monitor_monitor`。
3. 点该行右侧 **`⋮`** → 选择 **Restart（重启）**，等服务重连后再打开 Monitor 面板即可。

*(找不到这一项？完全退出 Antigravity 再重新打开即可。详见 [Antigravity 官方 MCP 说明](https://antigravity.google/docs/mcp?app=antigravity)。)*

---

## 更新 Monitor

**使用 ChatGPT 登录时，GPT-6.3 Astra 需要 Codex CLI 0.177.1 或更高版本。** [查看 OpenAI 的版本要求](https://help.openai.com/en/articles/20001275-chatgpt-work-and-codex)。面板底部显示 Monitor 实际使用的 CLI 版本。有新版时，标识会变色并显示「有新版」。点击左下角「Codex CLI」只检查 CLI 更新。右上角「检查更新」只检查 Monitor 插件，插件已是最新版时会短暂显示版本提示。

**只装了微软商店版 Codex 时，更新桌面应用即可。** 桌面应用自带的 CLI 可能与独立版的最新版本不同。面板显示「有新版」时，无需为了这条提示另装 CLI。

升级 Monitor 时，CLI 默认保持原样。对于保留标准启动入口的官方独立版，可点击「更新 Codex CLI」，或勾选「空闲时自动更新 Codex CLI 独立版」。启用后，打开面板及定期检查时会在没有运行中任务的情况下执行 `codex update`。桌面端自带的 CLI 不会被覆盖。使用 npm、Homebrew、自定义路径，或缺少标准启动入口的用户请用原安装方式更新。

弹窗会分别显示 Monitor 和终端默认的版本。Windows 用户 PATH 中，如果旧的桌面端 CLI 排在独立版前面，可点击「更新并同步终端」将独立版移到前面。独立版已是最新版时，按钮显示「同步终端」。自动更新保留 PATH 顺序。更新后请新开终端运行 `codex --version`。若仍显示旧版，用 `where.exe codex`（macOS 或 Linux 用 `type -a codex`）检查命令优先级。

### 已在 `v2.1.1+`：面板内一键更新
- **自动与手动检查**：打开面板自动查一次最新正式版（常开每 6 小时复查；宽屏点顶栏「**检查更新**」，窄栏点 **`⋯` → 检查更新** 可随时手查），弹窗展示至多 4 条更新要点与 Release 链接。
- **安全就地替换**：只有点击「**更新到 v…**」才会下载安装，有任务运行时会自动排队等待（可随时取消等待）；装完按[上方 3 步重启 Monitor MCP](#在-antigravity-中重启-monitor-mcp)，已打开的对话无需重建即可直接派单。

### 从 `v1.x` 或 `v2.0.0–v2.1.0` 首次升级（最后一次手动升）
- **平滑继承全部数据**：2.x 新增可选的 DSH 支持，**只用 Codex 的工作流完全不受影响**；历史记录、对话执行器记忆、Python 环境、MCP 环境变量与工作区命名全部自动保留。
- **懒人升级（发给 Antigravity）**：
  > 请帮我把 `antigravity-codex-monitor` 更新到最新版本（下载最新 Release 或在本地仓库 `git pull`），在目录里依次执行 `python -m pip install -r requirements.txt`、`python install.py install --force` 和 `python install.py verify`，完成后告诉我结果。
- **手动升级（3 条命令）**：下载解压 [最新 Release](https://github.com/Lyl101010/antigravity-codex-monitor/releases/latest)（或在原仓库 `git pull`）后运行：
  ```bash
  python -m pip install -r requirements.txt
  python install.py install --force
  python install.py verify
  ```
  验收通过后按[上方 3 步重启 Monitor MCP](#在-antigravity-中重启-monitor-mcp) 即可，后续新版本都能在面板内直接点按升级。

---

## 进阶玩法与常用配置

### 可选：深度自定义全局派单规则
插件自带规则已默认引导 Antigravity 将实现、重构、脚本、单测、可视化与评审主动派给 Codex / DSH。想按个人习惯细化分工边界（例如结合远程 GPU 服务器 SSH 工作流），可将 [`examples/codex-delegation-rule.md`](./examples/codex-delegation-rule.md) 复制到 `~/.gemini/config/rules/` 自行调整。

<details>
<summary><strong>🛠️ 环境变量、便携版 CLI 路径与手动中止/归档命令（点击展开）</strong></summary>

可在 `~/.gemini/config/plugins/antigravity-codex-monitor/mcp_config.json` 中启动 `server.py` 的 MCP 服务 `env` 内按需配置（改完重启 Monitor MCP 生效）：

| 环境变量 | 作用 | 默认行为 |
| :--- | :--- | :--- |
| `ANTIGRAVITY_MONITOR_CODEX_PATH` | 指定便携版 Codex CLI 的绝对路径 | 自动扫描 PATH 与常见安装目录 |
| `ANTIGRAVITY_MONITOR_DSH_PATH` | 指定便携版 DSH CLI 的绝对路径 | 自动扫描 PATH 与常见安装目录 |
| `ANTIGRAVITY_MONITOR_CODEX_MODEL_POLICY` | 覆盖面板 Codex 选模策略：`inherit_only` 或 `allow_override` | 默认跟随配置，面板可切换 |
| `ANTIGRAVITY_MONITOR_CODEX_MODEL` | 仅为监控派单固定某个 Codex 模型 | 跟随本机 Codex CLI 默认配置 |
| `ANTIGRAVITY_MONITOR_DSH_STORED_AUTH=1` | 允许复用 DSH Desktop 已保存的登录凭据 | 默认关闭，按需开启 |
| `ANTIGRAVITY_MONITOR_WRITE_SANDBOX` | 控制写任务沙盒；设为 `workspace-write` 可限制在工作区内（升级保留） | `full-access`（只读派单固定 `read-only`） |
| `ANTIGRAVITY_MONITOR_FOLLOWUP_MODE` | 覆盖自动跟进方式：`auto`、`event` 或 `timer` | `auto`（优先事件通知，自动降级定时） |

**命令行手动中止 / 归档旧记录**（在插件安装目录执行）：
- 中止运行中的派单：`python dispatch_log.py --cancel <派单编号>`（也可在面板任务菜单或聊天中直接叫停）
- 归档旧版留下的「状态待核实」记录：确认进程已退出后运行 `python dispatch_log.py --mark-ended <派单编号>`

</details>

### 一键卸载
```bash
python install.py uninstall
```
默认移除插件安装目录与自动登记的 DSH 桌面分组。若你将 `CODEX_HOME` 或 `DSH_HOME` 设在插件目录内，卸载与升级都会自动保留数据子目录与 MCP 配置并打印保留路径，方便日后原位重装。

---

## 背后是怎么跑的？

![Antigravity 主对话通过本机 Monitor MCP 派单、插队与续跑 Codex 或 DSH，经事件 Sidecar 免轮询回传回执，任务运行时右侧面板约每 0.8 秒同步进度。](assets/architecture-light.svg)

- **监控数据仅留本机**：派单历史、执行器偏好、命令输出与 Token 统计全部保存在本机；启用可选本地网页预览时仅绑定 `127.0.0.1`。执行器按你本机配置直接与对应模型服务通信。

<details>
<summary><strong>📂 仓库目录结构（点击展开）</strong></summary>

```text
antigravity-codex-monitor/
├── install.py                       # 跨平台安装器 (doctor / install / verify / uninstall)
├── requirements.txt                 # Python 依赖清单
├── INSTALL_SKILL.md                 # AI Agent 一键部署契约（含英文版 INSTALL_SKILL.en.md）
├── plugin/                          # 自包含 Antigravity 原生插件包
│   ├── plugin.json                  # 插件清单与快捷提示
│   ├── server.py                    # MCP 服务端（派单、插队、续跑、选模、中止与状态同步）
│   ├── routing.py                   # 对话级执行器路由、会话血缘回溯与派单去重
│   ├── event_followup.py            # 内置事件跟进调度与 Sidecar 状态投递
│   ├── followup_hook.py             # 跟进回执生成与待回答问题提醒钩子
│   ├── codex_app_server.py          # Codex app-server 原生会话、中途插队与流式事件
│   ├── dsh_bridge.py                # DSH 原生表单提问与回答送达桥接
│   ├── dsh_control.py               # DSH 选模、子代理开关与运行中插队控制
│   ├── dashboard_server.py          # 本地会话解析、日志流与增量指纹引擎
│   ├── dispatch_worker.py           # 跨平台后台派单执行监督器
│   ├── dispatch_workspace.py        # Git 隔离工作树、子模块继承与临时目录管理
│   ├── dispatch_status.py           # 单笔派单进度摘要与长回复分段读取
│   ├── dispatch_log.py              # 派单状态维护、中止与旧记录归档
│   ├── model_catalog.py             # 本机 Codex / DSH 跨供应商模型目录拉取与缓存
│   ├── executables.py               # Windows / macOS / Linux 执行器自动探测
│   ├── conversation_delete.py       # 两步确认永久清理派单会话与历史
│   ├── updates.py                   # 面板内版本检查与安全就地升级
│   ├── sidecars/followup/           # Antigravity App 事件通知 Sidecar 清单
│   ├── rules/AGENTS.md              # 随插件自动加载的默认主动协作规则
│   ├── skills/monitor-dispatch/SKILL.md # 内嵌跨平台派单与跟进 Skill
│   ├── scripts/                     # 跨平台启动与 DSH 辅助脚本 (ps1 / sh / py / mjs)
│   └── ui/app.html                  # 预编译单文件前端（用户安装无需 Node.js）
├── ui-src/                          # 前端源码 (TypeScript + esbuild，含双语词典与离线 Demo)
├── examples/
│   └── codex-delegation-rule.md     # 可选全局深度分工规则模板
├── assets/                          # 动态演示、深浅色实机截图与架构 SVG
└── tests/                           # 自动化回归测试套件
```

</details>

---

## 参与贡献与前端二次开发

想调整面板交互或配色？前端源码位于 `ui-src/`：

```bash
cd ui-src
npm install
npm run build   # 重新打包生成单文件 plugin/ui/app.html
cd ..
python -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
