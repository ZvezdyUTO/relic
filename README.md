<p align="center">
  <img src="https://static.wikia.nocookie.net/cyberpunk/images/b/b3/Arasaka_Tower_Database_CP2077.png" alt="Arasaka Tower — Night City" width="100%" />
</p>

<h1 align="center">RELIC v3.0</h1>

<p align="center">
  <strong>“守护你的灵魂。” — 荒坂「Relic」生物芯片计划</strong><br />
  <em>"A thing of beauty — I know — will never fade away."</em>
</p>

---

> *“他们说，人死了就什么都不剩了。荒坂说，只要把神经突触扫进芯片，你就能在神舆里永生——哪怕只剩下一段被反复回放的意识印迹。”*
>
> 我知道有一种痛苦。。。远胜过死亡
>
> *“醒醒，武士。”*

在夜之城，**Relic** 是一块用来承载人类数字化意识（**Engram / 记忆体**）的实验性生物芯片；在你的本地服务器上，**Relic** 将真实历史聊天记录导入本地数据库，整理成去重短编号原话库与人物记忆档案，并在多平台会话中采用**全量语料「只挑不写」**架构——**严格只使用本人真正说过的话（及显式启用的表情包）**进行自然连发，同时将每一次收发消息与完整决策链路记录为可回放的 **Decision Trace**。

每一次回应，都来自本人真实留下的原话。

See? I am real...

---

## 核心架构（v3.0 模块化分层）

### 1. 多平台解耦与单进程多角色架构

Relic v3.0 采用清晰的 8 层模块化包结构（`relic/`），将**消息平台协议**、**版本化存储**、**可插拔算法管线**与**全链路可观测性**彻底解耦：

<p align="center">
  <img src="assets/architecture.svg" alt="Relic v3.0 多平台解耦与单进程多角色架构" width="100%" />
</p>

- **包分层结构**
  - `relic.domain`：零外部依赖的强类型领域实体、平台无关事件 `IncomingEvent`、版本化配置 Schema 与扩展协议（`PlatformDriver`、`ChatLogParser`、`RecallRoute`、`PostReranker`、`ReplySelector`）。
  - `relic.platforms`：`PlatformRegistry` 多平台驱动注册表。内置 **`onebot_v11`**（NapCat 正向 WS + HTTP 回退 + WebUI 扫码/快登 + 跨群边界校验回溯 + SSRF 安全媒体下载）与 **`generic_webhook`**（HMAC-SHA256 / Bearer 鉴权入站 + HTTP 异步回调出站），未来接入 Telegram / Discord 等平台只需新增一个 `PlatformDriver`。
  - `relic.providers`：热更新的 OpenAI 兼容模型网关（`OpenAICompatGateway`，内置六级降级路由与 30 分钟额度熔断）、可选的 **ACP Harness 实例池**（`AcpHarnessPool`，默认关闭，通过标准输入输出接入 ACP 进程，按群隔离持久会话）以及本地媒体/视觉缓存处理。
  - `relic.storage`：基于 `schema_migrations` 显式版本迁移机制的职责分离存储层（`RegistryRepo`、`SettingsRepo`、`CorpusRepo`、`PersonaRepo`、`ChatStateRepo`、`ObservabilityRepo`），支持无版本号旧库自动无损平滑升级并拒绝降级。
  - `relic.pipeline`：可插拔的离线语料解析（`ParserRegistry`）、本地/混合召回库（`RecallRouteRegistry` + `PostReranker`）与全量语料「只挑不写」在线决策管线（`DecisionCoordinator`、`CorpusCatalog`、`FullCorpusSelector`、`verifier`、`sampler`）。
  - `relic.observability`：上下文感知结构化日志、SSE 实时事件总线 `ObservabilityHub` 与全链路追踪构建器 `TurnTraceBuilder`。
  - `relic.runtime`：完全脱离具体 IM 协议的 `BotEngine`、`RoomState` 到达序状态机与 `BotManager`（`per-bot asyncio.Lock` + `epoch` 代际守卫 + `_reserve_lock` 发前占坑与原子记账）。
  - `relic.web`：按领域拆分的模块化 FastAPI 路由与原生 ES Module 控制台（无构建依赖，严格遵守 CSP）。

- **四层防串号与数据隔离**
  1. **角色独立目录**：每个角色独占 `data/<bot_id>/`（`panel.db`、`state.db`、`persona_memory.md`、`stickers/`）。
  2. **平台与账号原子绑定**：`registry.db` 的 `bot_accounts(bot_id, self_id, platform)` 在 `BEGIN IMMEDIATE` 事务中锁定角色与平台/账号的一一映射，删除重建亦不可跨平台或串号复用。
  3. **事件级 `self_id` 强制过滤**：任何平台驱动与 `BotEngine` 均强制校验 `event.self_id == bound_self_id`。
  4. **`(chat, mid)` 跨会话复合主键**：消息历史、媒体缓存、视觉缓存均按角色与 `(chat, mid)` 复合隔离。

---

### 2. 全量语料「只挑不写」决策与全链路 Trace 管线

<p align="center">
  <img src="assets/pipeline.svg" alt="Relic v3.0 全量语料只挑不写决策与全链路 Trace 管线" width="100%" />
</p>

1. **离线语料导入与人物记忆提炼（`relic.pipeline.ingestion`）**
   - `ParserRegistry` 支持 `qq_txt`、`json`、`jsonl`、`csv`/`tsv`、`lines` 及自定义注册解析器；自动区分多人对话对（`pairs`）与单人纯原话（`solo`），构建去重短编号原话库、词项倒排表 `corpus_terms` 与动态连发图谱 `burst_map`。
   - 分层均匀抽样最多 480 条原话，Map-Reduce 归纳为结构化 `persona_memory` 并以 `0600` 原子替换镜像至 `persona_memory.md`。
2. **到达序状态机与上下文装配（`relic.runtime`）**
   - `RoomState` 维护单调 `arrival_seq`、`direct_seq`、`stop_seq` 与 `generation`，确保旧回溯绝不抢占新直连、叫停指令精准生效；按会话装配最近对话窗口、引用链与图片/视觉标签。
3. **全量语料直喂与按群四维避重（`CorpusCatalog`、`prompting.py`）**
   - 不做在线词面预筛选，直接将去重后的全量原话按稳定短编号（`1..N`）与表情包白名单（`E1..EM`）拼入**静态系统前缀**（利于前缀缓存），当轮对话与本群避重列表置于**动态用户后缀**。
   - **按群独立四维避重**：① 对方刚说的原话；② 本群最近 30 条去重发出或 7 天内发过的文字；③ 本群最近 15 条去重发出或 2 天内发过的表情包；④ 本群并发在途尚未发完的原话与表情包。各群独立，互不阻断。
4. **全量挑梗、编号+原文双重核对与 6:3:1 抽签（`FullCorpusSelector`、`verifier.py`、`sampler.py`）**
   - 模型单次调用按名次产出 **3 个候选回复**（支持文字连发与最多 1 张表情包混发）。服务端执行「**编号用来找，原文用来对**」三态核对：编号匹配回填库内原句、编号错但原文唯一命中时认回原句、两者皆失配则丢弃并立即截断该候选后续句子，彻底杜绝幻觉拼接。
   - 命中四维避重的候选整条滤除，剩余完整候选按原始名次权重 **`6:3:1`** 加权抽签（全灭时启用最长无避重开头前缀抢救）；同时保留其余合法候选作为发前并发冲突的备选队列。
5. **六级降级链与可选 ACP Harness 接入（`OpenAICompatGateway`、`AcpHarnessPool`）**
   - 当主模型超时、异常、返回零有效候选、试图调用工具或触发额度熔断时，自动按顺序降级：**① 常规主模型（`primary`）→ ② 快速模型（`fast`）→ ③ 备用模型（`backup`）→ ④ Relay 兼容接口（`relay`）→ ⑤ 本地字词匹配（`local_match`）→ ⑥ 随机原句（`random_original`，仅 `direct`）**，并内置按额度池隔离的 30 分钟熔断器。
   - 在「模型与接入」的「全局默认」中配置 ACP 进程，测试连接，再分别选择「判断是否回复」和「选择回复」的模型。测试只启动临时进程。需要兼容接口时展开「API 接入」。控制台只展示已配置的实例，不扫描系统进程。
   - 看板按角色筛选已启用的群聊。一个群共用一个 Harness，两路模型可以分别固定，未改的那一路跟随该实例的默认值。切换实例时先核对角色、群名和两路模型，确认后才生效。在 Harness 下拉菜单中选「恢复默认」可一次清除本群三项覆盖。实际实例不变时，恢复默认和单独选模型都会立即生效。
   - ACP 默认关闭。控制台保存的配置优先于 `RELIC_ACP_*`，包括显式关闭。只向可信管理员开放控制台，测试和推理都会以服务账号的权限运行指定命令。
6. **发前占坑、拟人混合连发与全链路可观测性（`relic.runtime`、`relic.observability`）**
   - 外发前在 `_reserve_lock` 下再次核对 `panel.db` 精确原话与表情包白名单，并完成并发冲突占坑或自动切换备选候选；按字数拟人打字停顿逐条发送文字与表情包，被叫停或抢占即刻终止后续气泡。
   - 控制台首次打开时跟随系统深浅色，可在侧栏底部切换外观，选择保存在当前浏览器。
   - **实时消息与事件流（`event_logs`）**：仅对已启用白名单的会话记录入站与调度去向（未开启白名单的群零消息/零日志落盘，保护隐私）。
   - **全链路决策图（`decision_traces`）**：按 `trace_id` 完整记录语料装配统计、六级尝试链、3 个候选的双重核对/避重/抽签明细、投递回执与各阶段耗时；在「实时追踪」中点击已发送回复即可展开交互式决策图。
   - **回复策略与用量**：在「群聊规则」横向切换群聊。蓝点表示允许回复，红点表示禁止回复。单群回复开关、参数和模型选择自动保存，输入框在按回车或移开焦点时提交。「全局设置」确认后立即统一所有群的对应参数，保留各群开关。可用「回退」撤销刚才的参数修改，单群回退也会自动保存。
   - 「私聊规则」管理私聊白名单。「跨群策略」管理发言时段、跨群限流、机器人防互刷和静默试跑。各栏目分别保存，切换栏目会暂存未提交的修改。
   - 在「人物记忆」改名、补充人设或编辑长期记忆。改名和长期记忆单独生效。「语料库」负责导入、管理批次和自动收集。
   - **全局保险** 开启后当前角色的群聊和私聊全部静默，解除前需要确认。保险不改变白名单，也不会提交其他草稿。在「实时追踪」查看近 1 小时用量，窄屏下从事件流右上角的概览打开。
   - **返回工作位置** 刷新会恢复当前标签页的角色和页面，并按角色记住选中的群或全局设置。新标签页可沿用浏览器保存的位置。未保存的草稿不会随刷新恢复。
   - **观察模式试跑追踪（`dry_run_in_observe`）**：默认观察模式零模型消耗；开启试跑开关后可在零外发、不污染避重的前提下实时观察模型对群聊的真实决策 Trace。

---

## 快速启动与常用命令

需要 Linux 或 macOS、Python 3.11+（`./start` 会自动初始化 `.venv` 并安装依赖）：

```bash
# 启动 Web 控制台与所有启用角色（默认监听 http://127.0.0.1:18785）
./start

# 无头/远程服务器启动
./start --no-open

# 运行全量模块化单元测试与并发/安全回归套件
./start test

# 显式执行本地 SQLite Schema 与配置版本迁移检查
./start migrate

# 命令行全量导入大体积聊天记录
./start import <bot_id> /path/to/chat.jsonl --speaker "qq:12345678"

# 提炼/刷新角色人物记忆档案
./start profile <bot_id> --samples 480
```
