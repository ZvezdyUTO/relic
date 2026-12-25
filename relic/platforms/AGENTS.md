# relic/platforms 开发须知

本目录实现可插拔 IM 平台驱动与注册表（`relic/platforms/registry.py`），当前内置 `onebot_v11` 与 `generic_webhook`。
对外契约正文见 [扩展与协议契约](../../docs/protocol/contracts.md#平台驱动契约)，安全与隔离边界见 [架构总览](../../docs/architecture/overview.md#四层防串号与数据隔离)。

## 依赖边界

- 允许依赖 `relic/domain`、`relic/providers`、`relic/observability/logger.py`、`relic/storage`（仅限配置校验与初始化辅助，如 `registry_repo.py`、`panel.py`）以及传输/二维码库（`httpx`、`websockets`、`qrcode`）。
- 禁止 import `relic/runtime`、`relic/pipeline` 或 `relic/web`；平台层只负责协议归一化、连接托管、出站发送与平台级运维探活，不承载调度与回复策略。

## 安全与隔离不变量

- `parse_raw_event` 必须在进入运行时前过滤非目标账号事件（`bound_self_id` 非空且不匹配即丢弃），并拒绝自发消息（`sender_id == effective_self`）。
- 私聊 `chat_key` 统一编码为 `private:<uid>`，群聊 `chat_key` 禁止以 `private:` 开头。`generic_webhook` 在解析阶段即调用 `_room_id_valid` 校验群 ID；`onebot_v11` 解析器当前仅检查 `group_id` 非空（由白名单配置层进一步守卫 `QQ_ID_RE`），新增平台驱动应在解析阶段直接校验合法群 ID。
- 任何外链媒体下载必须经过域名白名单与 DNS 解析后的公网 IP 校验（禁止私网/回环/链路本地地址，防 SSRF），仅显式配置的本地 NapCat HTTP 同源可豁免。
- 表情包本地文件发送前必须 `resolve()` 并校验严格位于角色 `stickers_dir` 之下，禁止路径穿越。
- 引用回溯（`lookup_message`）必须校验返回消息归属当前 `chat`，跨群消息必须丢弃。
- Webhook 入站验签必须使用恒定时间比较（`hmac.compare_digest`），空 `inbound_secret` 在入站时一律拒绝（403）；回调 URL 必须经过 `validate_http_url` 校验。
