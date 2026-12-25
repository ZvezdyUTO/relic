---
name: relic-platform
description: 新增或修改 IM 平台驱动（`relic/platforms/`、`onebot_v11`、`generic_webhook`、`PlatformRegistry`）、平台协议解析、出站发送、引用回溯、媒体下载 SSRF 防护、表情包发送或 `relic/web/routers/platform_ops.py` 时必读；平台接入流程或验证入口变化时改本 SKILL。
---

# 平台驱动开发与修改

动手前必读：
- [扩展与协议契约 · 平台驱动契约](../../../docs/protocol/contracts.md#平台驱动契约) 与 [Generic Webhook 契约](../../../docs/protocol/contracts.md#generic-webhook-契约)
- [架构总览 · 四层防串号与数据隔离](../../../docs/architecture/overview.md#四层防串号与数据隔离)
- 模块局部约束见 `relic/platforms/AGENTS.md`

## 1. 开发步骤与风险检查

1. 按 `relic/domain/ports.py` 实现 `PlatformDriver`、`PlatformConnection`、`PlatformSender`，并在 `relic/platforms/registry.py` 注册；禁止从 `relic/platforms/` import `relic/runtime`、`relic/pipeline` 或 `relic/web`。
2. 核对身份与键空间隔离：`bound_self_id` 过滤、拒绝自发消息、私聊 `private:<uid>` 与群 ID 校验、账号永久绑定时机（主动建连 vs 被动 Webhook 详见契约）。
3. 核对安全边界：外链媒体下载 SSRF 校验、本地表情包 `resolve()` 路径边界、引用回溯跨群丢弃、Webhook 恒定时间验签（`X-Webhook-Signature` / `X-Webhook-Timestamp` / `inbound_secret`）与 origin 变更拒绝沿用旧密钥。
4. 在 `validate_config` 中对 URL、凭据与必填项做严格校验，非法输入抛 `ValueError`。

## 2. 验证

1. 多平台与安全回归：`.venv/bin/python -m unittest tests.test_platforms_multi -v`。
2. 涉及 Webhook 路由或安全豁免时，补跑 `.venv/bin/python -m unittest tests.test_web_api -v`。
3. 涉及注册/绑定或 origin 密钥守卫时，补跑 `.venv/bin/python -m unittest tests.test_migrations_and_registry -v`。
4. 提交前运行 `./start test` 全量回归。

## 汇报

写明受影响的 `platform_id`、契约或安全边界变化（验签/SSRF/绑定）以及回归测试结果。
