# 架构总览

Relic 是单进程、多角色、多平台的记忆体（Engram）与 AI 直回双模式运行时。每个角色在「炼化原话（`corpus`，默认）」与「AI 直回（`ai`）」之间二选一：炼化原话角色的所有在线回复严格来自历史语料库中本人真正说过的话，不自由生成台词；AI 直回角色直接通过已接入的 ACP Harness 或 OpenAI 兼容模型按人格自由回复，并可选显式开启 Agent 工具权限。

## 分层与依赖方向

代码位于 `relic/`，按 8 个逻辑层（9 个子包，其中 `web` 与 `cli` 共属接口与装配层）组织，入口分别在 `relic/cli/main.py` 与 `relic/web/app_factory.py`：

- `relic/domain`：零外部依赖的核心实体（`relic/domain/models.py`）、平台无关事件（`relic/domain/events.py`）、配置 Schema（`relic/domain/settings.py`）、统一推理契约（`relic/domain/inference.py`、`relic/domain/harness.py`）、Trace 模型（`relic/domain/trace.py`）与扩展协议（`relic/domain/ports.py`）。不得 import 其他任何层。
- `relic/storage`：三类 SQLite 仓库与显式迁移框架（`relic/storage/migrations.py`）。当前实现中 `corpus_repo.py` 复用 `relic/pipeline/ingestion/text_utils.py` 做分词、`registry_repo.py` 延迟导入 `relic/platforms/registry.py` 做配置校验；除此之外不引入向上的运行时或 Web 依赖。
- `relic/providers`：统一推理路由网关（`relic/providers/gateway.py`）、OpenAI 兼容 HTTP 客户端（`relic/providers/openai_compat.py`）、通用标准 ACP（Agent Client Protocol）客户端与多实例持久会话池（`relic/providers/acp_client.py`、`relic/providers/acp_pool.py`，默认关闭，经控制台或环境变量配置，默认在隔离临时空目录运行并协议层拒绝未授权工具权限请求；仅当 AI 直回角色显式开启工具权限时按单次 `allow_once` 审批并在独立临时目录或指定工作目录运行）、共享额度熔断器（`relic/providers/quota.py`）与本地图片/表情包安全处理及进程内 300 秒视觉描述缓存（`relic/providers/media.py`）。
- `relic/platforms`：多平台驱动与注册表（`relic/platforms/registry.py`），将具体 IM 协议归一为 `IncomingEvent` 并承接出站 `PlatformSender`，禁止反向依赖 `relic/runtime`、`relic/pipeline` 或 `relic/web`。
- `relic/pipeline`：离线语料解析/画像（`relic/pipeline/ingestion/`）、可插拔本地/混合召回库（`relic/pipeline/retrieval/service.py`）、全量语料「只挑不写」在线决策编排（`relic/pipeline/decision/coordinator.py`、`relic/pipeline/decision/selector.py`、`relic/pipeline/decision/verifier.py`）与 AI 直回自由回复生成（`relic/pipeline/decision/direct_ai.py`）。
- `relic/observability`：上下文日志（`relic/observability/logger.py`）、线程安全 SSE 实时总线（`relic/observability/bus.py`）与四阶段追踪构建器（`relic/observability/tracer.py`）。
- `relic/runtime`：平台无关的角色引擎（`relic/runtime/bot_engine.py`）、单会话到达序状态机（`relic/runtime/room_state.py`）与多角色生命周期管理器（`relic/runtime/manager.py`）。
- `relic/web` 与 `relic/cli`：最外层装配与接口层，通过 `WebContext`（`relic/web/deps.py`）与 `BotManager` 驱动下层。

## 四层防串号与数据隔离

单进程同时托管多个角色与多种 IM 平台，串号或跨角色污染的代价不可逆，因此隔离由四道防线共同守卫：

1. **角色独立数据目录**：每个角色独占 `data/<bot_id>/`，内含各自的 `panel.db`、`state.db`、`persona_memory.md` 与 `stickers/`，目录与敏感文件以 `0o700` / `0o600` 权限落盘。
2. **平台永久锁定与账号显式解绑**：`data/registry.db`（`relic/storage/registry_repo.py`）通过 `bot_accounts(bot_id, self_id, platform)` 与 `bot_platforms(bot_id, platform)` 在 `BEGIN IMMEDIATE` 事务中原子锁定绑定关系。删除角色不会释放这两张表中的历史绑定，防止删除后用同一 `bot_id` 改挂其他平台或串号复用旧目录；对存量角色执行显式账号解绑会清空 `bot_accounts` 与 `bots.self_id`（保留角色数据、规则与 `bot_platforms` 平台锁定），同步断开连接、开启全局保险并停止本机 NapCat 实例。
3. **事件级 `self_id` 过滤**：`BotEngine` 对标准 `IncomingEvent` 直接校验 `event.self_id == self.self_id`；对原始字典入站路径委托对应 `PlatformDriver.parse_raw_event` 按 `bound_self_id` 过滤，不匹配直接丢弃。
4. **跨会话复合主键**：`state.db` 中的 `messages` 与 `media` 均以 `(chat, mid)` 为复合主键（视觉描述缓存位于进程内 `relic/providers/media.py`，不落盘 `state.db`）；私聊 `chat_key` 强制带 `private:` 前缀，群聊 `chat_key` 禁止以 `private:` 开头，杜绝同数字群号与私聊账号碰撞。

## 已定边界与被否决方案

- **角色双模式边界（炼化原话默认禁止自由生成）**：`corpus` 模式角色的模型在线回复仅允许从去重短编号语料与表情包白名单挑句，经编号+原文双重核对与发前精确原话复核，模型或插件自由生成文本一律拦截（仅管理员在角色设置中显式填写的静态文案 `rate_limit_notice` 与被戳预定消息 `preset_text` 作为独立静态例外，不经模型生成）；仅角色显式配置为 `ai` 模式且经内置 `DirectAISelector` 生成时允许自由回复（仍受表情包白名单守卫，且若在发送前或连发气泡间切回 `corpus` 立即中止外发）。`ai` 模式可选开启 Harness 工具权限（默认关闭，仅审批单次 `allow_once`，观察试跑与默认沙盒强制禁用工具）。
- **未启用白名单的群聊与未授权私聊零落盘**：未在角色 `enabled_groups` 中的群聊消息既不写入 `state.db` 的 `messages`，也不写入 `event_logs` 或 `decision_traces`（仅允许更新 `rooms` 群名映射）；未获 `private_chat` 授权（且非已配置 `owner`）的私聊消息同样零落盘、零日志、零追踪。该隐私边界优先于可观测性完整性。
- **配置 origin 变更的凭据保护（拒绝而非静默沿用）**：修改角色或平台连接的 URL origin（含 Webhook `callback_url`）时，若调用方未显式提供新凭证或显式清除标记，`RegistryRepo` 会直接拒绝更新并抛出 `ValueError`，防止把旧 origin 的 token/secret 静默发往新主机。
- **无前端构建链**：控制台固定采用原生 ES Module 静态文件（`relic/web/static/`），不引入打包工具或外部 CDN，保持自托管单命令启动（`./start`）与严格 CSP。
- **不引入外部消息队列或独立数据库服务**：所有状态收敛到本地 SQLite（WAL 模式）与进程内 `asyncio` 调度，单机部署复杂度优先于多机水平扩展。
