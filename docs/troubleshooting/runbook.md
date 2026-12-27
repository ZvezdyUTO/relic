# 故障排查 Runbook

排查遵循「现象 → 取证 → 区分候选解释 → 代码入口」顺序。机制与不变量正文归 `docs/architecture/`，本页只提供诊断路径与判别方法。

## 1. 角色收到消息但完全静默（未回复）

**要回答的问题**：消息是被门禁/策略拦截，还是进了决策管线后主动选了静默或模型不可用？

**取证顺序**：
1. 查询 `/api/bots/{bot_id}/events`（或 `state.db` 的 `event_logs`）过滤目标 `chat_key`，看入站消息是否存在以及调度结果摘要。
2. 若 `event_logs` 中完全没有该会话消息：
   - 先在角色状态中核对事件流连接（`connected`）和账号在线状态（`online`）。角色自动连接，若启动失败，检查平台配置并保存重连。
   - 群聊检查是否在 `enabled_groups` 白名单中（非白名单群零落盘）；
   - 私聊检查发送者是否为已配置的 `owner`；
   - 检查入站事件的 `self_id` 是否与绑定账号一致。
3. 若 `event_logs` 显示跳过原因或未生成 Trace：
   - 对照角色设置（`panel.db` 的 `settings`）确认 `live_reply` 与 `quiet_hours`（注意 `quiet_hours` 表示 Asia/Shanghai 时区下**允许主动插话**的时段，且主动任务在创建 Trace 前可能因时段、间隔或抑频早退）；
   - 结合 `/api/bots/{bot_id}/metrics` 中的 `policy_status` 核对滚动 60 分钟限流与高频 @ 抑频状态（`policy_status` 不含 `quiet_hours`、`live_reply` 与概率掷骰结果，需结合 `settings` 与事件摘要判别）。
4. 若已进入决策：按 `trace_id` 查询 `/api/bots/{bot_id}/traces/{trace_id}`，依次核对 `stages.catalog`（去重语料数是否为空、避重条数）与 `stages.select`（命中降级层级 `tier`、降级尝试链 `attempts`、双重核对统计 `verification`、额度熔断 `quota_exhausted`/`quota_skipped` 或主动轮次模型显式静默）。

**代码入口**：`relic/runtime/bot_engine.py`、`relic/pipeline/decision/coordinator.py`、`relic/pipeline/decision/selector.py`、`relic/pipeline/decision/verifier.py`。

## 2. 多气泡只发出一部分或记账不一致

**要回答的问题**：是被正常叫停或停机中断，还是网络发送异常或停机超时导致？

**取证顺序**：
1. 打开该轮 `decision_traces` 的投递回执节点，检查 `stages.delivery.partial_delivery`（部分发送标记，顶层 `outcome` 仍可能为 `sent` 或 `error`）、已发送气泡数与失败异常类型。
2. 对照 `event_logs` 同时间窗口是否出现叫停指令（命中 `STOP_TURN_RE`）或更新的直连消息；结合运行日志确认是否发生 `BotManager.stop_bot` / `delete_bot`（`BotManager` 不会把 `epoch` 变化写入 `event_logs`）。
3. 核对 `state.db` 的 `messages`、`rate_events` 与 `panel.db` 的 `corpus_usage`：`messages` 与触发消息 `answered` 在同一事务中提交，而 `corpus_usage` 与 `rate_events` 分开写入；若停机等待超过 3 秒强行取消发中任务，需结合日志排查单条发送是否已触达远端。

**代码入口**：`relic/runtime/bot_engine.py`（`non_interruptible_sends`、`_epoch_ok`）、`relic/runtime/room_state.py`、`relic/runtime/manager.py`。

## 3. Generic Webhook 入站报错或事件被忽略

**要回答的问题**：被 Web 安全中间件拦截、验签/时间戳失败、并发配置冲突，还是事件归一化时被丢弃？

**取证顺序**：
1. 403 `Host 不匹配`：检查请求 `Host` 头是否与服务启动时的 `origin` 一致。
2. 413：请求体超过 `MAX_WEBHOOK_BYTES`（流式计量，含 chunked 传输）。
3. 400 / 401 / 403 鉴权与时间戳错误：
   - 未配置 `platform_config.inbound_secret` 返回 403；
   - `X-Webhook-Timestamp` 格式错误返回 400，超出前后 300 秒窗口返回 403；
   - `X-Webhook-Signature`（带时间戳时签名材料为 `timestamp + "." + raw_body`，否则为 `raw_body`）与 `Authorization: Bearer <secret>` 同时存在时优先验签且失败不回退 Bearer，返回 401；
   - 角色已绑定账号但事件携带了不同的非空 `self_id` 返回 403。
4. 409：并发配置切换导致 `config_rev` 与当前运行时不一致，重试即可。
5. 返回 200 但 `accepted=false` 或无后续处理：检查事件时间戳是否超出过去 300 秒或未来 60 秒、`event_type != "message"`、`sender_id == self_id`、非法 `chat_id` 或命中 `chat_key:message_id` 去重窗口。

**代码入口**：`relic/web/security.py`、`relic/web/routers/platform_ops.py`、`relic/platforms/webhook/driver.py`、`relic/runtime/manager.py`。

## 4. 账号/平台绑定冲突或启动迁移失败

**要回答的问题**：是永久绑定保护生效、数据库版本高于当前代码，还是与运行中服务冲突？

**取证顺序**：
1. 启动或注册报平台/账号冲突：检查 `data/registry.db` 的 `bot_accounts` 与 `bot_platforms`。旧 `bot_id` 即使删除角色也保留原平台/账号绑定，须更换新 `bot_id` 或恢复原绑定账号，禁止手工删除账本绕过隔离。
2. 报 `Database schema version X is newer than supported Y`：当前代码版本低于本地库版本，升级代码而非手工改 `schema_migrations`。
3. `./start migrate` 报服务运行中冲突：存在活跃进程持有 `data/server.lock`，先停止主服务再执行离线迁移；若只是隔离测试迁移，传入独立的 `--data-dir`。

**代码入口**：`relic/storage/registry_repo.py`、`relic/storage/migrations.py`、`relic/cli/main.py`。

## 5. 控制台设置保存冲突或 SSE 实时流异常

**取证顺序**：
1. 保存设置返回 HTTP 409（「其他页面已保存，请刷新再改」）：触发 `SettingsRepo.save_state` 的 `rev` 乐观锁保护，控制台会自动拉取最新版本，保留其他栏目的草稿。互不冲突的单群参数最多自动重试一次。若改动涉及群开关、私聊授权或保险，核对最新设置后再操作。同一栏目存在并发草稿时，保存前需确认是否覆盖，也可放弃本地更改。
2. 接口报 403 `缺少安全请求头` / `Origin 不匹配` 或 401：检查前端写请求是否经 `relic/web/static/js/api.js` 携带 `X-Relic: 1` 与 `X-Admin-Token`（若启用了 `RELIC_ADMIN_TOKEN`）。
3. SSE 流漏事件或关闭：订阅队列满时会丢弃最旧事件（完整历史以 `/events` 与 `/traces` 查询为准）；运行时停止或重启复用现有 `BotLiveBus` 不关闭连接，仅 `delete_bot` 会发送 `None` 哨兵关闭订阅。

**代码入口**：`relic/storage/settings_repo.py`、`relic/web/security.py`、`relic/observability/bus.py`、`relic/web/routers/observability.py`。

## 6. 重启 Relic 后 NapCat 不可达

1. 查 `GET /api/bots/{bot_id}/platform/status`。若 `onebot_ok` 与 `webui_ok` 都为假，先检查实例进程和监听端口。若 WebUI 可达且状态为 `waiting_qr`，再处理绑定账号的快速登录或扫码。启动进程成功不代表 QQ 已登录。
2. 执行 `systemctl --user list-units --all 'relic-napcat-*'`，对目标单元用 `systemctl --user show <单元名> -p ActiveState -p ControlGroup -p NRestarts` 核对归属。角色 ID 后缀中的短摘要区分不同实例目录。检查端口冲突时用 `ss -lntp` 对照监听 PID 与 `/proc/<PID>/cgroup`，避免同一账号目录被旧守护服务和控制台同时启动。
3. 如有旧守护服务，核对角色和目录后先停止对应的旧守护服务，再从控制台单独重启目标 NapCat。独立临时服务在进程异常退出时有限重试，用户管理器退出或主机重启后需重新启动。实例日志位于各自工作目录的 `logs/napcat-restart.log`，排查时不要分享二维码、凭证或聊天原文。
4. 日志出现 `KickedOffLine` 后，NapCat 可自行重建登录服务。通过实例的 WebUI 设置自动快速登录账号，同一 QQ 只在一个角色上开启。确认平台状态的 `auto_login` 为真。快速登录失败且进入 `waiting_qr` 时，用绑定的 QQ 扫码确认。登录身份失效后，原有快速登录记录不保证可用。
5. 若 `connected=true` 而 `online=false`，检查心跳与 WebUI 是否均报告离线，参见[登录恢复](../architecture/runtime-and-concurrency.md#napcat-登录恢复)。若提示同号冲突，先关闭原实例的自动登录并停止该实例，再给选定角色开启。不要清除永久绑定或复制其他角色的登录目录。

**代码入口**：`relic/platforms/onebot/provisioning.py`、`relic/platforms/onebot/webui.py`、`relic/platforms/onebot/login.py`。
