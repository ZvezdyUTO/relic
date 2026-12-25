# 决策管线与可观测性

决策管线（`relic/pipeline/`）将离线语料整理为可检索记忆体，在线按「规划 → 混合召回 → 选句与只删不改审稿」三阶段产出纯原话回复；可观测性层（`relic/observability/` 与 `relic/storage/observability_repo.py`）记录全链路事件与回放图。

入口：`relic/pipeline/decision/coordinator.py`、`relic/pipeline/retrieval/service.py`、`relic/pipeline/ingestion/`、`relic/observability/bus.py`、`relic/observability/tracer.py`。

## 离线语料与人物记忆

- **解析与双模式抽取**：`ParserRegistry`（`relic/pipeline/ingestion/parsers.py`）支持多格式聊天导出并允许注册自定义 `ChatLogParser`。抽取阶段自动区分多人对话对（`pairs`）与单人纯原话（`solo`），入库时原子写入 `corpus` 与倒排表 `corpus_terms`；短间隔连发图谱（`burst_map`）在查询阶段按时间戳动态推导并缓存（`relic/storage/corpus_repo.py`），不作为独立表在导入时落盘。
- **人物记忆提炼**：`relic/pipeline/ingestion/persona_builder.py` 分层均匀抽样原话做 Map-Reduce 归纳，写入 `panel.db` 的 `persona_memory` 表，并以 `0600` 权限原子替换镜像至 `data/<bot_id>/persona_memory.md`。

## 在线三阶段决策与纯原话不变量

1. **Stage 1 · 规划（`RetrievalPlanner`）**：`HydeRetrievalPlanner`（`relic/pipeline/decision/planner.py`）在接触候选原话前，基于最近上下文、引用消息、视觉标签与人物记忆产出意图、情绪、口语化假设检索句与动作桶。
2. **Stage 2 · 多路召回、MMR 与安全重排（`RetrievalPipeline`）**：
   - `RecallRouteRegistry` 并发执行所有已注册 `RecallRoute`，单路超时或异常隔离记录在 `route_errors`，不拖垮整轮召回；`asyncio.CancelledError` 必须向上传播。
   - 当 `hyde` 路有命中时，`raw` 路权重自动降权（反之升权），经 RRF 融合、本地质量乘子、跨会话 3 小时硬冷却（`COOLDOWN_SECONDS`）与分层贪心 MMR 选出多样候选。
   - **PostReranker 规范快照护栏**：在执行所有 reranker 之前，`RetrievalPipeline` 一次性构建候选的 `copy.deepcopy` 规范快照（`canonical`）。每个 reranker 返回后仅提取合法 `id` 并从 `canonical` 重建候选：忽略对正文的修改、过滤未知 `id`、去除重复 `id`，保留合法子集及顺序；若返回结果全部被过滤，则保留该 reranker 之前的 `hits`；超时、异常或非列表返回记入 `reranker_errors` 并降级跳过。由于 `canonical` 在多 reranker 循环外创建，后续 reranker 仍可重选前一个 reranker 过滤掉的原始合法候选。
3. **Stage 3 · 纯原话选句与只删不改审稿（`ReplySelector` + `ReplyCritic`）**：
   - **纯原话多层复核**：除 `ToolCallingSelector`（`relic/pipeline/decision/selector.py`）仅暴露 `reply_with_corpus(ids)`、`send_sticker(id)` 与 `stay_silent()` 外，`DecisionCoordinator`（`relic/pipeline/decision/coordinator.py`）会复核候选正文，`BotEngine`（`relic/runtime/bot_engine.py`）在发送前还会对数据库原话做精确校验、并发预留与冷却复查。
   - **Direct 与 Proactive 差异**：
     - `direct` 轮次只要存在可用回复或表情包工具，`reply_tools()` 不提供 `stay_silent`（仅当候选不足且无可用表情包时才提供 `stay_silent`）；但模型 API 失败、工具参数非法、冷却或运行时策略仍可能导致静默。
     - `DeletionOnlyCritic`（`relic/pipeline/decision/critic.py`）只允许按原顺序保留子集，禁止改写原话：`proactive` 轮次最低保留条数为配置的 `min_bubbles`（`reject` 或删后不足则整轮静默）；`direct` 轮次最低保留 1 条，且当 Critic 明确 `reject` 或返回非法删改时，只要草稿有效就兜底保留首句而非整轮静默。
   - 模型不调用工具或返回自由文本时按失败/静默处理并记录诊断信息，必要时兼容不支持 `tool_choice="required"` 的后端做受控回退。

## 可观测性、批量落盘与隐私边界

- **写入与读一致性**：`ObservabilityRepo`（`relic/storage/observability_repo.py`）在文件库模式下使用有界缓冲队列（`MAX_WRITE_BUFFER`）与后台守护线程批量提交；查询前自动 `flush()` 保证读侧看到最新已入队记录。极端背压下优先丢弃最旧的普通事件/指标，尽量保留 `decision_traces`。内存库模式直接同步写入。
- **SSE 实时总线**：`BotLiveBus`（`relic/observability/bus.py`）支持从工作线程通过 `call_soon_threadsafe` 投递事件，订阅队列满时丢弃最旧事件（有损实时流，不可替代持久化查询）。`pending_rooms` 通过递增 `seq` 防止旧任务清理误删新任务的待发状态。
- **观察模式试跑隔离**：`live_reply=False` 时默认零模型消耗；开启 `dry_run_in_observe=True` 后执行完整规划、召回、选句与审稿并落盘 `decision_traces`（`mode="observe_dry_run"`、`outcome="dry_run"`）。其隔离边界是：**绝不外发消息、不写入发送气泡/回复轮次账本、不写入 `corpus_usage` 冷却表、不标记触发消息已回复**；但仍可能按常规入站流程记录消息历史、在 `rate_events` 中记录 `mention` 事件以及执行自动语料采集。
- **非白名单群隐私边界**：未开启白名单的群聊在进入记录前即被拦截，不产生 `messages`、`event_logs`、`decision_traces` 或 SSE 广播。
