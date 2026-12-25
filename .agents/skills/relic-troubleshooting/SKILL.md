---
name: relic-troubleshooting
description: 排查 Relic 运行时静默、部分发送（partial）、并发乱序、Webhook 鉴权/丢弃、账号平台绑定冲突、设置保存冲突、SSE 断连或 Trace 异常时必读；排查流程或证据入口变化时改本 SKILL。
---

# 故障排查

先读 [故障排查 Runbook](../../../docs/troubleshooting/runbook.md) 定位症状对应章节；涉及机制与不变量细节时，按需跳转 [运行时与并发](../../../docs/architecture/runtime-and-concurrency.md) 或 [决策管线与可观测性](../../../docs/architecture/pipeline-and-observability.md)。

## 1. 取证优先，不猜原因

按「现象 → 先取最小充分证据 → 排除候选解释 → 定位代码入口」推进：

1. **事件与追踪证据**：优先查 `/api/bots/{bot_id}/events`、`/api/bots/{bot_id}/traces/{trace_id}` 与 `/api/bots/{bot_id}/metrics`（含 `runtime` 与 `policy_status`），或只读查询 `data/<bot_id>/state.db` 与 `panel.db`（注意 `quiet_hours` 与 `live_reply` 需查 `settings`）。
2. **区分门禁拦截与管线静默**：先确认白名单 `enabled_groups`（或私聊 `owner`）、`self_id` 绑定与 Webhook 验签/时间戳，再查限流、抑频与活跃时段，最后查 Stage 1–3 Trace 诊断。
3. **区分正常取消/停机与并发缺陷**：对照 `event_logs` 叫停指令与运行日志中的启停/删除记录（`BotManager` 不向 `event_logs` 写 `epoch` 变化），核对 `stages.delivery.partial_delivery` 与落盘状态。
4. **隐私与脱敏**：排查输出与汇报中不得贴出明文 token、API key、webhook secret 或真实用户聊天隐私原文。

## 2. 复现与验证

1. 将根因转化为最小确定性回归测试（遵循 [验证与测试 · 确定性测试纪律](../../../docs/testing/verification.md#确定性测试纪律)，禁止用固定 `sleep` 碰运气）。
2. 运行对应模块单元测试与 `./start test` 全量回归。

## 汇报

写明现象、采信的证据（事件/Trace/指标摘要）、根因与代码位置、修复方案及新增回归测试结果。
