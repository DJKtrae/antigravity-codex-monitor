# P5 · DSH 派单自动通知原对话

## 1. 目标与现状

从 DSH 对话发起的 Monitor 派单，在该轮完成、失败或出现需要用户回答的问题时，将一条可读通知送回发起会话。只要 Host 在运行，用户和 Agent 都无需轮询或手排定时器。Host 离线期间保留通知，重启后补送。接收与 Monitor 面板是否打开、能否写入无关。派单的执行器（Codex、DSH、Claude Code 或 Antigravity）与发起会话所属宿主是两个独立维度。

现在 `event_followup.available()` 要求 `event_listeners` 中 `owner='*'` 的 sidecar PID 存活，且 `host_state()` 找得到反重力 App 对话。其 `wait_for_start()` 还依赖 `~/.gemini/config/plugins` 安装目录及 sidecar 启用配置，独立入口需要 App 环境和 `agentapi`。DSH 从自己的 profile 加载包，当前 `open_codex_monitor` 回退到 `timer`，返回 `Monitor event sidecar or App conversation status unavailable.`。反重力的定时钩子使用该 App 的对话文件。DSH 的定时唤醒应直接读 Monitor 派单状态。见 [event_followup.py](../plugin/event_followup.py#L124)、[server.py](../plugin/server.py#L708)、[followup_hook.py](../plugin/followup_hook.py#L173)。

现有账本以 `jobs.status` 记录执行结果，以 `questions.state` 和 `revision` 记录问题。等待回答是可通知的交互状态，可能发生在运行中，也可能发生在一轮完成后。`dispatch_status.summary()` 已投影 `interaction_state="awaiting_user"`。待选执行器、运行进度和主动取消不产生 P5 通知。现有掉线回收会将进程失联记为 `aborted`，P5 保留该状态语义。见 [dispatch_status.py](../plugin/dispatch_status.py#L98)、[routing.py](../plugin/routing.py#L1990)。

## 2. 架构选型

| 方案 | 实现位置和时序 | 可靠性 | timer 兼容与选择 |
| --- | --- | --- | --- |
| **1 · Host 拉取持久通知队列（推荐）** | Python 账本随派单状态写通知事件，dashboard 提供专用 `/internal/dsh-followup/v1/*`（方案中的 `/api/notifications`）。`dsh-plugin/index.js` 在 Host 生命周期内拉取，向原会话投递并确认。建议空闲轮询 2 秒、单次请求限时 5 秒，健康且目标空闲时 P5a 以 5 秒内持久入对话为验收目标。 | 可独立于面板、MCP 调用和执行器恢复。通知有明确目标、投递记录和确认协议。专用接口分页和限量，避免 `/api/state` 的快照裁剪、历史扫描、查询范围和刷新频率影响投递。 | 新单按能力选择 DSH 事件或 timer，旧单遵守原回执。Host 仍负责面板与运行时监督。 |
| **2 · MCP 工具间隙拉取** | Python 持久入队，由 `server.py` 在后续工具调用前后取同一会话的事件。 | 下次调用时间无界，MCP 空闲或重启均不会主动唤醒。把工具结果返回给调用者也缺少 Host 会话持久化确认。 | 可保留原 timer，或用状态工具手动补查。核心目标要求无工具调用时也能通知，因此不采用。 |
| **3 · Host 为每单创建一次性 schedule** | Host 在派单提交后以原会话为目标创建一次性任务，到点检查，未就绪再排一个。短任务可从 30–60 秒起步，长任务从 120–180 秒起步。若 schedule 只负责发送唤醒消息，状态检查在被唤醒的 Agent 回合中运行。 | 需要恢复派单与 schedule ID 的映射，处理建单成功但回执丢失、切换和并发重排。一次唤醒很难覆盖完成前后出现的多个问题，检查频率也直接影响延迟和空转回合。 | 保留宿主现有一次性 schedule 作为降级机制。此次仍走现有 timer 回执和安排方式，自动建定时器可作为独立的后续增强。 |

方案 1 的职责划分为 **Host 识别发起人并投递，Python 选择跟进渠道并保存事实，dashboard 提供消费接口**。worker 和 MCP 都通过现有账本写入。Host 复用 `supervise()` 的进程状态和端口选择，在独立、可取消的循环中拉通知，避免面板状态接口慢请求拖住投递。通知循环在 `ctx.effect` 释放时停止，Host 热重载按租约接管。见 [dsh-plugin/index.js](../dsh-plugin/index.js#L111)。

## 3. Host 投递和可信会话绑定

### 3.1 先验证的宿主能力

用户已用 Cordis 确认 Host 服务存在。我另只读核对了本机安装包 `DeepSeek Harness/resources/app.asar` 的 DSH Desktop `0.3.0-rc.1` 实现。下列是源码证据，方法可用性和实际桌面行为仍需原型验证。

| 安装包模块（`dsh/node_modules/@deepseek-ai/` 下） | 可据此设计的行为 |
| --- | --- |
| `dsh-mcp-client/lib/index.js:679`、`:817`、`:864` | 自带 stdio bridge 的 `callTool` 仅发送 name 和 arguments。导出的 `createMcpToolDefinition()` 把 `exec` 交给调用回调，可以在 Host 侧取 `exec.agent.session.id`。 |
| `dsh-agent/lib/index.js:528`、`dsh-agent-loop/lib/index.js:599` | `requireInitiator()` 只在有执行上下文时调用。Agent 的 `followup()` 写 next-turn 并唤醒，`steer()` 针对 next-step。后台循环按已验证的会话 ID 取 Agent。 |
| `dsh-api-session-controller/lib/index.js:830`、`:895`、`:3814` | `prompt()` 以 `requestId` 查询既有接收记录，非空输入标成 `source.kind="user"`。该方法适合用户输入；监控通知需要保留插件来源。 |
| `dsh-cordis-host-runner/lib/index.js:22417`、`dsh-schedule/lib/index.js:1462`、`:1495` | Host 插件使用 `cordis-host-runner` 来源，聊天组件有对应的插件触发器。schedule 已有 `agent.followup()`、`sessions.flush()` 及重启后恢复未消费 inbox 消息的先例。 |

**P5a 可验证的发送实现**为 `createDshNotificationAdapter(ctx)`。用 `agents.get()` 获取目标，走经验证的 session 恢复路径打开已有冷会话（核对 profile、原会话 ID、仍存在且未归档的状态）。使用稳定消息 ID、DSH 已支持的插件来源 `cordis-host-runner` 和本地化固定模板，通过 `agent.followup()` 排到下一轮。既有 `createUserMessage()` 会生成随机 ID，原型用可接受已有 ID 的 `freezeMessage()` 校验带稳定 UUID 的消息形状。验证 Host 支持按 ID 读会话事件和 `ctx.sessions.flush()` 持久化。禁止创建替代会话、调用 `steer()` 或直接写 DSH 存储文件。 `system/message` 在当前会话实现中属于 system prompt；若后续宿主提供用户可见、可持久、按 ID 幂等的被动通知接口，优先换成被动投递。当前候选允许触发一轮 Agent，但投递依据是聊天中持久可读取的通知文本，模型是否回复不参与确认。

**忙碌与输入。** Host 按会话串行处理。运行中、宿主审批或已有用户消息待处理时，事件留在队列；收到 idle 或状态变化后再尝试，且每次入队都用 next-turn 语义兜住状态竞态。若宿主能提供可信的编辑状态，输入中延后，草稿提交、清空或失焦后经约 750 ms 的安静窗口再投递。当前源码尚未证实有编辑状态服务。缺少该信号时，须先实测 next-turn 投递在有草稿时不抢焦点、不清空草稿、不代提交、不打断已有轮次；通过后允许后台排队，手工提交的用户消息仍享优先。若验证失败，该宿主版本降级 timer，待有合适的编辑状态或被动通知接口再启用。Host 不因插件投递打开面板或切换当前聊天。

**消息模板。** 例如「Codex Monitor · 派单 `abc123` 已完成（Claude Code）。在 Monitor 查看结果。」、「派单 `def456` 执行失败（Antigravity）。在 Monitor 查看错误详情。」、「派单 `ghi789` 等待回答。在 Monitor 打开问题，或在此对话回复并明确派单编号。」正文包含类型、派单 ID、执行器和下一步。P5b 默认以过滤后的简短问题标题作为可选显示数据。会进入模型上下文的消息只用固定模板和校验过的标识，原始问题、提示词、日志、文件路径和结果通过现有授权的状态、面板或答题工具查看。审批仍须经现有用户操作确认，不能由通知代答。

### 3.2 MCP 工具与原会话的绑定

以 DSH 工具执行上下文的 `exec.agent.session.id` 为投递来源。可在同一调用范围用 `requireInitiator()` 辅助确认；发起人为目标 Agent 的情况须由 Host 解析并校验。初期支持用户直接发起的会话，子 Agent、远程身份或映射无法确认的调用走 timer。模型传来的 `conversation_id` 只作兼容参数。它与可信身份冲突时返回当前会话不匹配，既不提交也不投递。 `session_id`、`native_session_id`、workspace 以及当前打开的页面均不能充当发起身份。

现有 bridge 不传可信元数据，P5a 为本插件新增一层薄的 Host stdio 适配器 `dsh-plugin/mcp-followup-bridge.js`，通过官方 MCP SDK 连接原 `server.py`，使用已验证的 `createMcpToolDefinition()` 复用 Host 工具注册与结果投影，保留同一 `serverName`、公开工具名、现有 schema、取消及断线行为。只给涉及创建、切换或继续派单的调用签入可信上下文。普通查询仍按原工具转发。若 Host 版本无法使用该适配器，profile 改回现有 `@deepseek-ai/dsh-mcp-client` 注册并继续使用 timer。同一 profile 只注册一套工具。面板确认沿用已绑定 job；面板续接和答题产生的子单从父单继承同一已验证目标及当前渠道，不能从 iframe 提供新投递地址。直接以普通 HTTP 或无可信元数据的 MCP 派单时维持既有权限和 timer 行为。

### 3.3 线协议与鉴权

认证由 Host 和 Python 共同校验。使用本机用户专用、按 profile 登记的随机凭据，首次安装或启动以当前用户私有文件原子创建，通过可信配置路径供 Host 与两个 Python 进程读取。共享 dashboard 只承认预配置或受同用户保护登记的 profile 及对应 ledger；对账本范围不匹配的实例拒绝事件握手，继续服务原有面板。方案假设当前 OS 用户的 Host 和 Python 进程可信。凭据不放在工具参数、iframe、URL、状态流或日志。

| 方向 | 接口与数据 |
| --- | --- |
| Host → stdio MCP | `tools/call._meta["codex-monitor/dsh-invocation"]` 是签名封套。含 `v, profile_scope, ledger_id, origin_session_id, method, args_digest, timestamp, nonce`。Python 在请求入口用原始调用元数据验签，检查 30 秒时差、短期 nonce 去重、方法和参数摘要、当前账本与 Host 能力租约。合法重试使用新 nonce 与同一 `dispatch_id`。无有效签名时无法建立或改写已绑定的事件目标。 |
| Host → dashboard | `POST /internal/dsh-followup/v1/heartbeat` 登记 `host_instance_id, profile_scope, ledger_id, protocol, supported_kinds, adapter_capabilities`。建议每 5 秒续约，15 秒过期。租约用于新单选路；短时断线期间已绑定事件照常入队。MCP 通过对应账本读取短租约，核对能力后在派单事务里保存选择。 |
| Host ↔ dashboard | `POST …/claim` 获取限量的待投批次，返回 `batch_id, event_ids, session_id, lease_token, lease_until_ms, message_id, items`；`POST …/validate` 在开始发送前复核目标、各成员渠道代和问题版本，通过后封存批次、转为 `sending`；`POST …/settle` 按批次 ID、租约代和各事件结算 `delivered / deferred / retry / uncertain / suppressed`，带稳定宿主消息 ID 与已持久序号（可得时）。已落盘的 ACK 重试返回同一结果。 |

内部 HTTP 只走 loopback，沿用 `Host` 校验，并为该路由单独校验请求方法、协议、JSON 大小、时间戳、nonce 与 HMAC（覆盖方法、路径及正文摘要）。Host 也校验绑定请求 nonce、响应码和正文摘要的响应签名，防止误连同端口的旧进程或其他本机服务。禁止跨域、重定向和通过公有 API 领任务。`/api/health` 展示协议版本，实际能力由已认证的握手证明。认证失败返回 403，作用域或协议不匹配返回稳定错误码，过期租约返回 409。Host 到 dashboard、给 stdio 的调用证明及角色在签名中分域。stdio 签名使用固定的 JSON 规范化规则，测试跨语言键序和 Unicode。DSH `webServer` 保留 owner 限制的状态流，仅附 `notifications` 能力和面向用户的错误码。面板只读权限与 Host 消费凭据独立。

## 4. 账本、队列和恢复

### 4.1 最小数据模型

新增 Python 模块 `dsh_followup.py`，以现有 SQLite 事务为持久来源。使用独立的加法表、索引和触发器，避免重用 sidecar 的 `event_watches`、`event_outbox` 或覆写 `question_notifications` 的渠道状态。DDL 有独立幂等版本入口，旧版无表时状态读取仍可返回 timer 或旧 sidecar 方式。索引以 scope、状态、到期时间支持小批拉取。

| 表 | 关键列与约束 |
| --- | --- |
| `dsh_followup_bindings` | `dispatch_id` 主键，`ledger_id, profile_scope, conversation_id, origin_session_id, channel, fallback_code, generation, created_ms`。目标一经绑定固定，渠道可按版本切换。已选 DSH 渠道和 timer 都须有可重放的收据；历史无绑定的任务保持原路径。 |
| `dsh_followup_hosts` | `(ledger_id, profile_scope)` 主键，含 `host_instance_id, protocol, capabilities, expires_ms`。热重载或主实例更替用代号隔离陈旧消费者。 |
| `dsh_followup_events` | `event_id` 主键，`dispatch_id, attempt_id, kind, question_id, question_revision, occurred_ms, payload, state, available_ms, try_count, terminal_reason`。结束类键来自 `(scope, dispatch, attempt, kind)`，问题类再加 `(question_id, revision)`；统一序列化，避免分隔碰撞。对绑定 job 及新增事实分批查询。 |
| `dsh_followup_batches`、`dsh_followup_batch_items` | 批次记录 `batch_id, session_id, scope, message_id, state, host_instance_id, lease_token, lease_until_ms, prepared_payload, host_receipt`。成员表保存事件 ID、顺序和该事件的渠道代（一个批次可跨多个派单）。发送开始前持久化成员、确定性 UUID 和渲染内容；不确定重试沿用同一消息 ID。 |

### 4.2 生成、分类和合并

1. `bind_in_transaction()` 随 `routing.prepare()` 新 job 同事务写入，必须早于启动或完成。续接、答题转发、steer 产生的子单统一经 `inherit_binding()` 复制已验证目标和渠道，显式 timer 始终优先。已有派单 ID 重放回原收据，不按当前心跳覆盖。补挂仅允许已验证同会话的当前任务显式切换，登记时以事务起点读取当前状态。
2. `install_schema()` 增加作业终态和问题新增、状态或修订变化的轻量 SQLite 触发器，限定已绑定 DSH 事件派单，将结构化事实与原写入一同提交。终态必须实际进入 `completed` 或 `failed`，使用实际 attempt、执行器及状态。启动失败走真实的 `failed` 路径。快速重试覆盖 `jobs` 之前，旧 attempt 的终态已持久保存，仍可标明是上一尝试。worker 进程或 dashboard 在提交后崩溃均可补送。端点的维护步骤在写事务外运行既有 `reap_interrupted()`，不要求面板先刷新。
3. P5b 仅对当前 attempt 的开放问题出通知，覆盖 native blocking question 和完成后可续接的文本问题。入队和发送前校验 `questions.state='open'` 与 revision；已答、正在交付答案、关闭、过期或系统接管的问题标记为抑制。可明确重答且 revision 增加时生成新的事件。检查与发送间仍可能发生回复竞态，面板和工具用 `attempt_id, question_id, expected_question_revision` 拒绝陈旧操作。
4. P5a 每次单事件投递。P5b 在首个就绪事件后等约 1 秒，按同一 profile、账本、目标会话聚合，一批最多 5 项。问题优先，其次按发生时间和事件 ID 排序，限制每条长度，会话每 5 秒至多投一批，其余留队列。同一 attempt 已完成且有开放问题时合成一项「本轮完成，等待回答」，同一条消息确认两类事实；如果完成已送达，之后只报新问题。若同轮失败且仍有可续接问题，清楚列出「执行失败」和「仍有待答问题」。P5a 则按完成或失败通知，已有面板问题入口继续可用，回执明确该阶段不自动推送问题。

### 4.3 投递状态与重启

- **状态流。** `pending → leased → sending → delivered`。已知未发出可退回 `pending` 或延后，已关闭问题或用户取消跟进用 `suppressed`，永久不可达用 `undeliverable`。发送超时、Host 已写但 ACK 丢失等进入可恢复的 `uncertain`。约 30 秒租约由活跃 Host 持有并在需要时续期；取批、变更和确认都用比较后更新。归档会话先暂停，恢复后重试；确证删除时终止投递并保留原因，不改投其他会话。
- **去重跨越两个进程。** Python ACK 前崩溃时，下次用同一批次消息 ID 查目标的 `agent/inbox/spliced` 和 `user/message`，排除 fork 继承段。以 Host 单实例租约、同会话串行发送、确定性消息 ID 和提交前复核组合防重。若已有持久对话事件，直接补 ACK；若只持久写入 inbox，恢复原队列项并唤醒一次，借鉴现有 schedule 恢复逻辑，等待可见消息落盘后再 ACK。若已由用户从队列移除，识别该操作并抑制。若可确认不存在，才用原 ID 发送；查不到可靠的持久视图时保留不确定状态并重试读取。禁止通过换 ID 或重组不确定批次来恢复。过期租约的旧实例不能启动新发送，接管时先对账已在发送的批次。若宿主无法证明该入队与恢复链的幂等性，不发布事件能力。
- **发送互斥。** 租约过期后，旧进程仍可能从暂停点继续执行。原型需确认 DSH 对同一 profile 会话存储具有可验证的单 Host 写入保证，或为投递持有 profile 级进程互斥，进程退出时由操作系统释放。热重载等上一发送循环退出再交接。持有写权的实例始终先查稳定消息 ID，再入队。测试旧实例在校验后暂停、新实例接管及旧实例恢复的顺序。
- **重试与过期。** 暂时断线、Host 忙或持久化失败按 2、4、8、16、30、60 秒加抖动退避，后续封顶 60 秒；idle 和重启可提前复查。未送达的完成或失败事件无硬 TTL，超过 7 天标记为离线积压，P5b 用摘要限速补送，仍保留可定位到每单的记录。问题通知过期依据问题实际关闭、失效或版本更新，仍开放的问题在重启后可补送。已结束的投递可在 30 天后清除正文，保留 ID 墓碑直至派单记录删除。累计失败暴露稳定状态和诊断码。重启或维护清理不抹掉待投事实。
- **可观测性。** 记录队列深度、最老待投时间、心跳状态、重试和不确定次数、可追踪的派单与消息 ID、领批到确认耗时。错误日志不含签名和工作内容。程序只在宿主已确认聊天可见、已持久时对用户显示「已通知」。

## 5. 文件级改动

以下为实施清单，函数和接口名是拟议命名。行链接指向当前仓库已有入口。

| 侧 | 文件与入口 | 预计改动 |
| --- | --- | --- |
| Python | 新增 `plugin/dsh_followup.py`，现有 [routing.py](../plugin/routing.py#L116) | 实现 `install_schema(), bind_in_transaction(), inherit_binding(), claim_batches(), validate_batch(), settle_batch(), switch_channel()`。`routing.prepare()`、`_dispatch_receipt()` 和面板续接、答题转发共享选路与投影；`followup_mode_column()` 并入 DSH 渠道并兼容旧库。 |
| Python | [dispatch_worker.py](../plugin/dispatch_worker.py#L60)、[dispatch_status.py](../plugin/dispatch_status.py#L98)、[monitor_actions.py](../plugin/monitor_actions.py#L14) | 复用终态与问题的事务边界、现有状态和分页正文。把面板 confirm/continue/question_reply 产生的任务纳入继承路径。无需从 worker 发网络通知。 |
| Python | [event_followup.py](../plugin/event_followup.py#L131)、[followup_hook.py](../plugin/followup_hook.py#L173) | 继续由 `available()/switch()/stage()` 处理 App sidecar。在选路和 timer hook 中检查渠道归属，禁止 DSH job 注册 App watch 或被 App hook 消费。App artifact、hook 和 timer 标记照常工作。DSH timer 的状态来源为账本与状态工具。 |
| Python | [server.py](../plugin/server.py#L156)、[server.py](../plugin/server.py#L708)、[monitor_context.py](../plugin/monitor_context.py#L12) | 增加 `verified_dsh_invocation()`、`followup_receipt()`，识别宿主和 ledger，修改 `open_codex_monitor()`、续接及可创建子单的入口。区分事件选择、timer 触发条件和可读回执，沿用旧字段并增加渠道和原因码。 |
| Python | [dashboard_server.py](../plugin/dashboard_server.py#L2219) | 添加 `handle_dsh_followup()`，限制私有路由、域及请求大小，提供握手、领取、复核和确认。对已有公开状态只投影能力或用户有权查看的派单跟进方式。 |
| Host | [dsh-plugin/index.js](../dsh-plugin/index.js#L214)、新 `dsh-plugin/mcp-followup-bridge.js`、[cordis.patch.yml](../dsh-plugin/cordis.patch.yml#L1) | 加 `startDshFollowup()`、`createDshNotificationAdapter()` 和 `registerMonitorTools()`。可选注入 `agents/sessionController/tools/sessions` 等依赖，使版本不兼容时面板仍能启动。profile 配置选定 stdio 连接模式、协议和凭据引用。校验模块解析、SDK 依赖、锁定版本和包内容，必要时调整 `package.json`、`pack.py`。 |
| 界面与说明 | [client.js](../dsh-plugin/client.js#L9)、[app.ts](../ui-src/app.ts#L337)、[build.mjs](../ui-src/build.mjs#L941)、[sidebar.css](../ui-src/sidebar.css#L1)、`ui-src/en.json`、[messages.en.json](../plugin/messages.en.json)、[monitor-dispatch/SKILL.md](../plugin/skills/monitor-dispatch/SKILL.md#L36) | 中英文增加「DSH 自动通知」「定时跟进」及具体降级原因。接入现有跟进方式标签、待派选择弹窗和说明浮层；复用现有问题卡。`client.js` 显示 Host 协议能力，不把只读与事件禁用混为一谈。技能说明按 `followup_channel` 分流，DSH 定时醒来读状态，App 定时醒来读 artifact。 |
| 测试 | 新 `tests/test_dsh_followup.py`、`tests/test_dsh_followup_host.py`；扩展 [test_event_followup.py](../tests/test_event_followup.py#L104)、[test_questions.py](../tests/test_questions.py#L196)、[test_dsh_plugin.py](../tests/test_dsh_plugin.py#L64)、[test_dsh_monitor_ui.py](../tests/test_dsh_monitor_ui.py#L163) | 覆盖事件协议、真实事务写入、可靠投递、中文英文及宽窄回归。 |

## 6. 兼容与降级

- **跟进回执。** 保留 `followup_mode=event|timer`，增 `followup_channel=dsh_host|app_sidecar|timer`、`followup_kinds` 和结构化 `followup_fallback_code`。DSH 成功回执用「Monitor 会把派单结果通知到这条 DSH 对话」。缺少身份、心跳、协议、投递能力时回 `timer`，给出面向用户的具体原因，例如「DSH 自动通知不可用（宿主未注册）。定时跟进请在原对话创建一次性检查。」显式 timer 是用户选择，无失败提示。旧字段 `followup_artifact` 仍可读，只有 App 的文案承诺在其对话目录生成文件。
- **DSH timer。** 原会话可用 DSH 一次性 schedule，唤醒后用 `get_dispatch_status(conversation_id, dispatch_id)` 验证状态和问题，结束或用户停止后结单，仍未就绪才按既有上限重排一个。无 schedule 时明确告知自动跟进未启用并可从面板查阅。DSH 从未安装反重力也可用此流程。生效的 DSH 事件回执无需安排 timer。
- **唯一渠道。** 跟进模式按单持久化。短时中断只影响新派单的能力判定，已登记的事件保留。显式切换或已确认无法投递时由 `switch_channel()` 推进代号，先阻止领取旧代、对账在途发送，再允许另一渠道取得该单。DSH 的 schedule 唤醒读取状态时同时核对当前渠道、派单 ID 和已有终态确认；事件已接管或同一终态已通知便结束。普通手工状态查询仍可读取完整结果。用户切回 timer 时收据说明何处安排检查。App 的显式切换沿用既有入口，不把 DSH 记录装进 sidecar。历史 timer 不自动升级，避免双通知。
- **只读面板。** DSH Host 投递不受 `capabilities.dispatch`、iframe 状态或开关影响。宽面板把渠道和状态放在当前派单详情与待派确认处；窄侧栏同处用可换行短标签，沿用带锚点的跟进说明。帮助浮层进入可视区域、支持触摸和键盘，用 Esc 关闭并返焦。只读时可看跟进方式、状态及问题文本，提交答复控件随原权限禁用，通过有权限的原会话完成答题。通知入口复用聊天中的插件触发器和 Monitor 现有派单定位，不新增阻塞式弹窗。

## 7. 测试与手工验收

| 层级 | 必测 |
| --- | --- |
| Python 单测与模块集成 | 完成、失败、启动失败、快速失败重试、主动取消与中断、运行中原生问题、完成后文本问题、已回答或过期的问题、关闭后合法重开；无绑定、重复派单、父子继承、相同 ID 不同 scope、事务回滚、重复领取/确认、租约过期、批次排序/大小/合并、积压保留和墓碑清理；单测跨 Python 进程用同一 SQLite，模拟旧 schema 和双宿主。 |
| Host 和协议测试 | 模拟 `exec.agent`、注销、断线、冷恢复、已删除会话、忙碌、草稿、已排用户消息、恶意或冲突 conversation ID、伪造调用元数据、nonce 重放和跨 profile。验两个 Host 实例竞领，以及在写 inbox 前后、flush 前后、聊天可见后但 Python ACK 前强制退出并恢复，每条最终最多出现一次。缺 SDK 或不支持的 DSH 版本应回退，验证 MCP 工具、面板与旧 App sidecar 仍可用。 |
| 真实集成 | Windows DSH desktop 用测试 profile 启动，仅使用包内 MCP 与 dashboard，关闭 App sidecar 并确保验证环境没有依赖其配置。从会话 A 发真实短任务，分别以已安装的 `claude`、`agy` 成功跑完各一单；另让其中一个受控失败并核对账本实际为 `failed`。提交后关闭面板、不续聊、也不排 timer，使用另一会话 B 验证未收到 A 的通知。核对 A 的实际通知文本、派单 ID、执行器、时间及宿主持久记录。P5b 再跑一条可重现的真实待答任务（原生问题或经检测的文本问题），在原对话或面板回答，确认子单沿用目标。Fixture 可先覆盖两类执行器，但发布时记录真实执行器版本与结果；某执行器不可用应记录缺项。 |

手工验收按以下顺序执行，并记录 DSH、Monitor 构建号与 profile。

1. 在原对话发派单，待选时打开执行器选择弹窗，确认回执渠道并选择执行器。关闭面板并切换对话，完成后回到原对话查看记录；在只读面板重复，验证只读与面板关闭都不影响 Host 通知。
2. 横跨 Host 停止、任务完成、Host 重启跑一次；再模拟消息已入会话但 ACK 丢失，确认重启后只显示一条。P5b 同时启动多单，验证同一会话合并、不同会话分别投递；一个问题在发送前被回答时应不再提示。
3. 让原对话 Agent 正在跑、等待审批及用户正在输入时各完成一单；确认无中断、焦点和草稿保持，已有用户消息先处理。展开通知或查看详情，核对派单定位和问题回复入口，权限不足时仍能读文本。
4. 禁用 Host 投递能力后派新单，确认回执准确解释 timer 路径。按 DSH 一次性 schedule 跟进并验证结单不重报。在 App 会话单独回归 sidecar、timer 钩子和模式切换；共用账本时确保两个宿主各收自己的通知。
5. 实际操作 **约 1100 px 宽面板和约 360 px 窄侧栏 × 简体中文和英文**。分别打开待派弹窗、读回执、打开和关闭跟进说明、查看完成及失败、操作 P5b 提问入口并切只读。确认文字可读、控件在可视区且能点击，键盘焦点与触摸路径正常。若修改响应式规则，另测 **779 / 780 / 781 px** 和每个改动断点两侧 1 px。

## 8. 分期、风险和回滚

| 阶段 | 范围和上线门槛 | 回滚 |
| --- | --- | --- |
| **P5a · 完成与失败** | 首先用当前 DSH 桌面原型证实工具身份元数据、稳定 ID 持久入队、恢复后的可见文本和草稿行为。之后实现私有接口、单事件投递、回执/状态、回退、真实 claude/agy 验收。先按 profile 启用，能力门槛未满足时返回 timer。 | 停止新单事件绑定，保留消费者排空已承诺通知。需要立即停投时让未投事件保留并暂停，对账所有 `sending/uncertain` 批次后才逐单转 timer。恢复原 stdio 注册项，不删除账本、绑定、租约历史或已确认记录。 |
| **P5b · 等待回答与合并** | 打开问题事件、状态复核、同会话限量合并与积压摘要；验活动问题、完成后问题、已答抑制、审批和用户草稿。 `supported_kinds` 向 Host 与回执声明阶段能力。 | 关闭新问题和合并，完成已封存批次的对账；未封存完成/失败按 P5a 继续处理，问题事件可暂停并在重新启用后复核。Question 表和既有答题流程正常运作。 |

主要风险是 DSH 版本差异、Host 写入与 Python ACK 之间的崩溃窗口、共享账本跨 profile、以及插件触发额外一轮 Agent 的成本和顺序。对应控制是版本能力门槛、按稳定 ID 查原会话日志、签名的 profile 与账本绑定、同会话队列和限速。发布包混用前做兼容读取及迁移回归，先排空或暂停新增渠道，再回退 Host 与 Python 协议；实施时不得用整库回滚覆盖新增派单。本文仅交付设计，本机安装包源码核对不等于运行验收。
