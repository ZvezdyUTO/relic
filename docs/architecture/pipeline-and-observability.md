# 决策管线与可观测性

决策管线（`relic/pipeline/`）将离线语料整理为去重短编号原话库，在线按「全量语料装配与按群避重 → 全量挑梗与双重核对 → 6:3:1 加权抽签与六级降级」产出纯原话回复；可观测性层（`relic/observability/` 与 `relic/storage/observability_repo.py`）记录全链路事件与回放图。

入口：`relic/pipeline/decision/coordinator.py`、`relic/pipeline/decision/catalog.py`、`relic/pipeline/decision/prompting.py`、`relic/pipeline/decision/verifier.py`、`relic/pipeline/decision/sampler.py`、`relic/pipeline/decision/selector.py`、`relic/pipeline/retrieval/service.py`、`relic/pipeline/ingestion/`、`relic/observability/bus.py`、`relic/observability/tracer.py`。

## 离线语料与人物记忆

- **解析与双模式抽取**：`ParserRegistry`（`relic/pipeline/ingestion/parsers.py`）支持多格式聊天导出并允许注册自定义 `ChatLogParser`。抽取阶段自动区分多人对话对（`pairs`）与单人纯原话（`solo`），入库时原子写入 `corpus` 与倒排表 `corpus_terms`；短间隔连发图谱（`burst_map`）在查询阶段按时间戳动态推导并缓存（`relic/storage/corpus_repo.py`），不作为独立表在导入时落盘。
- **人物记忆提炼**：`relic/pipeline/ingestion/persona_builder.py` 分层均匀抽样原话做 Map-Reduce 归纳，写入 `panel.db` 的 `persona_memory` 表，并以 `0600` 权限原子替换镜像至 `data/<bot_id>/persona_memory.md`。

## 全量语料「只挑不写」在线决策与纯原话不变量

1. **全量语料装配与按群四维避重（`DecisionCoordinator.prepare_full_corpus`、`CorpusCatalog`）**：
   - 在线请求默认不做词面预筛选，直接从 `CorpusRepo.get_full_unique_replies()` 读取缓存的去重原话表，按稳定顺序编排为短编号 `1: 原句`（表情包白名单按 `asset_id` 稳定排序为 `E1: 内容说明`）；仅当语料超出硬字符预算或上游返回上下文超长错误时才触发确定性预算缩容。
   - **动静分离 Prompt**：角色规则、接话三原则、全量语料与表情包白名单固定置于 `system` 前缀以利于跨群/私聊共享前缀缓存；当轮场景、气泡条数要求、近期对话（含说话人消歧、遥远引用锚点前后上下文、图片提示）与最多 40 条本群避重列表置于 `user` 消息（CLI 常驻会话续轮仅发送新增避重），且首行固定前缀避免斜杠命令劫持。
   - **按群四维避重**（各会话独立互不阻断）：① 对方刚说的那句（若本身在语料库内）；② 本群最近 30 条去重发出记录内或 7 天内发过的文字；③ 本群最近 15 条去重发出记录内或 2 天内发过的表情包；④ 本群并发在途尚未发完的原话与表情包。
2. **编号 + 原文双重核对与避重抽签（`verifier.py`、`sampler.py`）**：
   - Prompt 默认要求模型直接输出 1 个最佳回复（可含连发文字与最多 1 张表情包），解析器同时兼容多候选 `6:3:1` 加权抽签。服务端对每一行执行「编号用来找，原文用来对」三态校验：① 编号与原文大体一致（容忍标点、全半角、轻微抄错或只抄开头）→ 一律采用语料库精确原句；② 编号错但原文唯一命中语料库 → 按原文认回库内原句；③ 均对不上 → 丢弃该行并**立即截断该候选后续句子**。
   - **避重滤除与开头抢救**：任一行命中四维避重的候选整条滤除，剩余完整候选按原始名次权重 `6:3:1` 抽签；若全部候选均命中避重，依次尝试各候选最长的无避重开头前缀并按权重抽签；仍无可用项则直接进入本地匹配兜底。
   - **纯原话多层复核**：除 `parse_and_verify_candidates` 与 `CharacterEngine.decide_full_corpus` 校验外，`BotEngine` 在发送前还在 `_reserve_lock` 下对 `panel.db` 执行 `has_exact_replies` 精确原话复核、表情包白名单复核、并发冲突占坑与备选候选切换。
3. **主动插话轻量门控、内联看图与六级降级链路（`FullCorpusSelector`、`OpenAICompatGateway`、`CliHarnessClient`）**：
   - 群聊主动插话（`direct=False`）可选配置轻量门控模型（Harness `proactive_model` / `RELIC_HARNESS_PROACTIVE_MODEL` 或 `RELIC_PROACTIVE_GATE_MODEL`），先以无语料、无避重的短上下文判断 `是/否`，拒绝或异常时直接静默跳过主力模型；私聊与直接被 @ / 引用不经过门控。
   - 当 CLI Harness 接管推理且未单独配置 OpenAI `vision_model` 时，本轮图片缩略图直接写入当前会话隔离临时目录并在本轮结束后清理，仅放行对该图片的只读调用而不另起独立视觉进程。
   - 可用 `RELIC_DEEPSEEK_THINKING_BOTS` 指定以逗号分隔的角色 ID。仅这些角色走官方 `api.deepseek.com` 的 `deepseek-chat` 全库选句时启用推理，输出预算至少 8192 token。留空沿用服务商默认值。CLI 模型、其他服务商及降级顺序不受影响。
   - CLI 首次打包大语料库时，把当轮对话放在规则之后、语料库之前，并压缩编号后的分隔空格，降低单条输入尾部截断导致对话缺失的风险。后续轮次继续沿用会话，普通 API 的静态前缀不变。
   - 模型无可用候选（超时、接口报错、返回为空、试图调用工具、零有效核对行或额度耗尽）时，依次尝试：① 常规请求（`primary`）→ ② 快速请求（`fast`）→ ③ 可选备用模型（`backup`）→ ④ 可选 Relay 兼容接口（`relay`）→ ⑤ 本地字词匹配（`local_match`）→ ⑥ 随机原句（`random_original`，仅 `direct`）。
   - 若通过 `RELIC_HARNESS_*` 显式启用通用外部 CLI Harness（`relic/providers/cli_harness.py`，默认关闭），其配置的模型层优先承接 `primary` / `fast` / `backup`，面板 OpenAI 兼容模型自动退为 `relay` 兜底层；CLI 子进程固定运行在隔离空临时目录，流式解析输出并在检测到工具调用事件时立即终止进程并进入下一降级层。
   - 识别到 429 或额度耗尽错误时，`QuotaCircuitBreaker` 对对应额度池熔断（按恢复提示跳过，最长 30 分钟；切换 API 配置或密钥后立即重置）。
   - `direct` 轮次在语料非空时由六级降级兜底保证产出合法原话；`proactive` 轮次允许模型显式输出沉默，且模型全线异常时降级为静默（`via="unavailable"`）而不强行发送低置信本地匹配。
4. **可插拔本地/混合召回与 PostReranker 安全护栏（`RetrievalPipeline`）**：
   - `RecallRouteRegistry` 并发执行已注册 `RecallRoute`，单路超时或异常隔离记录在 `route_errors`，`asyncio.CancelledError` 必须向上传播。
   - `PostReranker` 执行前一次性构建候选的 `copy.deepcopy` 规范快照（`canonical`），返回后仅按合法 `id` 从规范快照重建候选，彻底阻断插件篡改原话正文或注入未知 `id`。

## 可观测性、批量落盘与隐私边界

- **写入与读一致性**：`ObservabilityRepo`（`relic/storage/observability_repo.py`）在文件库模式下使用有界缓冲队列（`MAX_WRITE_BUFFER`）与后台守护线程批量提交；查询前自动 `flush()` 保证读侧看到最新已入队记录。极端背压下优先丢弃最旧的普通事件/指标，尽量保留 `decision_traces`。内存库模式直接同步写入。
- **全链路决策审计**：每轮 Trace 在 `stages.catalog` 记录全量语料去重数、估算 Token、语料指纹与避重条数；在 `stages.select` 记录命中降级层级、全部模型尝试链、3 个候选及抽签状态、双重核对统计与避重抢救策略。
- **推理进度**：同群等待上一轮释放锁的时间计入本轮耗时，触发前的定时合批等待仍在待处理队列中。进度记录只接收约定的阶段、调用状态、计时和计数，不保存推理正文或流式片段。每轮限制记录数量，优先合并连续输出采样，保留首段及阶段切换。正在执行的任务结束后，进度随原有决策记录持久化，服务异常退出时不保证恢复未完成的任务。
- **同期消息**：同一会话在决策开始后、发送结束或中断前收到的消息仍作为独立入站事件记录，`detail.during_trace_ids` 用于关联当时执行的轮次。这个关联只描述收到消息的时序，不代表模型读过这条消息，不改变原有排队、抢占或白名单规则。
- **SSE 实时总线**：`BotLiveBus`（`relic/observability/bus.py`）支持从工作线程通过 `call_soon_threadsafe` 投递事件，订阅队列满时丢弃最旧事件（有损实时流，不可替代持久化查询）。`pending_rooms` 通过递增 `seq` 防止旧任务清理误删新任务的待发状态。
- **打包判断**。群聊主动判断和通过风控的直连通过 `batch` 事件与同一 Trace 的 `stages.batch` 记录触发方式、计数、有效间隔和判断时水位。消息预览最多展示最近 20 条，每条正文最多 100 字。打包表示进入判断，发送结果以终态和实际气泡记录为准。
- **观察模式试跑隔离**。`live_reply=False` 时默认零模型消耗。开启 `dry_run_in_observe=True` 后执行完整选句并记录 `mode="observe_dry_run"` 的 Trace，保留入站历史与符合条件的自动语料采集。试跑绝不外发消息、不写入 `rate_events`（包括提及和水位）或 `corpus_usage`，不标记触发消息已回复。

- **非白名单群隐私边界**：未开启白名单的群聊在进入记录前即被拦截，不产生 `messages`、`event_logs`、`decision_traces` 或 SSE 广播。
