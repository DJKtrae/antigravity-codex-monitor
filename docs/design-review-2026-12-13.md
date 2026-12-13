# Antigravity Codex Monitor 架构设计评审报告

- **评审日期**：2026-12-13
- **评审基线**：`main`（已合并 `feat/dsh-standalone`，基线提交 `bc05e33`）
- **评审角色**：独立架构评审员（只读审计，不改实现代码）
- **参照设计文档**：`docs/dsh-standalone-redesign.md`、`docs/p5-dsh-event-followup-plan.md`
- **结构摸底工具**：`codegraph`（索引 109 文件、3,888 符号节点、11,349 依赖边）

---

## 1. 结论摘要

1. **治理与安全边界存在高危自相矛盾**：`/api/conversation/delete` 明确限定 `monitor_only`，但同文件的 `/api/projects`（`action=delete`）直接调用 `conversation_delete.deletion(..., all_history=True)`、`delete_codex()` 与 `delete_dsh()`，**级联永久删除全项目原生 Codex/DSH 会话**；同时 HTTP 面板的只读模式仅靠前端 `?readonly=1` 隐藏控件，服务端 `do_POST()` 缺乏宿主凭据与写权限门控。
2. **多账本隔离（`host`/`profile`）仅停留在路径入口，运行链路尚不可用**：`monitor_context.py` 默认仍为 `shared`；若切到 `host`/`profile`，`resource_leases` 与 `deleting_sessions` 未下沉到用户级共享库导致跨库无并发仲裁，且仍有 5 处 `routing.database().parent` 把账本父目录当作 `codex_home`（含删除与手动压缩），`codex_environment()` 还剥离了 `DATA_MODE`/`HOST`。
3. **双宿主单实例与启动协调“写而未接”**：`monitor_runtime.ensure_running()` 在生产代码中为 **0 调用**；DSH 侧 `dsh-plugin/index.js` 自行重写了一套无文件锁、无 `service_id`/`data_root` 校验的 `supervise()`（端口 `18424`），反重力侧 `plugin/server.py` 仍在 `18423` 内嵌 HTTP 服务。
4. **四执行器扩展成本高且已出现漏改缺陷**：`codex`/`dsh`/`claude`/`agy` 以横切 `if/elif` 分支和 4 套独立设置表并存（`routing.py` 16 处、`monitor_actions.py` 11 处、`app.ts` 7 处），新增 `agy` 时即遗漏 `codex_paths.py` 的 `ANTIGRAVITY_MONITOR_AGY_PATH` 环境白名单，导致 worker 启动时丢弃自定义 `agy` 路径。
5. **P5 通知、压缩与运维诊断存在明确缺口**：P5「DSH 派单自动通知」仅有设计文档尚未实现，DSH 派单仍回退 `timer`；Codex 手动压缩走上游 remote compact（当前 provider 不可用），独立 exec 会话仅提示新开任务，且 DSH 面板被前端 `readOnly` 常量永久屏蔽；此外守护进程启动后将 `stderr` 重定向到 `os.devnull`，运行时日志黑盒化。

---

## 2. 现状架构图

```mermaid
flowchart TB
  subgraph Host_AGY["反重力宿主 (Antigravity)"]
    AGY_MCP["plugin/server.py<br/>stdio MCP + MCP App HTML"]
    AGY_HTTP["内嵌 HTTP :18423<br/>(与 18424 各自独立)"]
    AGY_HOOK["followup_hook.py / event_followup.py<br/>(依赖 ~/.gemini/config sidecar)"]
  end

  subgraph Host_DSH["DSH 宿主 (DeepSeek Harness)"]
    DSH_IDX["dsh-plugin/index.js<br/>自研 supervise() 无文件锁<br/>SSE /codex-monitor/status"]
    DSH_CLI["dsh-plugin/client.js<br/>iframe /dsh?readonly=..."]
    DSH_WS["monitor/scripts/dsh-workspaces.mjs<br/>仅限 desktop profile"]
    DSH_MCP["@deepseek-ai/dsh-mcp-client<br/>-> monitor/server.py"]
  end

  subgraph Runtime["本机 Monitor 进程 (:18424)"]
    DASH["plugin/dashboard_server.py (2400 行)<br/>DashboardHandler + 状态聚合 + 项目治理<br/>启动后 stderr -> devnull"]
    ACT["plugin/monitor_actions.py<br/>HTTP/MCP 共享动作入口"]
    CTX["plugin/monitor_context.py<br/>默认 data_mode=shared"]
    RT["plugin/monitor_runtime.py<br/>ensure_running() 0 生产调用"]
    UI["plugin/ui/app.html (1.42 MB 单文件)<br/>由 ui-src/app.ts (5097 行) 构建"]
  end

  subgraph Data["本地持久层"]
    LEDGER["SQLite 派单账本 (v20)<br/>jobs / resource_leases / deleting_sessions<br/>4 套执行器设置表 (未分共享运行库)"]
    QUOTA["antigravity-monitor-quota.sqlite<br/>单行 id=1 · 无 WAL · 读开写事务"]
    NATIVE["原生数据<br/>~/.codex (state_*.sqlite, rollout-*.jsonl[.zst])<br/>~/.dsh (sessions/, workspace.json)<br/>~/.gemini (可选回退)"]
  end

  subgraph Workers["独立子进程执行器"]
    W["plugin/dispatch_worker.py (902 行)<br/>routing.use_ledger(argv[3])"]
    E1["Codex CLI<br/>codex_app_server.py"]
    E2["DSH CLI<br/>headless + dsh-*.mjs 桥接"]
    E3["Claude Code CLI<br/>stream-json"]
    E4["Antigravity CLI<br/>agy_cli.py"]
  end

  AGY_MCP --> ACT
  AGY_MCP -.可选启动.-> AGY_HTTP
  AGY_MCP --> AGY_HOOK
  DSH_IDX -- spawn :18424 --> DASH
  DSH_CLI -- iframe --> DASH
  DSH_MCP --> AGY_MCP
  DASH --> ACT
  DASH --> UI
  DASH -.仅用 load_runtime/service_id.-> RT
  ACT --> LEDGER
  ACT --> CTX
  DASH --> LEDGER
  DASH --> QUOTA
  DASH --> NATIVE
  LEDGER -- start_job() Popen --> W
  W --> E1
  W --> E2
  W --> E3
  W --> E4
```

---

## 3. 分维度评审与发现清单

### 3.1 架构与边界

#### [F-01 · 高] 双宿主单实例启动协调未接入，`monitor_runtime.ensure_running()` 为生产死代码
- **证据**：
  - `codegraph callers ensure_running` 返回无生产调用者（仅 `tests/test_monitor_runtime.py` 单测覆盖）。
  - `dsh-plugin/index.js:30-109,111-212` 在 JS 侧另写了一套 `probe()` / `startMonitor()` / `supervise()`：不持有 `runtime.lock`，退避计数仅存内存（宿主重载即丢失），`probe()` 只检查 `service === 'codex-monitor' && protocol === 1`，**不核对 `service_id`、`data_root`、`build` 与 `pid`**。
  - `plugin/server.py:43-55,1152-1153` 仍保留 `HTTP_PORT = 18423` 内嵌 `ThreadingHTTPServer`，端口冲突静默吞掉 `OSError`，未接入 `monitor_runtime.ensure_running()`。
  - `plugin/dashboard_server.py:2612-2616` 仅调用 `monitor_runtime.load_runtime()` 与 `service_id()`，未持全生命周期进程锁，也没有“最后宿主退出后空闲退出”的机制。
- **影响**：反重力与 DSH 双宿主同时启用时可能分别在 `18423` 与 `18424` 起两套服务并发读写本地缓存与 SQLite；DSH 多窗口/热重载竞态启动时无互斥锁保护，且无法识别 `codex_home` 指向不一致的同名实例。
- **建议**：在 DSH（通过薄 Python 启动子命令调用 `monitor_runtime.ensure_running()`）与反重力（替换 `18423` 内嵌逻辑）统一收口到单一 `18424` 守护进程，并在 `/api/health` 握手中强制比对 `service_id`、`protocol`、`data_root` 与构建清单哈希。

#### [F-02 · 中] 运行时仍存在多处 `~/.gemini` 硬编码回退，且 DSH workspace 队列未按 profile 隔离
- **证据**：
  - 仍硬编码 `~/.gemini` 路径：`plugin/dispatch_workspace.py:48`（scratch/worktree 根目录默认 `~/.gemini/antigravity/scratch`）、`plugin/run_models.py:105-107`（`brain_roots()`）、`plugin/workspace_names.py:33-34`（`conversation_summaries.db`）、`plugin/event_followup.py:139`（sidecar 配置探测）、`plugin/executables.py:264`（`~/.gemini/bin`）。
  - `plugin/dashboard_server.py:2216-2218` 在每次 `compute_fingerprint()` 中无条件 stat `~/.gemini/antigravity/conversation_summaries.db` 及其 `-wal`，未按 `monitor_context.resolve()["host"]` 隔离。
  - `plugin/scripts/dsh-workspaces.mjs:79-81` 写死 `if ((profile?.name || process.env.DSH_PROFILE || 'desktop') !== 'desktop') return;`，且 `plugin/dsh_groups.py` 所有生产者共用单个 `DSH_HOME/antigravity-monitor/pending` 队列，而非按 profile 分队列。
  - `plugin/dispatch_worker.py:599-614` 启动 `dsh headless` 时继承 `DSH_PROFILE` 环境变量，未显式传入禁用 `codex-monitor` / `mcp-codex-monitor` 的补丁或独立无插件 profile，存在 DSH 子进程递归加载 Monitor 插件的风险。
- **影响**：无 `~/.gemini` 环境下虽然多数读取容错返回空，但 worktree 仍会写入 `~/.gemini/antigravity/scratch/worktrees`；DSH 非 `desktop` profile 无法消费 workspace 归组；DSH 派单子进程存在反向加载 Monitor MCP 的隐患。
- **建议**：按 `monitor_context.resolve()["host"]` 明确门控反重力专属路径，DSH 宿主下将默认 worktree 根迁至 `dsh_home()` 或 `codex_home()/monitor/worktrees`；为 `dsh_groups.py` 与 `dsh-workspaces.mjs` 引入按 `profile` 命名的子队列；在 `run_dsh()` 增加禁用 Monitor 插件的 headless patch。

#### [F-03 · 中] 核心模块过度集中为巨石文件，且服务端进程级全局变量阻碍请求级 scope 路由
- **证据**：
  - 体量高度集中：`ui-src/app.ts` 5,097 行（538 符号）、`plugin/dashboard_server.py` 2,400 行（175 符号）、`plugin/routing.py` 2,191 行（149 符号）、`ui-src/build.mjs` 1,211 行（构建出 1,424,016 字节的单体 `plugin/ui/app.html`，内联 Base64 字体、`highlight.js` 与全部 CSS/JS）。
  - `plugin/dashboard_server.py:49-70` 在**模块导入时**绑定 `CODEX_HOME = routing.codex_home()`、`SESSIONS_DIR = CODEX_HOME / "sessions"`、`DISPATCH_LOG = CODEX_HOME / "codex-worker-dispatches.json"`，全局缓存 `_QUOTA_STATE`、`_QUOTA_FILE_CACHE` 亦为进程级单例，未按请求 `scope` 隔离。
- **影响**：单一本机进程无法同时服务不同宿主或不同 `DSH_PROFILE` 的独立账本（即使上层传入了不同上下文）；`app.ts` 与 `dashboard_server.py` 任何改动都容易产生隐式状态副作用（如 F-06 与 F-10 所示）。
- **建议**：将 `dashboard_server.py` 拆分为 `http_handler`、`state_builder`、`codex_quota`、`project_governance` 四块，并将路径与缓存改为按 `Scope` 对象索引；将 `ui-src/app.ts` 按面板状态存储、API 传输层、任务详情、模型设置弹窗拆分为独立模块。

#### [F-04 · 中] P5「DSH 派单自动通知」尚未落地，DSH 派单仍回退反重力文案与 `timer`
- **证据**：
  - 仓库中仅有方案文档 `docs/p5-dsh-event-followup-plan.md`，无 `plugin/dsh_followup.py`、无 `dsh-plugin/mcp-followup-bridge.js`、无 `/internal/dsh-followup/v1/*` 路由。
  - `plugin/event_followup.py:124-141` 的 `available()` 与 `wait_for_start()` 仍强依赖 `event_listeners(owner='*')` 的反重力 sidecar 进程及 `~/.gemini/config/config.json`。
  - `plugin/server.py:738-763` 对 DSH 聊天派单仍统一回退 `followup_mode="timer"`，并在回执中附带面向反重力目录的 `followup_artifact` 及英文提示 `Monitor event sidecar or App conversation status unavailable.`。
- **影响**：DSH 聊天发起派单后无法收到原生完成/失败/待答通知，Agent 被引导去读反重力对话目录中的 `followup_artifact`，在纯 DSH 环境下误导执行流程。
- **建议**：在 P5a 实现前，先在 `server.py:738-763` 按 `monitor_context.resolve()["host"] == "dsh"` 修正降级文案（不再承诺反重力 `followup_artifact`，改提示通过 `get_dispatch_status` 查状态），再按 `docs/p5-dsh-event-followup-plan.md` 分阶段实施 P5a/P5b。

---

### 3.2 数据与并发

#### [F-05 · 高] 非 `shared` 账本模式下多处路径假设与跨库并发锁同时失效
- **证据**：
  - `plugin/monitor_context.py:17` 仍默认 `data_mode = "shared"`，且 `dsh-plugin/index.js:79-86`、`dsh-plugin/cordis.patch.yml:20-23` 均未设置 `ANTIGRAVITY_MONITOR_DATA_MODE=profile`，与设计文档「DSH 新安装默认 `profile`」不一致。
  - 即使显式设置 `ANTIGRAVITY_MONITOR_DATA_MODE=profile` 或 `host`，以下 5 处代码仍将 `routing.database().parent` 当作 `codex_home`：
    1. `plugin/manual_compaction.py:174`：比较 `app-server` 返回的 `codexHome` 与 `routing.database().parent`，在 `profile`/`host` 模式下必然报错「Codex 会话目录与监控面板不一致」。
    2. `plugin/conversation_delete.py:98`：`delete_codex()` 同上校验必然失败。
    3. `plugin/conversation_delete.py:111`：重试删除时在 `routing.database().parent / "sessions"` 下扫 rollout，路径错误。
    4. `plugin/conversation_delete.py:203`：`codex_family()` 比对 `state_database().parent != routing.database().parent`，直接跳过 `thread_spawn_edges` 子线程查询。
    5. `plugin/event_followup.py:380`：以 `routing.database().parent` 作为事件目录基准。
  - `plugin/manual_compaction.py:62-63` 拉起压缩子进程时未传 ledger 路径参数，且使用 `routing.codex_environment()`（`plugin/codex_paths.py:46-48`），该函数白名单**不包含 `ANTIGRAVITY_MONITOR_DATA_MODE` 与 `ANTIGRAVITY_MONITOR_HOST`**，导致子进程打开错误的 `shared` 账本。
  - `plugin/routing.py:220-250,541-637`：`resource_leases` 与 `deleting_sessions` 均存储在**当前账本 SQLite 内部**，未独立到用户级共享运行库。
- **影响**：一旦启用 `host` 或 `profile` 模式，手动压缩与 Codex 原生删除直接失效；更严重的是，不同账本（如反重力 `shared` 与 DSH `profile`）之间完全丧失工作区写锁与原生会话互斥保护，会并发覆盖同一工作区或边删边续同一原生会话。
- **建议**：① 立即将上述 5 处 `routing.database().parent` 替换为 `routing.codex_home()`（`event_followup.py` 按账本目录归属单独处理），并在 `manual_compaction.py` 显式透传 ledger 路径；② 将 `resource_leases` 与 `deleting_sessions` 抽离到用户级共享运行库（如 `~/.codex/monitor/runtime-leases.sqlite`），落实设计文档 §2.3 的两阶段预留；③ 完成上述修复后，再在 DSH 新装配置中切换默认 `profile` 模式。

#### [F-06 · 中] SQLite Schema 向前兼容缺失与额度库并发写锁争用
- **证据**：
  - `plugin/routing.py:175-177`：`_ensure_schema(db)` 仅检查 `if user_version == SCHEMA_VERSION: return`，**未检测 `user_version > SCHEMA_VERSION`**。旧版本二进制打开新版（如 v21）数据库时，会跳过所有 `< N` 分支并直接继续执行写事务，破坏新版本表结构约束或触发器语义。
  - `plugin/quota_store.py:42-73`：
    - `_connection()` 使用裸 `sqlite3.connect(path)`，未开启 `PRAGMA journal_mode=WAL`（默认回滚日志 DELETE），未设置显式 `timeout`（仅默认 5s）。
    - 非验证模式下，`read_codex_quota_snapshot()` 走 `_connection()`，**每次读取都会执行 `BEGIN IMMEDIATE` 获取写锁**并执行 `CREATE TABLE IF NOT EXISTS`。
    - `codex_quota_snapshot` 表结构硬编码 `id INTEGER PRIMARY KEY CHECK(id=1)`，且 `plugin/dashboard_server.py:258` 的 `_quota_scope()` 仅返回 `(path_key(SESSIONS_DIR), quota_store.database())`，未纳入 Codex 账户标识，切号后无法按账号隔离缓存。
  - `plugin/routing.py:2093-2125`：`reap_interrupted()` 依赖 `updated < now_ms() - 15000` 加 `worker_alive(pid)` 回收失联任务；但仅在 `prepare()`/`choose()`/`fingerprint()` 等被动入口触发，且若 OS 发生快速 PID 复用（Windows 短周期进程常见），仅凭 PID 存活判定可能误判已死 worker 为存活。
- **影响**：多副本/升级过渡期旧版写入新版账本风险高；高频面板轮询下 `quota_store` 存在不必要的写锁争用；Codex 切换账号后可能短暂展示旧账号额度。
- **建议**：在 `_ensure_schema()` 开头显式拒绝 `user_version > SCHEMA_VERSION` 并返回升级提示；为 `quota_store.py` 开启 WAL + `timeout=12`，将读取改为普通只读事务（仅首次建表/导入 v17 走写事务），并在快照表增加 `account_key` 列；在 `jobs` / `trace` 中补充进程创建时间（start time）或句柄租约文件辅助 `reap_interrupted()` 规避 PID 复用。

---

### 3.3 安全与治理

#### [F-07 · 高] 项目删除端点绕过 `monitor_only` 边界，级联永久删除原生会话且缺失并发锁
- **证据**：
  - `plugin/dashboard_server.py:2457-2466` 对单任务删除 `/api/conversation/delete` 强制校验 `mode == "monitor_only"`，并注释说明：「The panel endpoint only exposes Monitor-record deletion. Native executor deletion stays on the explicit Antigravity MCP tool.」
  - 然而紧随其后的 `POST /api/projects`（`action="delete"`）调用 `_delete_project()`（`plugin/dashboard_server.py:850-888`，引入自提交 `793c6f6`）：
    - 对有派单记录的条目调用 `conversation_delete.deletion(..., all_history=True)`（内部调用 `delete_codex()` / `delete_dsh()`），跨越当前对话边界删除所有历史与原生数据；
    - 对纯原生条目直接调用 `conversation_delete.delete_codex(sid)`（发 RPC `thread/delete`）或 `conversation_delete.delete_dsh(sid)`（`shutil.rmtree` 删会话目录），**完全绕过了 `deleting_sessions` 锁登记与 `codex_context.require_idle()` 压缩互斥校验**；
    - `project_delete_plan()`（`plugin/dashboard_server.py:842-847`）仅读取 `build_state(limit=500, include_hidden=True)`，若历史会话超过 500 条，超出部分的活动任务既不会被拦截也不会出现在预览计数中。
- **影响**：直接违背 `docs/dsh-standalone-redesign.md` §2.5 & §5「DSH 仅删 Monitor 记录、项目操作不级联原生会话」的安全承诺；且无锁直删原生 Codex/DSH 会话可能与正在进行的手动压缩或外部客户端会话产生数据竞争。
- **建议**：将 `/api/projects` 的删除行为收敛为 `monitor_only`（或隐藏空项目 / 移除 Monitor 分组元数据），禁止从 HTTP 面板级联调用 `delete_codex()` / `delete_dsh()`；若业务确需整项目原生清理，必须将其放到显式授权入口，走完整索引（而非 `limit=500`）并为每条原生会话登记 `deleting_sessions` 与空闲检查。

#### [F-08 · 高] HTTP 面板只读模式仅靠前端 URL 参数约束，服务端无写权限与 scope 鉴权
- **证据**：
  - `dsh-plugin/client.js:21-25` 通过 `?readonly=1` 告诉 iframe 进入只读态；`ui-src/app.ts:162-178,485-489` 仅在浏览器 JS 侧隐藏按钮。
  - 服务端 `plugin/monitor_actions.py:11-12` 将 `CAPABILITIES` 静态写死为 `{"dispatch": True, "models": True, "delete": True, "agy_models": True, "agy_quota": True}`，`dashboard_server.py:2565,2586` 无条件返回全开能力。
  - `plugin/dashboard_server.py:2333-2479`：`parse_request()` 校验 `Host` 为 `127.0.0.1:<port>` 或 `localhost:<port>`，`do_POST()` 校验 `Origin == "http://" + Host`、`X-Monitor-Action` 和 `Content-Type: application/json`。除此之外**没有任何宿主签发令牌或读写能力判定**；环境变量 `ANTIGRAVITY_MONITOR_VERIFY_READ_ONLY` 也仅在 `project_action()`（891 行）和 `conversation_delete.py`（245/398 行）检查，`confirm`/`settings`/`continue`/`steer`/`stop`/`compact`/`update` 均未检查。
  - `plugin/dashboard_server.py:2455-2456` 的 `stop` 动作传入空 `scope=""`，`continue`/`steer` 若未传 `conversation_id` 会直接采用 `jobs` 表的 `owner[0]`（2437、2449 行），允许任意同源页面操作任意对话的任务。
- **影响**：用户或本机任意能加载 `http://127.0.0.1:18424/dsh` 的页面（例如直接用浏览器打开 URL 或去掉 `?readonly=1`）即可获得完整的派单执行（`full-access` 写盘与任意命令执行）、更新安装与删除权限，与设计文档 §2.2「直接打开本机页默认只读、宿主签发短期面板凭据」严重偏离。
- **建议**：实现设计文档 §2.2 的宿主短期写凭据机制（经 DSH `webServer` owner 通道下发，通过受限 `postMessage` 注入 iframe，后端在 `do_POST()` 校验 `X-Monitor-Token` 与绑定 `scope`）；无有效凭据时 `/api/state` 返回全 `False` 的 `capabilities` 且所有 `POST /api/*` 返回 `403`（仅保留语言切换/只读刷新）。

#### [F-09 · 低] `ANTIGRAVITY_MONITOR_WRITE_SANDBOX` 默认 `full-access` 且 Claude/Agy 不支持受限写沙盒
- **证据**：
  - `plugin/routing.py:78-84`：`dispatch_sandbox("write")` 默认返回 `"full-access"`，仅在显式配置 `ANTIGRAVITY_MONITOR_WRITE_SANDBOX=workspace-write` 时降权。
  - `plugin/routing.py:791-794`：当策略为 `workspace-write` 时，`claude` 与 `agy` 直接拒绝写模式派单；`plugin/dispatch_worker.py:611-612` 在 `full-access` 下向 DSH 传入 `--permission-mode danger-full-access --approval-policy never`。
- **影响**：默认配置下所有写派单均拥有本机用户无审批全盘读写与命令执行权限，结合 F-08 的无令牌 HTTP 接口会显著放大攻击面。
- **建议**：在面板与文档中清晰标识当前沙盒等级；优先补齐 F-08 写凭据隔离，并评估对支持 `workspace-write` 的执行器提供更细粒度的默认受限策略。

---

### 3.4 扩展性（4 套执行器与模型/强度下发）

#### [F-10 · 中] 4 套执行器以水平硬编码分支扩展，配置模型割裂且已导致 `agy` 环境变量遗漏
- **证据**：
  - 硬编码 `executor == ...` 分支遍布全栈：`plugin/routing.py`（16 处）、`plugin/monitor_actions.py`（11 处）、`ui-src/app.ts`（7 处）、`plugin/dispatch_worker.py`（`run_codex`/`run_dsh`/`run_claude`/`run_agy` 及行 897–946）、`plugin/conversation_delete.py`（3 处）、`plugin/dashboard_server.py`（2 处）。
  - **已暴露的漏改 Bug**：`plugin/codex_paths.py:46-48` 的 `codex_environment()` 白名单包含 `CODEX_PATH`、`DSH_PATH`、`CLAUDE_PATH`，但**遗漏了 `ANTIGRAVITY_MONITOR_AGY_PATH`**（该变量在 `plugin/executables.py` 中被使用）。结果是主进程可发现自定义路径的 `agy`，而 `dispatch_worker.py` 启动后该环境变量被剥离导致派单找不到 CLI。
  - **四套执行器的模型/策略/强度机制高度不统一**：
    - `codex`：`conversation_settings` 表 + `new_chat_model_settings` + `POLICY_ENV` 环境变量策略锁 + `codex_speed` + `EFFORTS`；
    - `dsh`：`dsh_settings` + `dsh_launch_settings` + `new_chat_model_settings` + `allow_subagents` + 自定义正则强度；
    - `claude`：`claude_settings` 表（`model`/`effort`/`fallback`），不支持 `new_chat_model_settings`、不支持策略锁；
    - `agy`：`agy_settings` 表（仅 `model`，无 `effort`/策略锁/`new_chat_model_settings`），且 `plugin/agy_cli.py:51-63` 硬编码了模型族别名与展示名映射表（`FAMILY_LABELS`），`plugin/server.py:71` 的 MCP instructions 文案仍只列出 `Codex, DSH and Claude Code` 未同步更新 `Antigravity`。
- **影响**：每新增第 5 套执行器都需要改动 10+ 文件、新增至少 1–2 张 SQLite 表与前端独立弹窗分支，极易遗漏环境白名单、沙盒校验、删除逻辑或 MCP 文案。
- **建议**：① 立即在 `plugin/codex_paths.py:47` 补入 `"AGY_PATH"`；② 抽象统一的 `ExecutorAdapter` 注册表（声明 `id`、`env_path_var`、`capabilities`、`catalog()`、`build_command()`、`project_event()`、`delete_native()`）；③ 将 4 套分散的设置表逐步统一为 `(conversation, executor, settings_json)` 结构，减少 schema 版本频繁膨胀（当前已达 v20）。

#### [F-11 · 中] Codex 手动压缩受限于上游 remote compact，且 DSH 面板侧被前端常量误锁
- **证据**：
  - `plugin/manual_compaction.py:188` 通过 `codex app-server` 发送 `thread/compact/start`（走 Codex 0.177 的 remote compaction，在当前账号 provider 上无 workspace 路由响应导致失败）。
  - 提交 `05c082a` 已修正独立 Codex exec 会话（无 `dispatch_id`）的提示文案（`ui-src/app.ts:1401`：「独立 Codex 会话无法在这里压缩；上下文接近上限时建议新开任务。」），不再误导用户去 Codex 客户端打开。
  - 但 `ui-src/app.ts:164` 定义了 `const readOnly = isDshPanel || forceReadOnly;`，而 `ui-src/app.ts:1305` 与 `1345` 均用 `!readOnly`（而非 `dispatchEnabled()`）门控压缩按钮。因此即使在可写的 DSH 面板中，Monitor 托管的 Codex 派单也完全无法看到或触发压缩按钮（尽管 `dashboard_server.py:2381,2425` 已暴露 `POST /api/dispatch/compact`）。
- **影响**：前端存在两套并行的只读语义（`readOnly` vs `dispatchEnabled()`），造成 DSH 面板功能与后端 HTTP 能力不一致；同时在 provider 不支持 remote compact 时，托管会话点击压缩仍会进入异步失败循环。
- **建议**：统一前端写权限判定函数（淘汰混用的 `readOnly` 常量，统一用 `dispatchEnabled()` + 细分能力位）；对 Codex remote compact 失败在错误分类上明确区分「当前 provider/账号不支持远程压缩」并直接建议新开任务，避免用户反复重试。

---

### 3.5 可测试性与运维

#### [F-12 · 中] 打包与升级双轨割裂、缺少漂移诊断，且守护进程运行日志被丢弃到 `devnull`
- **证据**：
  - `dsh-plugin/pack.py:46-66` 仅支持 `--output`，尚未实现设计文档 R8 规划的 `--install`、`--profile`、`--doctor`、Python 3.13 / `mcp` / `backports.zstd` 依赖预检与 `dsh plugin add` 自动化安装；生成的 `build-manifest.json`（行 36–43）仅含 `version` 和 `sha256`，缺少协议版本、schema 兼容范围与运行时热重载漂移对比。
  - 版本双轨未联动：`dsh-plugin/package.json:3` 为 `0.1.0`，`plugin/plugin.json:4` 为 `2.8.0`，`scripts/package_release.py` 仅打反重力 ZIP，不校验或同步 `dsh-plugin/`。
  - `plugin/updates.py:335-359` 的 `MonitorUpdates.install()` 强依赖 `self.root / "mcp_config.json"` 并执行反重力 `install.py`，而 `dashboard_server.py:2469-2474` 仍对 DSH 面板暴露 `/api/update/install`，DSH 侧点击更新只能报错「请从已安装的 Monitor 面板更新」。
  - `plugin/dashboard_server.py:2617-2620` 在 `STARTUP_STDERR_ENV == "1"` 时（DSH 启动路径即设此变量：`dsh-plugin/index.js:84`）把文件描述符 `2`（`stderr`）直接 `os.dup2` 重定向至 `os.devnull`，且全项目仅 `agy_cli.py` 与 `dashboard_server.py` 声明了 `logging.getLogger(__name__)` 却**从未配置任何日志 handler/文件输出**。
- **影响**：守护进程一旦启动成功，后续所有 `_LOG.warning`（额度读写失败、RPC 异常）、HTTP 请求错误和未捕获线程 traceback 全部静默消失，线上故障排查几乎无从下手；多份本地副本（仓库、`~/.gemini`、`~/.dsh`）版本漂移无法自诊断。
- **建议**：① 为守护进程增加受大小限制的轮转诊断日志文件（如 `%LOCALAPPDATA%/CodexMonitor/monitor.log`，过滤凭据与提示词原文），替代 `os.devnull` 吞日志；② 在 DSH 宿主模式下将 `/api/update/install` 替换为指向 DSH 包升级指引或返回明确不支持，避免走反重力更新器；③ 补齐 `dsh-plugin/pack.py --doctor` 漂移检测与运行时 `/api/health` 清单校验。

#### [F-13 · 低] 测试覆盖广但 CI 与目标运行环境存在断层
- **证据**：
  - 仓库共有 38 个测试文件、491 个 `test_*` 用例，覆盖账本、租约、删除、压缩、问答、多任务 UI 与 DSH 插件等核心逻辑，基础扎实。
  - 但 `.github/workflows/verify.yml:26-32,57-64` 仅在 Ubuntu（Python 3.10）、macOS（Python 3.12）、Windows（Python 3.12）运行 `unittest` 与 `install.py` 验证：**未覆盖设计文档明确要求的 Python 3.13 + `backports.zstd` 压缩日志环境，未执行 `dsh-plugin/pack.py` 打包校验**。
  - 多项集成与 UI 测试依赖宿主机外部二进制：例如 `tests/test_dsh_monitor_ui.py:17-22` 搜索本机 Chrome/Edge，`tests/test_live_transports.py:209-236` 依赖 `node` 可用，且 `tests/test_monitor_runtime.py` 仅验证了未被生产接入的 `ensure_running()`，造成“绿灯单测但生产路径未接线”的盲区。
- **影响**：DSH 打包回归、Python 3.13 压缩依赖缺失与生产启动链路断连无法在 CI 中提前暴露。
- **建议**：在 `verify.yml` 增加 Windows Python 3.13 矩阵（覆盖 `backports.zstd` fixture 与 `dsh-plugin/pack.py` 打包及 manifest 校验），并为真实启动链补一条端到端测试（验证 DSH `index.js` -> `monitor_runtime` -> `dashboard_server` 的真实握手）。

---

## 4. 与设计文档的对照

### 4.1 对照 `docs/dsh-standalone-redesign.md`

| 设计目标 | 状态 | 现状核实与代码证据 |
| --- | --- | --- |
| **P0 · 移除默认 `?demo=1`，直入本机会话 + 连接/失败/重试外框** | **已达成** | `dsh-plugin/client.js:24-25` 仅透传显式 `demo=1`，外层实现连接态/降级/重试 UI；`dsh-plugin/cordis.patch.yml:1-5` 包内注册 workspace 插件。 |
| **P0 · 独立额度库 `antigravity-monitor-quota.sqlite` 承接 v17 快照** | **部分达成 / 有偏离** | `plugin/quota_store.py` 已独立建库并兼容导入 v17；但缺 WAL 与账号分区，且每次普通读开 `BEGIN IMMEDIATE` 写事务（见 F-06）。 |
| **P0/R2 · 统一单实例 `18424` + `ensure_running()` 互斥锁与身份握手** | **偏离 / 缺口** | `monitor_runtime.py` 已实现但生产 0 调用；`dsh-plugin/index.js` 自建无锁 supervisor；`plugin/server.py` 仍内嵌 `18423`（见 F-01）。 |
| **P0/R1 · 彻底脱离 `~/.gemini` 依赖 + per-profile workspace 队列** | **偏离** | 仍有 5 处 `~/.gemini` 硬编码回退；`dsh-workspaces.mjs:81` 仅限 `desktop` profile，队列按 `DSH_HOME` 共用（见 F-02）。 |
| **P1/R4 · DSH 同包注册 stdio MCP + 统一 `monitor_actions` 动作层** | **已达成（主体）** | `dsh-plugin/cordis.patch.yml:6-23` 已注册 `@deepseek-ai/dsh-mcp-client` 指向包内 `monitor/server.py`；`plugin/monitor_actions.py` 与 `/api/dispatch/confirm`、`/api/dispatch/settings`、`/api/models` 已打通。 |
| **P1/R3 · DSH 新装默认 `profile` 账本 + 跨库共享资源仲裁** | **偏离 / 缺口** | `monitor_context.py:17` 仍默认 `shared`；5 处 `database().parent` 阻断分库；`resource_leases` / `deleting_sessions` 未迁出至共享运行库（见 F-05）。 |
| **P1/R2 & R4 · 服务端只读门控与宿主签发短期面板凭据、不可信 `conversation_id` 拒绝** | **缺口** | 服务端无面板凭据校验，`CAPABILITIES` 常量全 `True`，直连本机页默认可写；DSH MCP 仍依赖模型传入 `conversation_id`（见 F-08）。 |
| **P2/R6 · 任务治理 `monitor_only` + 项目操作不级联原生删除** | **严重偏离** | 单任务 `/api/conversation/delete` 已限制 `monitor_only` 并实现双确认令牌；但项目 `/api/projects action=delete` 反而级联永久删除原生 Codex/DSH 会话（见 F-07）。 |
| **P2/R8 · 一条命令打包安装（`--install`/`--doctor`）与漂移检测** | **缺口** | `dsh-plugin/pack.py` 已生成 `build-manifest.json` 并校验包内文件，但未实现 `--install`/`--doctor`/Python 3.13 预检与运行时漂移告警；DSH 更新仍指向反重力更新器（见 F-12）。 |

### 4.2 对照 `docs/p5-dsh-event-followup-plan.md`

| 设计目标 | 状态 | 现状核实与代码证据 |
| --- | --- | --- |
| **P5a · Host 拉取持久通知队列 + 签名调用元数据（`mcp-followup-bridge.js` / `dsh_followup.py`）** | **未实现（缺口）** | 仅设计文档合入，代码库无对应模块、数据表与 `/internal/dsh-followup/v1/*` 接口；DSH 派单统一回退 `timer`（见 F-04）。 |
| **P5b · 问题事件通知、同会话限量聚合与已答抑制** | **未实现（缺口）** | 依赖 P5a 落地后推进。 |

---

## 5. 可复用的后续工作清单（按优先级）

### P0（阻断级：安全边界与数据正确性，建议优先处理）

1. **收敛项目删除边界并补齐原生删除锁（对应 F-07）**
   - **范围**：`plugin/dashboard_server.py`（`_delete_project`、`project_delete_plan`、`project_action`）、`ui-src/app.ts`、`tests/test_conversation_delete.py`
   - **目标**：HTTP 面板 `/api/projects action=delete` 仅允许删除 Monitor 记录或隐藏项目，禁止级联调用 `delete_codex()` / `delete_dsh()`；若保留显式原生清理，须迁至专用授权入口、扫描全量索引并在删除前写入 `deleting_sessions` 与校验 `codex_context.require_idle()`。
   - **验收**：单测与 UI 回归验证 DSH 面板删除项目后原生 `~/.codex/sessions` 与 `~/.dsh/sessions` 文件完好。

2. **落地面板服务端写权限门控与宿主短期凭据（对应 F-08）**
   - **范围**：`dsh-plugin/index.js`、`dsh-plugin/client.js`、`plugin/dashboard_server.py`、`plugin/monitor_actions.py`、`ui-src/app.ts`
   - **目标**：为 `DashboardHandler` 引入宿主签发的短期写凭据（非 URL 传参，由宿主经可信通道与受限 `postMessage` 传递）；无有效凭据（含浏览器直开 `127.0.0.1:18424/dsh`）时，`capabilities` 返回只读且所有写 `POST /api/*` 返回 `403`；校验 `stop`/`continue`/`steer` 的对话归属。
   - **验收**：无 token 请求所有写端点均返回 `403`；仅携带有效宿主 token 且匹配 scope 时允许写入。

3. **修复 `codex_paths` 白名单与 5 处 `database().parent` 耦合（对应 F-05、F-10）**
   - **范围**：`plugin/codex_paths.py`、`plugin/conversation_delete.py`、`plugin/manual_compaction.py`、`plugin/event_followup.py`、`plugin/routing.py`
   - **目标**：① `codex_environment()` 补齐 `ANTIGRAVITY_MONITOR_AGY_PATH`（以及按需透传非敏感上下文）；② 将 5 处 `routing.database().parent` 改为 `routing.codex_home()`（`manual_compaction.py` 显式传递 ledger 路径给子进程）；③ `_ensure_schema()` 显式拒绝 `user_version > SCHEMA_VERSION`。
   - **验收**：在 `ANTIGRAVITY_MONITOR_DATA_MODE=profile` 下补齐 `manual_compaction`、`conversation_delete` 与 `agy` 自定义路径派单测试全部通过。

### P1（高优：架构收敛、并发健壮性与 P5 推进）

4. **打通跨账本共享资源仲裁库，再切换 DSH 默认 `profile` 模式（对应 F-05）**
   - **范围**：`plugin/routing.py`、`plugin/monitor_context.py`、`dsh-plugin/index.js`、`dsh-plugin/cordis.patch.yml`、`tests/test_resource_leases.py`
   - **目标**：将 `resource_leases` 与 `deleting_sessions` 迁至用户级共享运行库，实现跨 `shared`/`host`/`profile` 账本的工作区重叠与原生会话互斥；完成后在 DSH 新装配置默认启用 `profile` 模式并保留旧 `shared` 库只读入口。
   - **验收**：双账本并发写同一工作区或续接同一原生会话触发确定性 `resource_conflict`。

5. **收口双宿主单实例生命周期到 `monitor_runtime.py`（对应 F-01）**
   - **范围**：`plugin/monitor_runtime.py`、`plugin/server.py`、`plugin/dashboard_server.py`、`dsh-plugin/index.js`、`tests/test_monitor_runtime.py`、`tests/test_dsh_plugin.py`
   - **目标**：由 DSH 与反重力统一通过 `monitor_runtime.ensure_running()` 复用唯一 `18424` 守护进程，校核 `service_id`/`protocol`/`data_root`/`build`；废弃 `18423` 常驻双开（仅作旧版冲突诊断）。
   - **验收**：双宿主并发拉起仅产生 1 个监听进程；`codex_home` 不一致时返回明确冲突提示。

6. **优化 `quota_store.py` 并发与账号隔离，补齐守护进程日志（对应 F-06、F-12）**
   - **范围**：`plugin/quota_store.py`、`plugin/dashboard_server.py`、`tests/test_quota_store.py`、`tests/test_codex_quota.py`
   - **目标**：`quota_store` 启用 WAL + `timeout=12`、读写分离（普通读不开 `BEGIN IMMEDIATE`）、按账户标识分区；替换 `os.devnull` 重定向为受限轮转日志文件（`%LOCALAPPDATA%/CodexMonitor/monitor.log`）。
   - **验收**：并发轮询无 `database is locked`；异常告警可从轮转日志追溯且不含敏感载荷。

7. **按 `docs/p5-dsh-event-followup-plan.md` 实施 P5a，并先修 DSH 降级回执与压缩权限（对应 F-04、F-11）**
   - **范围**：`plugin/server.py`、`plugin/dsh_followup.py`（新增）、`dsh-plugin/mcp-followup-bridge.js`（新增）、`dsh-plugin/index.js`、`ui-src/app.ts`
   - **目标**：先修正 DSH 下 `timer` 回执不再引导读取反重力 `followup_artifact`，统一前端 `dispatchEnabled()` 替代误锁压缩的 `readOnly` 常量；再完成 DSH 桌面原型验证并交付 P5a（完成/失败自动通知）。
   - **验收**：DSH 会话发起真实短任务后关闭面板，完成后 5 秒内原会话收到幂等持久通知。

### P2（中期演进：去巨石、抽象执行器与发布工程化）

8. **抽象 `ExecutorAdapter` 与统一配置表，拆分巨石模块（对应 F-03、F-10）**
   - **范围**：`plugin/routing.py`、`plugin/monitor_actions.py`、`plugin/dispatch_worker.py`、`plugin/dashboard_server.py`、`ui-src/app.ts`
   - **目标**：建立统一执行器注册表与 `executor_settings` 通用存储，消除 4 套执行器的重复分支；将 `dashboard_server.py` 与 `app.ts` 按职责拆分为高内聚子模块，消除模块级 `CODEX_HOME` 静态绑定。
   - **验收**：新增模拟执行器无需在 `routing`/`monitor_actions` 新增专用表与 `if/elif` 分支；全量单测与 UI 回归保持通过。

9. **补齐 DSH 发布工具链、隔离 `run_dsh` 插件加载与 Python 3.13 CI（对应 F-02、F-12、F-13）**
   - **范围**：`dsh-plugin/pack.py`、`plugin/updates.py`、`plugin/dispatch_worker.py`、`plugin/scripts/dsh-workspaces.mjs`、`plugin/dsh_groups.py`、`.github/workflows/verify.yml`
   - **目标**：为 `dsh-plugin/pack.py` 增加 `--install`/`--doctor`/Python 3.13 与 `backports.zstd` 预检；DSH 宿主屏蔽反重力 `MonitorUpdates.install()`；`dsh_groups` 改为按 profile 分队列，`run_dsh()` 显式禁用 Monitor 插件；CI 增加 Windows Python 3.13 + DSH 打包验证。
   - **验收**：CI 绿灯覆盖 Python 3.13 与 `.tgz` 产物清单校验；`--doctor` 能检出包内文件篡改与版本漂移。
