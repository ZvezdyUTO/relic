<p align="center">
  <img src="https://static.wikia.nocookie.net/cyberpunk/images/b/b3/Arasaka_Tower_Database_CP2077.png" alt="Arasaka Tower — Night City" width="100%" />
</p>

<h1 align="center">RELIC v3.0</h1>

<p align="center">
  <strong>“守护你的灵魂。” — 荒坂「Relic」生物芯片计划</strong><br />
  <em>"A thing of beauty — I know — will never fade away."</em>
</p>

<p align="center">
  自托管、多平台解耦、单进程多角色的纯原话记忆体（Engram）运行时与全链路 Trace 控制台<br />
  基于 <strong>FastAPI · asyncio · PlatformRegistry (OneBot v11 / Generic Webhook) · OpenAI 兼容大模型</strong>
</p>

---

> *“他们说，人死了就什么都不剩了。荒坂说，只要把神经突触扫进芯片，你就能在神舆里永生——哪怕只剩下一段被反复回放的意识印迹。”*
>
> *“醒醒，武士。我们还有群聊要接。”*

在夜之城，**Relic** 是一块用来承载人类数字化意识（**Engram / 记忆体**）的实验性生物芯片；在你的本地服务器上，**Relic** 将真实历史聊天记录导入本地数据库，提炼出人格画像与语义索引，并在多平台会话中**严格只使用本人真正说过的话**进行 2～5 句自然连发，同时将每一次收发消息与四阶段模型推理完整记录为可回放的 **Decision Trace**。

拒绝自由编造，拒绝塑料角色扮演。每一次回应，都来自本人真实留下的原话。

---

## 核心架构（v3.0 模块化分层）

### 1. 多平台解耦与单进程多角色架构

Relic v3.0 采用清晰的 8 层模块化包结构（`relic/`），将**消息平台协议**、**版本化存储**、**可插拔算法管线**与**全链路可观测性**彻底解耦：

<p align="center">
  <img src="assets/architecture.svg" alt="Relic v3.0 多平台解耦与单进程多角色架构" width="100%" />
</p>

- **包分层结构**
  - `relic.domain`：零外部依赖的强类型领域实体、平台无关事件 `IncomingEvent`、版本化配置 Schema 与扩展协议（`PlatformDriver`、`ChatLogParser`、`RecallRoute`、`PostReranker`、`RetrievalPlanner`、`ReplySelector`、`ReplyCritic`）。
  - `relic.platforms`：`PlatformRegistry` 多平台驱动注册表。内置 **`onebot_v11`**（NapCat 正向 WS + HTTP 回退 + WebUI 扫码/快登 + 跨群边界校验回溯 + SSRF 安全媒体下载）与 **`generic_webhook`**（HMAC-SHA256 / Bearer 鉴权入站 + HTTP 异步回调出站），未来接入 Telegram / Discord 等平台只需新增一个 `PlatformDriver`。
  - `relic.storage`：基于 `schema_migrations` 显式版本迁移机制的职责分离存储层（`RegistryRepo`、`SettingsRepo`、`CorpusRepo`、`PersonaRepo`、`ChatStateRepo`、`ObservabilityRepo`），支持无版本号旧库自动无损平滑升级并拒绝降级。
  - `relic.pipeline`：可插拔的离线语料解析（`ParserRegistry`）、多路混合召回（`RecallRouteRegistry` + `PostReranker`）与三阶段在线决策编排器（`DecisionCoordinator`）。
  - `relic.observability`：上下文感知结构化日志、SSE 实时事件总线 `ObservabilityHub` 与四阶段追踪构建器 `TurnTraceBuilder`。
  - `relic.runtime`：完全脱离具体 IM 协议的 `BotEngine`、`RoomState` 到达序状态机与 `BotManager`（`per-bot asyncio.Lock` + `epoch` 代际守卫 + 发送记账原子保护）。
  - `relic.web`：按领域拆分的模块化 FastAPI 路由与原生 ES Module 控制台（无构建依赖，严格遵守 CSP）。

- **四层防串号与数据隔离**
  1. **角色独立目录**：每个角色独占 `data/<bot_id>/`（`panel.db`、`state.db`、`persona_memory.md`、`stickers/`）。
  2. **平台与账号原子绑定**：`registry.db` 的 `bot_accounts(bot_id, self_id, platform)` 在 `BEGIN IMMEDIATE` 事务中锁定角色与平台/账号的一一映射，删除重建亦不可跨平台或串号复用。
  3. **事件级 `self_id` 强制过滤**：任何平台驱动与 `BotEngine` 均强制校验 `event.self_id == bound_self_id`。
  4. **`(chat, mid)` 跨会话复合主键**：消息历史、媒体缓存、视觉缓存均按角色与 `(chat, mid)` 复合隔离。

---

### 2. 可插拔纯原话算法与全链路 Trace 管线

<p align="center">
  <img src="assets/pipeline.svg" alt="Relic v3.0 可插拔纯原话算法与全链路 Trace 管线" width="100%" />
</p>

1. **离线语料索引与人物记忆提炼（`relic.pipeline.ingestion`）**
   - `ParserRegistry` 支持 `qq_txt`、`json`、`jsonl`、`csv`/`tsv`、`lines` 及自定义注册解析器；自动区分多人对话对（`pairs`）与单人纯原话（`solo`），构建倒排表 `corpus_terms` 与 25 秒原生连发图谱 `burst_map`。
   - 分层均匀抽样最多 480 条原话，Map-Reduce 归纳为结构化 `persona_memory` 并以 `0600` 原子替换镜像至 `persona_memory.md`。
2. **到达序状态机与上下文装配（`relic.runtime`）**
   - 维护单调 `arrival_seq`、`direct_seq`、`stop_seq` 与 `generation`，确保旧回溯绝不抢占新直连、叫停指令精准生效、单条气泡一旦进入网络发送即保证历史与冷却原子记账。
3. **Stage 1 · HyDE 意图与假设短句规划（`HydeRetrievalPlanner`）**
   - 在接触候选原话前结合最近 16 条对话、引用原话、视觉安全标签与人物记忆，输出 `reply_intent`、`mood`、2～4 条口语化 `queries` 与 12 类 `response_act` 动作桶。
4. **Stage 2 · 五路可插拔召回与 200 候选分层 MMR（`RetrievalPipeline`）**
   - `RecallRouteRegistry` 并发执行 HyDE 词项路（`1.0`）、语义向量路（`0.90`）、动作桶路（`0.85`）、原句引用路（`0.35`/`1.0`）、条件探索路（`0.10`）及任意扩展召回路，经 RRF（`k=60`）融合、本地质量乘子、跨会话 3 小时硬冷却过滤与分层贪心 MMR（`λ=0.68`）选出最多 200 条多样候选，并提供安全校验的 `PostReranker` 重排钩子（禁止注入库外文本或绕过冷却）。
5. **Stage 3 · 纯原话 Function Calling 与只删不改审稿（`ToolCallingSelector` + `DeletionOnlyCritic`）**
   - 严格只接受 `reply_with_corpus(ids)`（2～5 条不重复原话）、可选 `send_sticker(id)` 或 `stay_silent()`，自由文本一律丢弃；随后由 `DeletionOnlyCritic` 在最近 8 条上下文中剔除突兀引入外部人名/事件的句子，不足 2 句则整轮静默。
6. **全链路可观测性与实时 SSE 追踪面板（`relic.observability`）**
   - **实时消息与事件流（`event_logs`）**：仅对已启用白名单的会话记录每条入站消息、发送者、引用与最终调度去向（未开启白名单的群零消息/零日志落盘，保护隐私）。
   - **全阶段决策回放（`decision_traces`）**：按 `trace_id` 完整记录上下文、Stage 1 规划、Stage 2 各路命中分布与 Top 候选、Stage 3 工具调用与 Critic 删句前后对比、Stage 4 实发回执与各阶段耗时。
   - **回复策略与用量**。在「白名单 & 规则」横向切换群聊，单独设置启用状态、回复方式与小时限流。灰色数字沿用「角色默认」中的设置。通过「管理群聊」搜索、添加或同步群聊，切换群聊会保留草稿，点击「保存更改」统一生效。展开「近 1 小时用量」可查看滚动 60 分钟的角色与分群配额，以及按配置窗口统计的被 @ 次数、主动间隔和通过率。已发送回复的策略节点展示当轮快照，跳过原因直接显示在事件流中。
   - **事件流内的决策图**。在角色的「可观测性 · 实时追踪」中，点击已发送或部分发送的回复展开决策图，再点击同一行收起。一轮连发共用一张图。点击节点可查看耗时、候选原话、审稿删句、投递回执和异常。召回与融合耗时包含并行分支，虚线表示跳过或缺少记录。
   - **观察模式试跑追踪（`dry_run_in_observe`）**：默认观察模式零模型消耗；开启试跑开关后可在零外发、不污染冷却的前提下实时观察模型对群聊的真实决策 Trace。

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
