# AGENTS

Relic 是自托管的多平台纯原话记忆体（Engram）运行时与追踪控制台，采用 8 层模块化 Python 包结构：
`relic/domain`（零外部依赖核心模型与扩展协议）、`relic/storage`（三类版本化 SQLite 仓库）、`relic/providers`（OpenAI 兼容网关与媒体处理）、`relic/platforms`（可插拔 IM 平台驱动）、`relic/pipeline`（离线语料/画像、全量语料「只挑不写」在线决策与可插拔召回）、`relic/observability`（日志、SSE 总线与全链路 Trace）、`relic/runtime`（`BotEngine`、`RoomState`、`BotManager`）以及 `relic/web` + `relic/cli`（FastAPI 控制台与统一 CLI 入口）。

按任务加载需要的 skill：[docs](.agents/skills/relic-docs/SKILL.md)、[migration](.agents/skills/relic-migration/SKILL.md)、[platform](.agents/skills/relic-platform/SKILL.md)、[pipeline](.agents/skills/relic-pipeline/SKILL.md)、[troubleshooting](.agents/skills/relic-troubleshooting/SKILL.md)。
改平台驱动前读 [platforms AGENTS](relic/platforms/AGENTS.md)；改 Web 路由、安全中间件或静态前端前读 [web AGENTS](relic/web/AGENTS.md)。
改跨层机制、存储、并发或安全边界前，按需读 [架构总览](docs/architecture/overview.md)、[运行时与并发](docs/architecture/runtime-and-concurrency.md)、[决策管线与可观测性](docs/architecture/pipeline-and-observability.md)、[扩展与协议契约](docs/protocol/contracts.md)、[开发规范](docs/development/conventions.md)、[数据库与迁移](docs/development/database.md)、[验证与测试](docs/testing/verification.md)。

## 全仓约定

只写对全仓或跨层成立的规则；单模块专属规则放在对应目录 AGENTS 或 skill。

- 依赖单向收敛：`relic/domain` 零外部框架依赖且不反向 import 其他层；`relic/platforms` 不 import `relic/runtime`、`relic/pipeline` 或 `relic/web`。
- 纯原话硬边界不可破：默认炼化原话（`corpus`）模式的模型在线回复只能来自已入库原话（或显式启用的表情包），禁止自由生成或由插件篡改/注入库外文本（仅管理员显式配置的静态文案如 `rate_limit_notice` 与被戳预定消息 `preset_text` 例外）；仅角色显式切换为 AI 直回（`ai`）且经内置 `DirectAISelector` 生成时允许自由回复，中途切回 `corpus` 须在发前与气泡间立即阻断。
- 隐私与防串号隔离不可破：未启用白名单的群聊零消息/零日志落盘；入站事件须校验 `self_id`；角色平台永久锁定不可跨删建复用，历史账号绑定仅允许经显式解绑释放，删除角色不释放历史绑定。
- 存储迁移遵循显式版本与事务边界：多条 DDL 经 `exec_ddl_statements`、单条 DDL 可经 `db.execute` 在事务内执行，禁止 `executescript` 隐式提交，拒绝降级高版本库。
- 注释只解释代码看不出的理由、不变量与外部约束，不复述实现。
- 复杂度匹配当前需求与真实风险，不为缺少证据的假设引入额外持久状态、后台线程或恢复协议。
- 测试不得用固定 sleep 或执行速度判定并发顺序；异步竞态用 `asyncio.Event`、屏障或可控随机数，保证确定性通过。
- 每次完成本项目的修改后，运行相关检查，提交本次任务的改动并推送到当前分支的上游，然后核对远端提交；用户明确要求不提交或不推送时，按当次要求执行。
- 保留工作区里其他任务的改动，不把它们混入本次提交；推送失败时说明原因和本地提交状态。

## 文档同步

完成代码开发、修复或重构后、最终汇报前，读上面的 docs skill 做文档影响检查与同步；已读过则按其约定执行。
改了机制、契约、不变量或迁移规则，同一次提交更新受影响的事实源；只有工作流、触发条件或阅读入口变化才改 skill；`python3 scripts/check_docs.py` 与 `./start test` 必须通过。
skill 只引用 `docs/` 与自己的 `references/`，`docs/` 只引用 `docs/`（不得引用 skill）；skill 与 `docs/` 不写会过期的进度、临时版本号、人名或个人路径。
文档影响检查默认结论是不改：一次性任务过程与代码可推导清单不进 `docs/` 或 skill，判据见 docs skill「先判要不要写」。
