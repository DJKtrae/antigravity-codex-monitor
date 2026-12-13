# Codex Monitor for DeepSeek Harness

将 `dsh-codex-monitor-0.1.0.tgz` 安装到 DeepSeek Harness 的 `desktop` 插件配置，然后重启 DSH。

```powershell
dsh plugin --profile desktop add "D:\path\to\dsh-codex-monitor-0.1.0.tgz"
```

打开会话，在右侧栏点 **＋ → Codex Monitor**。面板展示 `CODEX_HOME` 下的本机会话，默认目录为 `~/.codex`。可搜索会话、展开文件 Diff、查看命令输出和 Token 统计。Monitor 服务提供派单能力时，可以确认待派任务，或从宽面板工具栏、窄侧栏的 **派单设置** 选择下次执行器、Codex Fast、模型和思考强度。服务未提供派单能力时，面板显示「只读」。开发时可在 `/dsh` 地址上显式添加 `?demo=1` 来查看演示数据。

包会给当前 DSH profile 注册名为 `codex-monitor` 的 stdio MCP，启动入口是包内的 `monitor/server.py`。MCP 和随插件启动的 Monitor 服务均优先使用 `ANTIGRAVITY_MONITOR_PYTHON` 指定的 Python，默认使用 `python`。

插件从 `%LOCALAPPDATA%/CodexMonitor/runtime.json` 读取 `port`，缺省为 `18424`。已有兼容的 Monitor 时会直接复用，否则使用包内服务监听 `127.0.0.1`。可通过 `ANTIGRAVITY_MONITOR_PYTHON` 指定解释器，缺省为 `python`。Python 3.13 及以下使用 `backports.zstd` 读取压缩日志，依赖清单随包附带。顶部可查看连接状态和失败原因。端口冲突处理完成后，或自动重试停止后，点 **重试** 重新连接。

桌面 workspace 注册由包内 `monitor/scripts/dsh-workspaces.mjs` 提供。升级反重力插件时，安装器会清理旧的 workspace 托管段。仅升级 DSH 且 profile 仍有旧托管段时，可在重启前在新包目录运行 `python monitor/dsh_groups.py --remove-legacy`。

## DSH 默认派单规则

包内 `monitor/rules/dsh-delegation-rule.md` 是 DSH 版「何时主动派单、何时自己做」的 always-on 规则模板（与反重力的 `examples/codex-delegation-rule.md` 同源，按 DSH 的子代理、事件通知和 `AGENTS.md` 机制改写）。两种用法：

- **项目级**：把内容放进项目的 `AGENTS.md`，此后该项目里的 DSH 会话默认按这套分工工作。
- **全局级**：粘贴进日常使用的 agent preset 系统指令。

规则只约束「该不该派」；「能派给谁」由 Monitor 自动探测可用执行器决定。

如果 DSH 命令尚未加入 PATH，在桌面应用菜单选择 **Manage dsh Command** 即可添加。Web 版可使用 `--profile web` 安装同一个包来浏览会话。

## Build

在仓库根目录安装 UI 依赖后，运行 `python dsh-plugin/pack.py`。脚本先确认解释器为 Python 3.13 且可导入 `mcp`、`backports.zstd`，再重建 Monitor 网页，打包并核对归档内的 MCP 注册、启动入口和 Monitor 运行文件。包内 `monitor/build-manifest.json` 记录插件版本、核心构建 ID 及运行文件的 SHA-256。可以用 `--output` 指定打包目录。

```powershell
# 构建后直接交给 DSH 自己的插件命令安装
python dsh-plugin/pack.py --install --profile desktop

# 只检查已有安装或构建包：清单、哈希、Python 与依赖、源构建漂移
python dsh-plugin/pack.py --doctor --package "D:\path\to\dsh-codex-monitor-0.1.0.tgz"
```

`--install` 不会调用反重力安装器；它只执行 `dsh plugin --profile <profile> add <tgz>`（省略 `--profile` 时不带该参数）。`--doctor` 只读，不修改包或运行中的服务。
