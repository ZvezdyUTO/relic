---
name: relic-pipeline
description: 修改离线语料解析与人物记忆（`relic/pipeline/ingestion/`）、多路混合召回与重排（`relic/pipeline/retrieval/`）、三阶段在线决策（`relic/pipeline/decision/`）、回复策略与动态抑频（`relic/domain/settings.py`、`relic/runtime/bot_engine.py`）或 Trace 构建（`relic/observability/tracer.py`）时必读；管线开发步骤或验证入口变化时改本 SKILL。
---

# 决策管线与回复策略开发

动手前必读：
- [决策管线与可观测性](../../../docs/architecture/pipeline-and-observability.md)（纯原话不变量、Direct/Proactive 差异、PostReranker 规范快照与观察模式边界）
- [运行时与并发 · 回复策略与动态抑频](../../../docs/architecture/runtime-and-concurrency.md#回复策略与动态抑频)
- [扩展与协议契约 · 可插拔管线端口契约](../../../docs/protocol/contracts.md#可插拔管线端口契约)

## 1. 开发检查清单

1. **纯原话与 Direct 保护**：不破坏 `ReplySelector` / `DeletionOnlyCritic` / `BotEngine` 的多层纯原话复核，以及 `direct` 轮次不主动静默与 Critic 兜底保留首句语义（详见 [在线三阶段决策与纯原话不变量](../../../docs/architecture/pipeline-and-observability.md#在线三阶段决策与纯原话不变量)）。
2. **插件安全与取消传播**：`PostReranker` 仅通过规范快照按合法 `id` 重建候选并隔离异常；自定义 `RecallRoute` 隔离超时/常规异常，但必须向上传播 `asyncio.CancelledError`。
3. **观察模式试跑隔离**：`observe_dry_run` 绝不外发消息、不写入发送轮次/气泡账本、不写入 `corpus_usage` 冷却表、不标记触发消息已回复。
4. **策略与原子配置**：策略计算收口在 `relic/domain/settings.py`；读取 embedding client/model/base_url 组合使用 `CharacterEngine.embedding_snapshot()`。

## 2. 验证

1. 管线与可插拔护栏回归：`.venv/bin/python -m unittest tests.test_pipeline_pluggable -v`。
2. 回复策略与动态抑频回归：`.venv/bin/python -m unittest tests.test_reply_policy -v`。
3. Trace 与观察模式隔离回归：`.venv/bin/python -m unittest tests.test_observability_trace -v`。
4. 提交前运行 `./start test` 全量回归（测试遵循 [验证与测试 · 确定性测试纪律](../../../docs/testing/verification.md#确定性测试纪律)）。

## 汇报

写明改动的管线阶段或策略维度、核心护栏验证方式以及测试结果。
