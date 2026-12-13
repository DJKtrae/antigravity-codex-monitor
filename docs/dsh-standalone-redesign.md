# DSH 独立运行改造设计

## 1. 依赖清单

本文采用已核对的本机现状。仓库、`~/.gemini/config/plugins/antigravity-codex-monitor`、`~/.dsh/profiles/desktop/node_modules/dsh-codex-monitor` 各有一份核心代码，三份 `dashboard_server.py` 分别为 108795、102645、102654 字节，哈希互异。当前只有 `18424` 在监听。除明确标注为已安装文件外，下表的行号指向当前仓库。

| 依赖或断点 | 文件与入口 | 影响 |
| --- | --- | --- |
| DSH workspace 插件入口指向反重力安装目录。移除该目录后，DSH 无法从这个入口加载分组插件。 | 已安装 `~/.dsh/profiles/desktop/cordis.patch.yml:175`。仓库生成点为 `plugin/dsh_groups.py:64–99` 的 `insert_desktop_group()`，实际注册逻辑在 `plugin/scripts/dsh-workspaces.mjs:78` 的 `apply()`。 | **阻断** workspace 注册、归组和名称同步。 |
| 派单 MCP 只注册在反重力的 `mcp_config.json`，DSH 包只注册面板插件。打包显式排除生成的宿主 MCP 配置。 | `install.py:327–410` 的 `install_locked()`，`dsh-plugin/cordis.patch.yml:1–3`，`dsh-plugin/pack.py:25–31`，`plugin/server.py:166,237,288,366,570`。 | **阻断** DSH 聊天发起和管理 Monitor 派单。 |
| DSH 网页有部分 HTTP 任务操作，但确认待派、改执行器、Fast、保存模型设置和加载目录仍依赖 MCP App。仅注册聊天 MCP 也无法接通这些按钮。 | `ui-src/app.ts:145–149,1358–1420,3220–3237`，`plugin/dashboard_server.py:2053–2057,2116–2120`。 | **阻断** DSH 面板的完整派单控制。 |
| 反重力 MCP 可内嵌启动 `18423`，端口冲突会静默跳过。DSH 插件自行启动包内 Python 到 `18424`，客户端硬编码同一端口，启动失败主要写日志。 | `plugin/server.py:41–52,1072–1076`，`dsh-plugin/index.js:6–22` 的 `apply()`，`dsh-plugin/client.js:5`。 | **降级**。DSH 本机浏览可独立运行，双宿主无统一探活、复用和故障反馈。 |
| 历史派单关联、工作区命名、临时目录识别和事件回传路径含反重力数据。公共状态读取会经过部分历史与命名逻辑。 | `plugin/run_models.py:98–106` 的 `transcript_paths()`，`plugin/legacy_dispatch.py:88–109`，`plugin/workspace_names.py:33–34,150–179`，`plugin/dispatch_workspace.py:47–48`，`plugin/event_followup.py:139`。 | **降级** 历史关联、标题和回传。DSH 需要自己的上下文、命名与回传，原生 Codex 历史仍可读取。 |
| 安装和在线更新探测反重力生成的 MCP schema 与配置。DSH 无自己的完整依赖预检，Python 3.13 缺少压缩库时会跳过压缩日志。 | `install.py:234–245,270–277`，`plugin/scripts/conversation.py:10–13`，`plugin/updates.py:328–337`，`dsh-plugin/pack.py:23–31`，`requirements.txt:2`，`plugin/dashboard_server.py:166–172`。 | **降级** DSH 更新、自诊断和历史完整性。 |
| 额度快照与派单账本共用 `routing.database()`，部分调用还把 ledger 的父目录当作 Codex home。直接挪库会拆散额度和原生历史定位，并影响原生删除与压缩校验。 | `plugin/routing.py:26–34,301–319`，`plugin/dashboard_server.py:250–268`，`plugin/dispatch_workspace.py:74`，`plugin/conversation_delete.py:76–89`，`plugin/manual_compaction.py:174`。 | **阻断** 直接启用按宿主或 profile 隔离。此项是共享数据耦合。 |
| 面板默认进入 `?demo=1`，需要手动切换到「本机会话」。 | `dsh-plugin/client.js:8–12,27–31` 的 `Monitor()`。 | **仅体验**。首次打开容易把演示内容当作本机数据。 |

## 2. 目标架构

### 2.1 进程和宿主适配（R1）

| 模块 | 接口与职责 |
| --- | --- |
| DSH 宿主适配 | `dsh-plugin/index.js::apply()` 读取当前 profile，负责启动或复用、上报运行状态和安装包版本。`dsh-plugin/client.js::Monitor()` 在 iframe 外呈现连接状态，握手后加载本机 `/dsh`。包内注册 `monitor/scripts/dsh-workspaces.mjs::apply()` 和 stdio MCP，两者从包根解析路径。DSH 的核心调用、构建、启动、升级及任务流程均可在没有 `~/.gemini` 的环境完成。 |
| 反重力宿主适配 | `plugin/server.py` 保留已有工具名称与 `codex_monitor_html()` MCP UI 资源。与 DSH 使用同一套派单行为和同一版 Monitor UI，走共享本机进程。旧 transcript、scratch、标题和 follow-up 由反重力上下文按需启用。缺少反重力时，DSH 的工作目录从当前工作区或显式配置取得，历史按 DSH 上下文关联，默认通过 Monitor 状态轮询收取回执。 |
| Monitor 本机进程 | `plugin/dashboard_server.py::DashboardHandler` 提供 `/dsh`、`/api/state`、`/api/health` 及面板操作。拟新增 `plugin/monitor_runtime.py::ensure_running()` 统一启动协议，`plugin/monitor_context.py::resolve_scope()` 解析已登记的宿主、profile、账本、Codex home、DSH home 和策略。每个请求携带已解析的 scope，worker 使用派单确认时冻结的目录与策略。 |
| 派单与执行 | 拟新增 `plugin/monitor_actions.py::invoke()` 作为 HTTP 和 stdio MCP 共同调用的模块。`routing.prepare()`、`choose()`、`continue_dispatch()`、`submit_steer()` 及现有取消、状态和目录查询共享规则；`dispatch_worker.py::main()` 按明确的账本、派单 ID、attempt 启动 Codex、DSH 或 Claude Code。HTTP 与 MCP 使用相同的幂等键及回执。 |

调用关系为「宿主适配 → 单一本机进程 → scoped 派单账本／共享 Codex 数据 → 按任务启动执行器」。Workspace 注册器留在 DSH 宿主内，消费 `dsh_groups.enqueue()` 的本 profile 队列并回报注册状态。由 DSH 包安装器替换旧 workspace 托管段，只定向处理匹配的旧插件 ID 和标记，保留 profile 的其他配置。接管时仅启用一个消费者，队列去重后续跑。反重力安装器停止生成 DSH 的旧托管段。

### 2.2 单实例、端口与恢复（R2）

- **唯一端口。** 默认 `127.0.0.1:18424`，用户级配置放在 `%LOCALAPPDATA%/CodexMonitor/runtime.json` 的 `port`；两宿主读取同一份，禁止 profile 单独覆盖。默认只支持一个有效 `codex_home`，启动参数与活跃实例不一致时给出配置冲突。`18423` 仅作为过渡诊断。发现仍在运行的旧 Monitor 时提示关闭旧入口或升级，健康探测通过后再接管，避免两套服务同时写盘。
- **启动握手。** `ensure_running()` 使用按 Windows 用户 SID 命名的启动互斥锁，守护进程持独立的全生命周期锁。先探活再 spawn，spawn 后在 10 秒内等待 `/api/health` 的 `ready`。健康信息包括 `service_id`、实例 ID、协议版本、核心构建 ID 和状态。复用还需用当前用户可读的运行时凭据完成身份握手，核对协议及数据根标识；构建不同但兼容时提示漂移。任意 TCP 响应、旧无握手的 Monitor 或不可兼容实例均视为占用，面板提示端口及处理方式，禁止自动杀进程和自动跳端口。
- **重启职责。** 本机进程独立于先打开的宿主。两宿主各自监督，使用同一互斥锁及按用户持久化的失败计数和重试时间。崩溃采用 `1/2/4/8/16/30s` 退避，连续稳定 60 秒后清零；连续 6 次失败进入等待手动重试状态。端口冲突、解释器或依赖缺失直接给出诊断。卸载或关闭任一宿主只注销自身，最后一个宿主退出后由进程在无写入、无活动任务时空闲退出。worker 恢复按账本和 attempt 核对原进程及回执，禁止重放已提交的启动。
- **面板握手。** `index.js::apply()` 经宿主插件消息通道向外层 `Monitor()` 推送启动、退避、故障与版本信息，iframe 未加载时仍能重试。内页 `/api/state` 失败则显示最后成功刷新时间，禁用写操作。保留 `DashboardHandler.parse_request()` 的 Host 校验与 `do_POST()` 的同源动作校验。宿主为指定 scope 签发短期面板凭据，经可信宿主通道和限定目标来源的 iframe 消息交给页面，禁止在 URL 放凭据，也禁止根据页面传来的 profile 切库。直接打开本机页默认只读。

### 2.3 数据归属、迁移和并发（R3）

| 数据 | 目标归属与行为 |
| --- | --- |
| 原生 Codex 会话 | 两宿主按 `codex_paths.codex_home()` 读取 `sessions/**/rollout-*.jsonl`（含压缩日志）和 `state_*.sqlite`。共享浏览、搜索和原生状态；DSH 会话与 workspace 注册按有效 `dsh_home` 和 profile 处理。原生会话 ID 与 Monitor 派单 ID 分开。 |
| Codex 额度 | 拟用 `~/.codex/antigravity-monitor-quota.sqlite` 保存共享 `codex_quota_snapshot`。`dashboard_server.py::_quota_scope()` 按 Codex home 与可获得的账户标识分区，账户切换清缓存，旧快照仅在来源可确认时承接。首次打开从 v17 旧表只读导入，事务内按源时间择新；账号无法确认时走原有刷新链。保留 `/api/state?quota=force`、`account/rateLimits/read` 兜底及 `stale`、`age_ms`；同一 home 同时刷新合并，旧结果不能覆盖新快照。 |
| Monitor 派单 | 支持 `shared`（现有 `~/.codex/antigravity-monitor.sqlite`）、`host`（`~/.codex/monitor/ledgers/<host>/antigravity-monitor.sqlite`）、`profile`（`~/.codex/monitor/ledgers/<host>/<profile>/antigravity-monitor.sqlite`）。DSH 新安装默认 `profile`，反重力升级默认沿用 `shared` 的历史；可显式为 scope 配置本机绝对账本目录。共享模式下按宿主标识和稳定 profile ID 命名空间化对话，派单记录跨宿主共用须显式加入同一逻辑任务范围。反重力旧 ID 由兼容映射保留；未归属的历史仅在反重力适配器下读。 |
| 派单派生数据 | 派单日志、回执、follow-up 状态及工作区应用标记跟账本 scope 走。拆明 `routing.database()`、`codex_home()`、原生会话存放目录、工作树根目录各自的所有权，逐一替换以 `database().parent` 推断原生目录的调用。缓存、指纹和分页按 scope 隔离；环境变量只在启动配置读取，运行中按请求及 worker 显式传递。 |

- **同库写入。** 两宿主同时选执行器、取消或继续时，即使 HTTP/MCP 写操作由单服务接收，独立 worker 也会写 SQLite。保留 `routing.connection()` 的 WAL、外键、忙等待和 `BEGIN IMMEDIATE`，缩短事务并用 attempt 或 revision 作条件更新。并发确认同一派单仅一笔提交，同 ID 重试返回已有回执；忙超时返回可重试错误。每库迁移只由服务在独占迁移锁下进行，检查 `user_version` 和兼容范围，旧构建禁止写迁移后的库。
- **分库时的资源冲突。** 分开的项目记录仍可能续接同一原生会话或同时写一个工作区。把 `routing.claim_job_resources()` 的冲突仲裁扩展到用户级共享运行库，保留读写模式与工作区重叠判定。锁键用原生 home 加 executor/session，工作区用 Windows 规范路径。先在共享运行库提交带 scope、dispatch、attempt 的资源预留，再写派单库并启动；禁止跨两个库持写事务。失败释放预留；中途崩溃按派单状态、attempt 和进程身份核对恢复，结果不明确时保守保留并显示占用。
- **切换模式。** 新建 profile 库不复制旧任务。显式切换只改变后续使用的账本；旧历史以只读入口保留，活动任务归原账本直至结束。首次迁移用 SQLite 一致性备份，禁止复制正在写入的主 DB 文件或因切换覆盖任一账本。旧版同时运行时先禁写，避免绕过共享资源仲裁。

### 2.4 派单、模型和交互（R4、R5、R7）

DSH 发行包声明同包的 stdio MCP 启动入口，安装器通过目标 profile 的原生 MCP 注册机制登记 `codex-monitor`，启动命令指向已通过预检的 Python 3.13 与包内 `monitor/server.py`，使用 `dsh` 宿主模式和该 profile 的上下文。注册入口与参数由 `dsh-plugin/index.js` 对应的宿主适配维护。目标 DSH 版本的注册接口和上下文事件需在 P1 实机确认。发布时以目标 profile 中实际完成的 `initialize`、`tools/list` 及只读 `get_dispatch_status` 探测为准，确认注册后才为该 profile 宣告 ready。MCP 退出、卸载或状态超时即撤回写能力。真实 DSH 聊天还须做一次非演示派单验收。执行派单的 DSH 子进程禁用这份 Monitor 聊天 MCP 和桌面插件，避免递归注册或反向派单。

- `open_codex_monitor()` 从当前 DSH 聊天创建待派或派单，`continue_monitor_dispatch()`、`steer_monitor_dispatch()`、`cancel_monitor_dispatch()`、`get_dispatch_status()` 提供完整生命周期。宿主适配把可信 DSH 会话 ID 映射到 Monitor 对话 ID，面板切换聊天即撤销旧的操作绑定。MCP 调用使用宿主提供的调用会话上下文，不能用模型传入的 `conversation_id` 或界面最后选中的聊天作为归属证明。上下文缺失时拒绝派单并提示重新绑定。核心验证后续请求的 scope、父派单和 attempt。P1 无活动聊天时可浏览本机历史及配置新对话默认模型，派单入口提示先选择 DSH 聊天。
- `ui-src/app.ts` 的 `confirmDispatch()`、`submitSetting()`、`loadModelOptions()` 接入统一面板调用接口。反重力走现有 MCP App，DSH 网页走同源 HTTP，通过拟增 `POST /api/dispatch/confirm`、`POST /api/dispatch/settings` 和 `GET /api/models?executor=…` 调用同一派单模块。设置只接受列出的动作。已有取消、续接、插队接口继续使用同一 scope 校验。首次派单用 `confirm_monitor_dispatch()` 确认待派 ID；「下一个派给」用 `set_monitor_executor()` 保存同一对话的后续新派单执行器。续接沿用原执行器，运行中任务保留启动设置。成功只以服务端回执与后续状态为准，刷新重放用同一个 ID。
- P0 移除「演示任务」入口，打开即进入本机会话，演示数据仅供开发预览。首次从「正在连接」进入本机会话，只有成功读取且没有会话才显示空态。读取失败显示数据源和重试，搜索无匹配另行提示。P0 DSH 及 P1 起 MCP 探测失败时明确标注「只读／Read-only」和原因，隐藏派单、Fast、模型编辑及任务写操作，服务端同时拒绝相应动作，保留历史、额度刷新和重试。DSH 的删除动作保持禁用，直到 P2 的 `monitor_only` 分支上线。执行器未安装时显示可用性及原因。

| 可选项 | 行为和约束 |
| --- | --- |
| 执行器 | `codex / dsh / claude`，显示为 Codex / DSH / Claude Code。匹配 `routing.availability()` 与实际启动检测。Claude Code 使用自身配置，面板暂无其模型、Fast、effort 和 subagent 编辑。 |
| Codex 模型和 effort | MCP `list_codex_models()` 与网页目录都调用 `model_catalog.available_models()`，保留 `models[].efforts`、`configured` 及 `unlistedConfiguredModel`。用当前对话的项目目录解析设置。只给出实际支持档位及自动；模型变化使已选档位失效时显示变更，确认后回到自动。 |
| Codex Fast | `set_codex_dispatch_speed()` 对应 `fast / standard / inherit`，只用于 Codex。确认待派时明确这一次的覆盖与是否保存为对话偏好。使用 `model_catalog.configured_fast()` 区分继承值和能力未知；不可用时给原因，启动失败返回明确错误。回执展示实际生效速度。 |
| DSH 模型、effort 和 subagent | `list_dsh_models()` 与网页目录复用 `model_catalog.dsh_models()`，按当前 profile、项目和 provider 列 `provider/model` 及可用档位。子代理只出现在 DSH 模型面板，独立于模型策略，沿用 `save_dsh_model_settings()` 和 `dispatch_worker.py::run_dsh()` 的 `dsh-no-subagent.yml`。用户关掉后，模型或派单工具请求不能重新开启。以启动记录核实 model、effort 和 subagent。 |
| 策略与「自定义」 | 「跟随配置」对应 `inherit_only`，由执行器决定模型；「自定义」对应 `allow_override`，允许选目录模型，手动 ID 在该模式下单独展开。宿主管理策略优先于对话及新对话默认设置，锁定原因显示在面板，服务端也拒绝绕过。现有 Codex 管理入口 `ANTIGRAVITY_MONITOR_CODEX_MODEL_POLICY` 由宿主适配传入，DSH 模型同样受 `require_dsh_override()` 校验。两种模式均可选已知兼容的 effort；目录失败时保留继承，手填仅在获准自定义时可用，未知档位回到自动。对话默认值、单次待派覆盖和新对话预设分开保存，启动时冻结实际选项。 |

### 2.5 任务治理与响应式入口（R6）

- **项目。** Monitor 维护 `project_key`（规范化项目路径或仓库标识）下的可见性及自有分组元数据。默认隐藏确认没有任何任务及原生会话的 `codex-probe-*` 项目，名称只用于识别候选，计数须来自完整索引而非当前分页；历史仍在索引时可一键显示空项目。删除项目先预览当前范围及任务数，默认只移除 Monitor 分组或隐藏自动发现的分组。项目含活动任务时禁用删除；已结束任务逐项用任务删除流程，项目操作不级联。DSH 注册器仅移除 Monitor 创建且已空的 workspace；同路径的原生项目、用户 workspace、工作树和磁盘目录均保留。
- **任务。** 以 `conversation_delete.py::deletion_plan()` 和 `finish_deletion()` 为基础追加 `monitor_only` 模式；DSH 的 `/api/conversation/delete` 以及项目菜单只暴露此模式。现有 `deletion()` 对关联 Codex、DSH 派单可能调用 `delete_codex()` 或 `delete_dsh()`，HTTP 当前还固定 `all_history=True`。新模式从可信 scope 校验归属并跳过原生删除分支。首步预览返回标题、范围、关联记录数及短期确认票据；次步点击「删除 Monitor 记录」才提交，事务内校验 scope、revision、任务和活动状态；状态变化或过期须重开确认。无派单证明的原生历史仅提供隐藏。原生会话、rollout 与 Codex state 全部保留，重扫后仍可在原生视图找到会话，已删 Monitor 关联用标记防止重建。反重力原有显式原生删除入口保持独立，其活跃性校验应接入共享资源预留。
- **宽面板。** 本机连接及版本提示放页首。派单执行器、Fast、模型在任务头工具栏；项目与任务的行菜单各自提供删除，项目列表提供「显示空项目」，确认与模型用居中对话框。
- **窄侧栏。** 保留连接提示和重试，常用任务选择沿用 `task-trigger`。派单动作收进「派单设置」、项目动作收进项目选择器，任务动作在任务标题旁的「更多」菜单。采用同一套对话框内容，改为占满可用宽度的可滚动布局，底部保留取消、保存或确认按钮。引导文字允许换行，超长模型名完整可读，支持键盘打开、Esc 和关闭后焦点返回，菜单禁止被 iframe 边界裁切。中英文本由 `ui-src/en.json` 与 `plugin/messages.en.json` 覆盖。

## 3. 分阶段方案

文件清单是后续实现计划。同组省略的目录沿用该组首个文件路径，`plugin/ui/app.html` 由 `ui-src/build.mjs` 生成。验收项留在对应阶段执行。

| 阶段 | 目标与改动文件 | 验收标准 | 回滚点 |
| --- | --- | --- | --- |
| **P0 独立只读** | `dsh-plugin/index.js`、`client.js`、`cordis.patch.yml`、`package.json` 接独立启动、包内 workspace 注册及本机页；`plugin/scripts/dsh-workspaces.mjs`、`plugin/dsh_groups.py` 接 profile 队列；`plugin/monitor_runtime.py`、`monitor_context.py`（新增）、`dashboard_server.py`、`server.py` 合并启动和健康探针；`plugin/quota_store.py`（新增）承接 v17 额度快照；`plugin/run_models.py`、`legacy_dispatch.py`、`workspace_names.py`、`dispatch_workspace.py`、`event_followup.py` 和 `install.py` 限定反重力专用读写；`ui-src/app.ts`、`en.json`、`build.mjs`、`sidebar.css`、`plugin/messages.en.json` 补齐只读、空态、故障与重试；`dsh-plugin/pack.py`、`dsh-plugin/README.md`、`requirements.txt` 支持最小安装、核心构建标识和诊断。 | 在无 `~/.gemini` 的 Windows 用户中用 Python 3.13 打开本机页，读取压缩与普通日志，验证 workspace 插件能消费本 profile 的注册请求。已有安装的 DSH 对旧派单库保持只读。验证 v17 快照可承接、重启共享额度、`quota=force` 刷新和 `stale/age_ms`。双宿主同时启动只有一个监听进程；再测已有兼容实例、遗留旧服务、外部端口占用、服务崩溃、依赖缺失、无会话和读取错误。窄侧栏和宽面板中英实际操作只读与重试。 | 备份 profile 插件清单与旧托管段，卸下 P0 包可恢复此前插件与配置。P0 仅新增额度库，回退时旧版仍可读取旧快照。先退出统一服务，再恢复旧宿主的端口行为。 |
| **P1 可用派单和派单隔离** | `dsh-plugin/index.js`、`pack.py`、`cordis.patch.yml` 安装本 profile 的 MCP，`client.js` 接上下文握手；`plugin/monitor_actions.py`（新增）、`monitor_context.py`、`dashboard_server.py`、`server.py` 统一动作；`plugin/routing.py`、`model_catalog.py`、`codex_paths.py`、`dispatch_workspace.py`、`dispatch_worker.py`、`dispatch_log.py`、`dispatch_status.py`、`followup_hook.py`、`event_followup.py`、`manual_compaction.py`、`conversation_delete.py` 传递 scope 并拆开原生 home 和派单路径；`ui-src/app.ts`、`dispatch.css`、`en.json`、`build.mjs`、`plugin/messages.en.json` 更新控件。 | 实际 DSH 聊天可发现工具并发出待确认派单，选 Codex 和 DSH 分别验证真实启动参数、模型、effort、Codex Fast、DSH 子代理关闭及回执。验证 Claude Code 可选条件、续接、插队、取消、状态与目录故障。模拟 MCP 退出或卸载并确认面板降级只读。验证双宿主同库并发确认只启动一次、分库互不串账本且共享资源冲突有效。宽窄 × 中英手测新增动作和状态。 | 关停新写入与 MCP 登记，保留各账本、回执和版本清单。完成在途任务再切回 P0。若需退到旧 schema，用迁移前备份建独立兼容实例，禁止覆盖已产生的新派单。 |
| **P2 治理与可重复发布** | `plugin/conversation_delete.py`、`dashboard_server.py`、`routing.py`、`workspace_names.py`、`scripts/dsh-workspaces.mjs`、`dsh_groups.py` 增加 Monitor 项目及任务治理；`ui-src/conversation-menu.ts`、`conversation-menu.css`、`app.ts`、`sidebar.css`、`build.mjs`、`en.json`、`plugin/messages.en.json` 加菜单和确认；`dsh-plugin/pack.py`、`package.json`、`README.md`、`scripts/package_release.py`、`plugin/updates.py`、`install.py`、`.github/workflows/verify.yml` 接入发布清单与漂移报告。 | 项目隐藏与恢复、空项目删除、任务双确认、取消、过期、状态变化、活动任务拦截、重扫后不复生均覆盖。用含真实原生会话的受控 fixture 验证删除 Monitor 记录后原生会话仍可从原生视图打开。Windows Python 3.13 一条命令产包和安装，切换包或篡改包内文件触发准确诊断。宽窄 × 中英逐项操作列表、确认、模型和派单。 | 关闭治理入口、保留隐藏状态与删除记录、恢复上一可兼容安装包并重启。恢复某条已删除 Monitor 记录需从删除前备份按 ID 恢复及校验，禁止用整库覆盖后来的派单。 |

每阶段以实际 iframe 内容宽度测试宽面板约 **1100 px**、窄侧栏约 **360 px**，分别用简体中文和英文操作。共用断点用 **779 / 780 / 781 px**，本阶段若改了其他断点，一并测各断点前后 1 px。检查入口可见、文字可读、焦点与键盘路径、弹窗按钮可点击以及提交回执。保存测试记录时注明宿主、profile、装包构建号、含故障的验证用例；现有 `tests/test_panel_regressions.py`、`test_conversation_delete.py`、`test_model_catalog.py`、`test_resource_leases.py`、`test_codex_quota.py` 可分别承接回归。

### P2 打包与漂移交付细节（R8）

- 计划发布命令为 `py -3.13 dsh-plugin/pack.py --install --profile desktop --output dist`。扩展 `pack.py::main()`，在暂存区按 lockfile 构建 UI，给 `ui-src/build.mjs` 增加输出目录参数；把同一仓库 `plugin/` 核心、UI、workspace、MCP 入口和锁定的运行依赖装入包。`npm pack` 后检查文件清单，经 DSH 自身的 `dsh plugin --profile desktop add <tgz>` 装包，注册本 profile，重载后探活。安装器预检 `sys.version_info`、`mcp`、`from backports import zstd` 及压缩 fixture，使用已选解释器的完整路径；失败时保留上一可用包及托管配置。反重力发布通过 `scripts/package_release.py::main()` 从同一核心清单取材。
- 统一生成包内 `monitor/build-manifest.json`（反重力包对应 `plugin/build-manifest.json`），记录产品版本、共享核心内容哈希、各宿主包哈希、协议及 schema 兼容范围。源码清单哈希覆盖实际用于打包的文件，含 dirty 构建；排除本机配置、缓存等可变文件。启动时记录实际加载的核心和资源构建号，定期核对磁盘清单，区分「构建不同」「已替换文件等重载」「协议或库版本不兼容」。
- 两个宿主各自校验本包，并向运行时报告构建信息。仓库通过计划命令 `py -3.13 dsh-plugin/pack.py --doctor --profile desktop` 计算源码实际哈希，对比报告；需要定位旧副本时，诊断命令可显式接收安装根再只读核对，缺少清单则显示「旧版／未上报」。DSH 插件本身只使用同包文件及运行时报告，反重力从未安装或未运行时仍可完整自检。协议兼容时提示漂移，涉及共享写入的协议、schema 不兼容时降级只读。DSH 的更新入口指向对应 profile 包安装，不调用 `MonitorUpdates.install()` 的反重力升级链。

## 4. 风险与取舍

| 风险 | 处理与取舍 |
| --- | --- |
| 双宿主并发写账本或分库后争抢同一会话 | 同库保留 SQLite WAL + 短事务，并在服务端用 ID、attempt、revision 去重。原生会话和工作区预留放共享运行库，短暂崩溃后的不确定预留需核对后释放。 |
| `18424` 被其他程序或旧版占用 | 校验服务身份、协议和数据根，冲突通过 iframe 外显示。切换端口需从唯一配置重启两端的连接。固定端口便于定位和复用，冲突时需显式处理。 |
| 三份副本版本漂移和迁移时混用 | 对比实际加载与包内哈希。可兼容版本提示同步，不兼容时拒绝写入；升级前做一致性备份，先解除旧实例和旧写入者。旧包缺少自报能力时通过只读诊断定位。 |
| MCP 注册失败、挂到错误 profile 或工具可见但无有效上下文 | 分别报告包启动、注册、协议和对话绑定状态；能力按 profile 发布。无派单能力时明确只读。保留由该 profile 发出的真实聊天派单作为发布门槛。 |
| 数据误删或会话删除与续接竞态 | DSH 只删有 scope 证明且已结束的 Monitor 记录，双确认带 revision，项目操作不级联。反重力显式原生删除与续接共享活跃检查和资源预留。 |
| 额度快照过期或账号切换显示旧值 | 明确来源、时间与 stale 状态。账户来源无法确认时重新扫描，失败保留可确认来源的旧值并标明过期，来源不明则显示暂无额度。 |
| Windows Python 或压缩依赖不一致 | 以显式 Python 3.13、固定运行依赖和压缩 fixture 预检。问题直接显示在宿主面板，安装步骤失败时恢复配置并保留旧包。 |

## 5. 待用户决策

| 决策 | 推荐选项 |
| --- | --- |
| 默认端口及配置层级 | 统一 `18424`，保留一个用户级端口配置。旧 `18423` 只用于诊断。 |
| DSH 新安装是否共享旧派单 | 默认每 profile 独立，旧库只读保留，反重力沿用现有路径。需共用派单时显式切到 `shared` 并选择共享任务范围。 |
| P0 是否带 DSH 派单 MCP | 先交付清楚标注的独立只读面板，P1 再与同源写操作、profile 绑定一起开启。 |
| DSH 是否提供原生会话删除入口 | DSH 仅删除 Monitor 记录或隐藏原生历史，原生会话交由其宿主管理。 |
| Claude Code 与手填模型首次开放范围 | Claude Code 仅作为已安装时可选的执行器。Codex／DSH 手填模型仅在允许覆盖的策略下提供。 |
