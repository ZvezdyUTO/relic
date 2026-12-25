---
name: relic-pipeline
description: 修改离线语料解析与人物记忆（`relic/pipeline/ingestion/`）、可插拔本地/混合召回（`relic/pipeline/retrieval/`）、全量语料「只挑不写」在线决策与双重核对（`relic/pipeline/decision/`）、回复策略与动态抑频（`relic/domain/settings.py`、`relic/runtime/bot_engine.py`）或 Trace 构建（`relic/observability/tracer.py`）时必读；管线开发步骤或验证入口变化时改本 SKILL。
---

# 决策管线与回复策略开发

动手前必读：
- [决策管线与可观测性](../../../docs/architecture/pipeline-and-observability.md)（全量语料装配、编号+原文双重核对、按群四维避重、六级降级与观察模式边界）
- [运行时与并发 · 回复策略与动态抑频](../../../docs/architecture/runtime-and-concurrency.md#回复策略与动态抑频)
- [扩展与协议契约 · 可插拔管线端口契约](../../../docs/protocol/contracts.md#可插拔管线端口契约)

## 1. 开发检查清单

1. **纯原话与双重核对**：不破坏 `verifier.py`（编号用来找、原文用来对，对不上即丢弃并截断该候选）、`CharacterEngine.decide_full_corpus` 与 `BotEngine` 发前 `_reserve_lock` + `has_exact_replies` 的多层纯原话复核，以及 `direct` 轮次六级降级保底语义（详见 [全量语料「只挑不写」在线决策与纯原话不变量](../../../docs/architecture/pipeline-and-observability.md#全量语料只挑不写在线决策与纯原话不变量)）。
2. **按群避重与前缀缓存稳定性**：`system` 前缀中的去重语料与表情包白名单须保持确定性顺序；四维避重按 `chat_key` 严格隔离，不得跨群互相阻断。
3. **插件安全与取消传播**：`PostReranker` 仅通过规范快照按合法 `id` 重建候选并隔离异常；自定义 `RecallRoute` 与模型降级链路隔离超时/常规异常，但必须向上传播 `asyncio.CancelledError`。
4. **观察模式试跑隔离**：`observe_dry_run` 绝不外发消息、不写入发送轮次/气泡账本、不写入 `corpus_usage` 避重表、不标记触发消息已回复。
5. **策略与原子配置**：策略计算收口在 `relic/domain/settings.py`；读取 embedding client/model/base_url 组合使用 `CharacterEngine.embedding_snapshot()`。

## 2. 验证

1. 决策管线、双重核对、避重与六级降级回归：`.venv/bin/python -m unittest tests.test_pipeline_pluggable -v`。
2. 回复策略与动态抑频回归：`.venv/bin/python -m unittest tests.test_reply_policy -v`。
3. Trace 与观察模式隔离回归：`.venv/bin/python -m unittest tests.test_observability_trace -v`。
4. 提交前运行 `./start test` 全量回归（测试遵循 [验证与测试 · 确定性测试纪律](../../../docs/testing/verification.md#确定性测试纪律)）。

## 汇报

写明改动的管线阶段或策略维度、核心护栏验证方式以及测试结果。
