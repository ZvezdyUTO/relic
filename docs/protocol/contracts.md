# 扩展与协议契约

本文维护 Relic 的对外接口与核心扩展协议契约。字段清单与类型签名以 `relic/domain/ports.py`、`relic/domain/events.py` 与对应路由代码为准，此处只规定必须遵守的语义、鉴权与失败契约。

## 平台驱动契约

协议定义在 `relic/domain/ports.py`（`PlatformDriver`、`PlatformConnection`、`PlatformSender`），注册入口在 `relic/platforms/registry.py`（`PlatformRegistry`）。

- **身份与事件归一**：`parse_raw_event` 将平台原始载荷归一为 `IncomingEvent`（`relic/domain/events.py`）。当 `bound_self_id` 非空且与事件 `self_id` 不一致，或 `sender_id` 等于自身账号时，必须返回 `None`。
- **房间键空间**：私聊 `chat_key` 固定为 `private:<sender_id>`；群聊 `chat_key` 禁止以 `private:` 开头。`generic_webhook` 在解析阶段校验 `_room_id_valid`；`onebot_v11` 解析器仅校验 `group_id` 非空（白名单配置层再校验 `QQ_ID_RE`）；新增驱动应在解析阶段直接完成群 ID 校验。
- **配置校验**：`validate_config(entry)` 在注册或更新角色时被 `RegistryRepo` 调用，非法 URL 或非法配置格式必须抛出 `ValueError`（`generic_webhook` 允许先保存空 `inbound_secret`，在入站阶段以 HTTP 403 拒绝）。
- **生命周期与身份绑定**：`create_runtime_transport` 返回 `(PlatformConnection, PlatformSender)`。主动连接型驱动（如 `onebot_v11`）在建连后调用 `verify_identity(self_id)` 触发永久账号绑定检查，冲突即中止；被动推流型驱动（`PassiveWebhookConnection`）建连时忽略该回调，改为在入站请求处理时执行解析、窗口、去重后再首次绑定/校验。
- **出站返回语义**：`PlatformSender.__call__` 发送单条气泡或表情包并返回平台消息 ID（平台未返回时生成合成 ID）。

## Generic Webhook 契约

实现位于 `relic/platforms/webhook/driver.py`、`relic/web/routers/platform_ops.py`、`relic/runtime/manager.py` 与 `relic/storage/registry_repo.py`。

- **入站端点**：`POST /api/platforms/webhook/{bot_id}/events`。该路径豁免控制台的 `Origin`、`X-Relic` 与 `X-Admin-Token` 门禁，但仍受 `Host` 校验与 `MAX_WEBHOOK_BYTES` 请求体上限保护。
- **鉴权与时间戳语义**：
  - 入站密钥存放在 `platform_config.inbound_secret`；未配置时返回 HTTP 403。
  - 验签支持 `X-Webhook-Signature`（`sha256=<hex>` 或纯 hex 的 HMAC-SHA256）或 `Authorization: Bearer <secret>`，一律使用 `hmac.compare_digest`。当两者同时存在时优先验证签名，**签名失败不会回退到 Bearer**（返回 401）。
  - 可选请求头 `X-Webhook-Timestamp`：格式非法返回 400，超出前后 300 秒窗口返回 403；携带该头时 HMAC 签名材料为 `timestamp + "." + raw_body`，未携带时为 `raw_body`。
- **并发、去重与事件丢弃语义**：
  - 入站处理在 `BotManager` 的 per-bot 锁内执行并校验 `config_rev`，与当前运行时不一致返回 409。
  - 若角色已绑定账号且事件携带了不同的非空 `self_id`，返回 403。
  - 事件时间戳超出过去 300 秒或未来 60 秒时返回 200 且 `accepted=false`。
  - 去重按角色以 `chat_key:message_id` 为键；首次账号绑定必须在完整解析、时间窗口校验与去重之后执行。
- **出站回调与 origin 保护**：若配置了 `callback_url`（须通过 `validate_http_url`），`WebhookSender` 以 HTTP POST 异步回调外发动作，可选携带 `platform_config.outbound_token`。修改 `callback_url` 的 origin 时，若未显式提供新 `outbound_token` 或显式清除标记（`clear_outbound_token` / `clear_access_token`），`RegistryRepo` 拒绝更新并抛出 `ValueError`。

## 可插拔管线端口契约

所有端口均声明为 `@runtime_checkable Protocol`（`relic/domain/ports.py`）：

- **`ChatLogParser`**：注册于 `ParserRegistry`（`relic/pipeline/ingestion/parsers.py`）。`can_parse` 判定匹配后，`parse` 返回标准 `ChatRecord` 列表，不得对输入文件产生副作用。
- **`RecallRoute`**：注册于 `RecallRouteRegistry`（`relic/pipeline/retrieval/routes.py`）。`recall(ctx)` 返回 `list[tuple[int, float]]`（`(corpus_id, score)`）；单路在 `route_timeout` 内超时或抛错会被隔离降级，但 `asyncio.CancelledError` 必须向外传播。
- **`PostReranker`**：挂载于 `RetrievalPipeline`（`relic/pipeline/retrieval/service.py`）。接收深拷贝候选列表；管线按返回的合法 `id` 从规范快照重建候选（忽略正文篡改、过滤未知 `id` 并去重，全被过滤时保留重排前 `hits`；超时/异常/非列表返回记入 `reranker_errors` 并降级）。
- **`RetrievalPlanner` / `ReplySelector` / `ReplyCritic`**：注入 `CharacterEngine`（`relic/pipeline/decision/coordinator.py`）。`ReplySelector` 只能产出已入库原话、已启用表情包或静默；`ReplyCritic` 只能按原序保留子集或拒绝，不得改写原话文本。

## Web API 与 SSE 契约

路由按领域拆分在 `relic/web/routers/`，统一由 `relic/web/app_factory.py` 装配并经 `relic/web/security.py` 拦截：

- **角色在线状态**：角色概览与详情的 `connected` 表示传输连接状态，`online` 用于展示角色是否在线。OneBot 每次建连或重连后，在通过账号校验的同一 WebSocket 上调用一次 `get_status` 获取初始状态。当前账号的有效心跳 `status.online` 优先于初始查询，旧连接的结果无效。只有明确的布尔值 `true` 才显示在线，状态未知时按离线展示，其他平台沿用连接状态。连接断开时角色一律显示离线。
- **事件分页**：`GET /api/bots/{bot_id}/events` 按事件 ID 降序返回 `events`。不传 `before_id` 时从最新匹配事件开始。查询更早的记录时，保留原筛选条件并传入上一页最后一条已展示事件的 ID（正的 64 位有符号整数），只返回 ID 严格小于该值的事件。
- **统一安全头**：正常响应与经 `HTTPException` 处理器返回的错误响应携带 `Cache-Control: no-store`、`Content-Security-Policy`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`（未捕获的 500 异常绕过该中间件注入）。
- **CSRF 与鉴权门禁**：所有请求校验 `Host == expected_host`；除 Webhook 入站端点外，所有 `POST`/`PUT`/`DELETE` 要求 `X-Relic: 1` 且若带 `Origin` 则须严格等于服务 origin；启用 `RELIC_ADMIN_TOKEN` 后所有 `/api/` 端点要求 `X-Admin-Token`（恒定时间比较）。
- **仅网页搜索**。ACP 实例可设置 `web_search_only=true`（默认关闭）。只有角色和当前轮都允许工具时才接受 `kind=search` 且 `rawInput.type=webSearch` 的工具调用通知，拒绝所有权限申请，包括单次授权。变更此项会重建该实例连接。调用通知可能晚于工具执行，部署时仍须在 Harness 内禁用其他工具并独立隔离工作环境。
- **ACP 会话通知**。初始化时通过 `clientCapabilities.session.notices` 声明支持结构化通知。支持该能力的 Harness 可用 `notice` 单独发送启动警告，插话判断和回复正文只收集 `agent_message_chunk` 的文本。
- **原生 ACP 会话续接**。分群设置 `model_fallback="none"` 限定所选 ACP 实例，省略时仍走默认降级链。AI 直回可再设 `model_session="resume"`，正式回复只允许用持久实例原生恢复已绑定会话，工具必须关闭。管理员在角色的 `acp_sessions.json` 中按实例、角色、群聊写入原生 ID，例如 `{"local:cat:12345":{"pinned":true,"acp_session_id":"existing-session-id"}}`。同一实例内每群独占一个 ID。修改绑定后关闭相应活跃会话再生效。自动缓存写入或回收不会覆盖固定 ID。沙盒、观察试跑与主动判断不读取正式绑定。
- **角色称呼**。注册或更新角色时可在 `platform_config.mention_aliases` 传入至多 32 个别名，每个为不超过 40 字的非空单行文本。省略保留，空数组清除。去掉链接后的消息正文包含任一称呼即视为叫名，忽略大小写。别名不改变角色名和管理指令。
- **ACP Harness 接入权限**：`/api/harness` 与 `/api/models/*` 遵循控制台鉴权。拥有配置或测试权限的用户可以指定服务器执行的 ACP 命令和参数，部署时应限制控制台访问并设置 `RELIC_ADMIN_TOKEN`。临时空目录只隔离工作目录，进程仍继承服务账号权限。启动参数会在配置页回显，凭据应交由 Harness 自身管理。
- **覆盖、探测与目录发现**：`POST /api/harness` 原子替换数据目录内权限为 `0600` 的 `harness_config.json`（v2 多实例与路由槽位格式；旧 v1 文件读取时安全禁用以防按私有 CLI 参数执行）并立即热更新 `AcpHarnessPool`。提交修订号 `rev` 时，旧版本写入返回 409。可选的 `defaults` 以已配置的实例 ID 为键，记忆该实例的判断和选句模型及推理强度。全局当前值仍从对应路由读取。提交 `reset_to_env=true` 删除覆盖文件。`POST /api/harness/test` 使用草稿或已保存条目进行独立探测，不修改配置、持久会话或熔断状态；`POST /api/models/harnesses/{harness_id}/refresh` 与 `/efforts` 经标准 ACP `configOptions` 按需刷新模型与推理强度目录；`POST /api/models/api-models` 沿用与 `/api/api-config/test` 相同的 origin 凭据校验规则。
- **分群模型覆盖**。模型状态的 `rooms` 仅列出各角色已启用的群聊。向 `POST /api/models/room` 提交角色 `bot_id`、群标识 `chat_key`、角色修订号 `rev`、全局配置修订号 `config_rev` 和完整的 `override`。非空覆盖需要已启用的 `model_backend`，新增的 `gate_model_id` 和 `model_id` 必须来自该实例的模型目录。判断与选句分别使用 `gate_model_effort` 和 `model_effort`，各自按模型目录选择推理强度。控制台更换模型时只清除对应强度。空对象清除模型覆盖，保留其他群规则。角色或全局配置版本过期时返回 409。控制台在实际切换 Harness 前确认，包括恢复默认和切换全局实例影响到的跟随群。
- **路由、会话控制与全局模型 SSE**：`GET /api/models/state`（兼容 `GET /api/harness`）返回所有已启用 Harness 健康态、路由链熔断状态与持久会话实时列表；`GET /api/models/stream` 通过 `ModelMonitorBus` 推送首帧 `snapshot`、增量状态事件（Harness 联机、会话动作态、熔断变更）与周期 `heartbeat`。熔断按额度池全局共享，可经 `POST /api/models/quota/reset` 手动解除；单会话支持经 `POST /api/models/sessions/cancel`（发 `session/cancel` 中断当前轮）与 `/close`（回收句柄）精细控制。
- **NapCat 登录状态与同号保护**。OneBot 的平台状态接口用 `auto_login` 标记通过本机实例与绑定核验的自动登录配置，`can_login` 控制扫码与快速登录入口。仅在等待扫码阶段或未提供阶段的旧版 WebUI 允许展示二维码。已离线、已经扫码、初始化或重连时不使用上一次的二维码。其他角色已为该 QQ 配置自动登录时，控制台隐藏本角色离线登录入口，对刷新二维码、快速登录和重启网关返回 409。自动登录账号与本角色永久绑定不符时同样拒绝。
- **本机 NapCat 实例重启**：`POST /api/bots/{bot_id}/napcat/restart` 仅允许对本机回环地址的 `onebot_v11` 角色生效，在 `per-bot` 锁内先停止该角色的托管单元，再按完整的 `--user-data-dir` 参数清理旧进程。使用 systemd 用户管理器时，每个角色按角色 ID 与实例目录创建独立的临时服务，重启 Relic 不会停止它。托管失败时返回错误，避免将 QQ 重新挂在 Relic 服务下。无用户管理器的独立运行环境沿用直接启动。两种路径均仅向 QQ 传入白名单环境变量。返回的 `systemd_unit` 为服务名或空串，`started_pid` 表示启动进程，QQ 登录状态须另查平台状态。
- **乐观锁冲突**：角色设置更新接口校验 `rev`，版本不匹配时拒绝写入并返回 HTTP 409，调用方须重新拉取后重试。
- **角色回复模式**。新建角色通过 `POST /api/bots` 选择炼化原话（默认）或 AI 直回；新注册（含同 ID 删除后重建）一律写入所选模式并重置 `live_reply`、工具权限与工作目录。编辑连接不切换模式。控制台把模式、人格、Harness 工具权限与工作目录作为同一栏目草稿，通过角色设置接口一起保存；撤权或变更工作目录时立即取消并回收该角色的工具会话。切换为 `ai` 后暂停自动语料采集与自动卡片标注。导航、群聊调优和沙盒使用已保存的模式，实时任务与历史决策图按当轮固定的 `reply_mode` 与 Trace 判断。仅 AI 直回可启用工具，权限默认关闭且协议层仅审批单次 `allow_once`；留空工作目录为每个工具会话创建独立临时目录（不跨重启恢复），但不构成系统级沙箱。沙盒试聊（`POST /api/bots/{bot_id}/simulate`）校验可选 `expected_rev`（过期返回 409）且默认关闭工具，需请求显式传入 `allow_tools=true` 才在本轮启用。
- **原话复用规则**。通过 `POST /api/bots/{bot_id}/save` 提交完整设置。角色的 `reply_policy` 和单群的 `group_policies[chat]` 均支持整数 `text_cooldown_sec`（0–2592000 秒）和 `text_avoid_recent_count`（0–1000 条）。单群省略或传 `null` 继承角色值，私聊按角色值执行。时间为 0 时关闭两项文字限制，条数为 0 时只按时间判断。
- **自定义被戳反应**。角色设置顶层 `poke_policy` 定义全局默认配置，`group_policies[chat].poke_policy` 可按群单独覆盖（省略或 `null` 继承全局，私聊沿用全局）。配置包含开关 `enabled`、计数范围 `scope`（`per_user` / `per_room`）、无新戳自动重置秒数 `reset_sec`（0–604800）、超档策略 `overflow_mode`（`clamp` / `loop` / `silent`）与最多 20 档阶梯 `steps`（每档可同时配置 `preset_text` 0–200 字、`call_model` 与 `poke_back`）。其中 `preset_text` 与 `rate_limit_notice` 同属管理员显式静态文案例外（不经模型生成，纳入小时限流与机器人防互刷统计），`call_model` 仍严格遵循当前角色的纯原话（`corpus`）或 AI 直回（`ai`）边界。OneBot 驱动解析指向本账号的 `notice/notify/poke` 事件并通过 `send_poke`（不支持时回退 `group_poke`/`friend_poke`）戳回；Generic Webhook 驱动支持 `event_type="poke"` 入站与 `action="poke"` 出站回调。
- **角色连接与账号解绑**。创建角色或保存连接配置会自动建连（编辑已有角色时可携带 `expected_config_rev`，与服务端 `config_rev` 不一致返回 HTTP 409）。已移除 `POST /api/bots/{bot_id}/switch`，群聊回复通过角色设置中的 `live_reply` 和 `enabled_groups` 控制。存量角色可通过 `POST /api/bots/{bot_id}/unbind`（可选 `expected_self_id`，不一致返回 409；未绑定返回 400）显式解绑当前账号并保留全部角色数据与规则：操作在角色锁内不可中断地停止运行时、撤销活跃工具会话、强制开启全局保险并递增设置 `rev`、清空 `bot_accounts` 与 `bots.self_id`、置 `account_unbound=true`（服务重启不自动建连）且保留 `bot_platforms` 平台锁定；对本机 OneBot 实例同时清除 `webui.json` 中的 `autoLoginAccount` 并停止隔离 NapCat 进程（遇到非瞬态 systemd 服务拒绝时不绕过终止，不触碰远程网关）。重新建连使用幂等接口 `POST /api/bots/{bot_id}/connect` 或重新保存连接配置。
- **角色改名**：人物记忆页通过 `PUT /api/bots/{bot_id}/name` 提交新名称 `name` 和原名 `original`。原名不匹配返回 HTTP 409。成功后更新运行中的点名识别，不重连平台，不修改账号、凭据或规则草稿。
- **人物记忆编辑**：`PUT /api/bots/{bot_id}/persona-memory` 新建或编辑当前角色的结构化画像。请求须同时提供五项编辑内容和读取时的完整画像 `original`，首次新建也要提供原始空画像。数据库写事务内对比全部原始字段，防止同秒更新被覆盖。原始画像已变更或该角色正在提炼时返回 HTTP 409，客户端应保留草稿。手工编辑保留上次提炼的来源信息，不修改语料和角色设置版本。
- **SSE 实时流**：`/api/bots/{bot_id}/stream` 通过 `BotLiveBus` 推送 JSON 事件帧与周期心跳。订阅队列满时丢弃最旧事件（有损实时通知）。运行时停止与重启复用已有 `BotLiveBus`，不关闭旧连接；删除角色调用 `obs_hub.remove()` 投递 `None` 哨兵关闭订阅；`stop_all()` 当前不显式关闭所有 bus。
- **待打包与批次事件**。SSE 的 `pending` 帧携带顶层 `pending_rooms` 全量快照，客户端收到后整体替换，按 `trigger_at` 的 Unix 秒时间戳倒计时，重连后以 `snapshot.runtime` 为准。每条 `received` 表示一次收件，普通消息的 `detail.batch_count` 只代表入队时的序号。每个 `batch` 表示一轮打包，`detail.count` 记录本包总数。存在 Trace 时可按 `trace_id` 关联，`active_workers[].batch`、`stage` 帧中的 `batch` 和 `stages.batch` 使用同一份批次信息。前置策略拦截已取出的定时包时，`skipped=true` 并附带原因，可能没有 Trace。实际发送以 `sent` 事件及投递回执为准。
- **进度与完成记录**：`stage`、`stage_clear` 的 `trace_id` 和阶段数据位于帧顶层。按角色与追踪编号更新活动任务，重连时以 `snapshot` 的 `runtime.active_workers` 为准。`stage_clear` 仅表示任务退出活动列表，可能早于终态写入。收到 `trace` 或事件通知后，通过该角色的 `/traces/{trace_id}` 读取完整记录，不能从清除事件推断发送成功。
- **控制台媒体**：活动任务可携带触发者与消息编号。事件与追踪详情通过角色库内的会话和消息编号判断是否有图片，摘要截断不影响识别。仅 OneBot 角色可通过控制台鉴权接口按需获取头像与消息图片。用户头像查询只向 QQ 头像服务提供数字账号。群头像查询仅允许当前角色已知的数字群号，未保存且未同步的群不可查询。消息预览只读取指定会话、消息和附件序号对应的已存引用，失效时可向当前连接重新查询同一消息。下载遵循平台媒体来源限制，响应为静态 JPEG 预览，原始链接和凭据不返回浏览器。
- **可选进度信号**：活动任务的 `progress` 与完成记录的 `stages.progress` 都按时间顺序排列，`at_ms` 是从本轮起点算起的毫秒数。模型每次尝试独立计数。只有接入端实际报告输出时才有首段时间与流式字数，历史记录可能没有进度数据。
