# 运行时与并发

运行时层（`relic/runtime/`）负责多角色生命周期、单会话到达序调度、发送记账保护与回复限流策略，完全脱离具体 IM 传输协议。

入口：`relic/runtime/manager.py`（`BotManager`）、`relic/runtime/bot_engine.py`（`BotEngine`）、`relic/runtime/room_state.py`（`RoomState`）。

## 多角色生命周期与代际守卫

服务启动时自动连接所有已注册角色（包括旧版中暂停的角色），但跳过经显式解绑暂停的角色（`account_unbound=true`，即 `active=0`、`self_id=""` 且状态为「已解绑账号」），避免重启后静默重新绑定旧账号。自动连接保留全局保险、群白名单和私聊授权设置。

`BotManager` 在单一 `asyncio` 事件循环内管理所有角色实例（`BotRuntime`），并发安全依赖四条机制：

- **Per-bot 串行锁**：`start_bot`、`stop_bot`、删除角色及 Webhook 入站处理均先获取 `lock_for(bot_id)`，同一角色不会出现并发启停交错。
- **停机门禁与 Epoch 代际守卫**：
  - 内部停止（`stop_bot`）与重启（`_start_bot_unlocked`）通过 `bot.request_stop()` 置位 `bot._stopped` 阻断旧实例继续执行，不递增 `_bot_epochs`。
  - 显式解绑账号（`unbind_account`）递增连接代际 `_conn_epochs[bot_id]`，使旧连接回调与群同步失效，但不递增 `_bot_epochs`，正在执行的手动语料增强与人物记忆构建不受影响。
  - 删除角色（`delete_bot`）同时递增 `_bot_epochs[bot_id]` 与 `_conn_epochs[bot_id]`；全局退出（`stop_all`）置位 `self._stopping`。
  - 角色数据任务的 `should_save()` 校验 `not self._stopping`、当前 `_bot_epochs == spawn_epoch` 与角色仍在注册表中；运行时连接回调在此基础上额外校验 `_conn_epochs == spawn_conn_epoch`，`BotEngine._epoch_ok()` 再叠加检查 `not self._stopped`。
- **Webhook 幂等去重与 `config_rev` 守卫**：`BotManager` 按角色维护有界有序字典 `_webhook_seen`，以 `chat_key:message_id` 为键做窗口去重；入站处理在 per-bot 锁内校验 `config_rev`，若与运行时不一致则返回 HTTP 409。

### NapCat 登录恢复

登录服务启动时由 NapCat 根据本机实例的 `autoLoginAccount` 尝试快速登录。Relic 只处理 OneBot 仍连通、QQ 持续离线的情形。已核验的账号心跳持续报告离线至少 90 秒后，运行时对照本机实例的 WebUI 地址、凭据、永久绑定、自动登录账号和实时登录阶段。仅当 WebUI 明确报告内核已就绪但账号离线，且没有同号在线角色或自动登录冲突时，才请求该实例重启登录服务。

恢复任务随角色停止而回收。操作前在角色锁内复核运行时、连接、离线起点和配置修订号。每个运行时同一时刻只执行一次检查，重启请求间隔至少 30 分钟。断连、状态未知、正在扫码或登录中的实例交由原有连接或登录流程处理。

### 离线群聊上下文补全

OneBot 建连同步群列表后，或已核验账号的心跳从离线恢复在线时，角色在后台串行补全近期群聊记录。只遍历当前角色的白名单，拉取前和写入前均复查群授权与运行代际，丢弃跨群消息。补全按群和消息 ID 去重，保留已有实时消息的回复状态。新增记录和升级为时间线消息的引用缓存均标为已答（`answered=1`），仅供后续对话读取，不触发回复、模型调用或自动收录，不推进水位或写入限流账本。

## 单会话到达序状态机

`RoomState` 为每个 `chat_key` 维护单调序号与状态，解决异步引用回溯、并发直连（@ / 回复机器人）与叫停指令之间的乱序竞争：

- **到达序裁决**：每条入站消息分配递增 `arrival_seq`。若某条较早消息因回溯引用而挂起，期间收到更新的直连消息（`latest_direct_arrival` / `direct_seq`）或叫停指令（`latest_stop_arrival` / `stop_seq`），旧消息醒来后不得抢占或推翻新状态。
- **叫停指令立即生效**：命中 `STOP_TURN_RE` 时推进 `stop_seq` 与 `latest_stop_arrival`，并调用 `RoomState.cancel_proactive()` 递增 `generation`、取消所有处于可取消阶段（等待、召回、模型推理）的主动插话任务。
- **直连优先**。连续的 @、叫名字或引用机器人消息经过短延迟后，按同群 `room.lock` 顺序排队。直连可以打断正在推理的主动轮次。等待合批的定时器在直连风控完成前保留，到期时让出锁等待直连结束。只有通过授权、去重、概率、小时配额和机器人防互刷检查的群聊直连才消费缓冲、递增 `direct_seq` 并重置水位。被拦截的直连保留原批次与截止时间。

### 按群定时打包与水位

- 每群从首条普通消息开始计时，截止时间为首条到达时间与最近水位的较大值加上动态抑频后的有效间隔。后续普通消息更新目标和预览，截止时间不变时复用同一个定时器。保存规则后按原批次起点重排。关闭主动插话、取消授权、停机或进入纯观察时清空待判断批次。
- 普通消息入站、保存规则重排或水位推进时，若当前或预计触发时刻不在活跃时段内，或预计触发时仍达滚动 60 分钟限额或 5 分钟主动连发上限，则只保留消息上下文，撤掉待触发批次，不产生打包或跳过事件。恢复后由新消息重新起包，触发时仍复查时段和额度。
- 定时器按 `generation` 和 `stop_seq` 校验归属。取走批次后，新消息独立开启下一批，不能让已经开始的判断失效。批次只在内存中保留最近 50 条和总数，决策上下文按需扩展至 30 条。叫停会立即清空批次并更新内存水位。
- 通过前置检查后、调用模型前推进水位。门控拒绝或主模型静默也消耗当轮判断机会。实际发出气泡后按发送时间再次推进水位，并重排期间新到的批次。发送阶段沿用本轮已取得的机会，每个气泡仍需校验活跃时段、滑动窗口配额和发送门禁。
- 正式运行复用 `rate_events`，每群只留最新一条 `proactive_watermark`，保留七天且不计入小时用量。重启后取水位与历史主动发送时间中的较新者。观察试跑只更新内存水位，排队中的试跑不能因打开实发开关而升级为实发。

## 发送记账与停机语义

多气泡连发期间若角色运行时停止或主动任务被取消，运行时通过两层门禁尽量避免「停机后继续发下一条」或「已发气泡丢记账」：

1. **发前门禁**：进入发送循环前，在 `_reserve_lock` 下复核模式与发送条件（`corpus` 模式复核库内原话、本群在途占坑与按群避重并支持备选候选切换；`ai` 模式复核当前仍为 `ai` 且表情包在白名单与避重外）；随后每条气泡（含文字与表情包混合连发）进入网络发送前都重新校验 `_epoch_ok()`、`stop_seq`、表情包启用开关以及 AI 生成回复的实时 `reply_mode == "ai"`，主动轮次还校验 `direct_seq` 和同群直连抢占状态。群聊每条气泡在异步限流查询完成后再次读取全局保险与群开关。限流提示发送前也复查保险、授权和提示语。已交给平台的消息不能撤回。一旦门禁失败，尚未发出的后续气泡中止；若本轮已至少发出一条，Trace 在 `stages.delivery.partial_delivery` 中标记部分发送（顶层 `outcome` 仍可能为 `sent` 或 `error`）。
2. **发中有限度保护**：主动任务在进入 `self.send(...)` 前从 `proactive_cancellable` 移出并登记到 `non_interruptible_sends`，使 `cancel_proactive()` 不直接取消正在网络飞行中的单条发送。但 `BotManager.stop_bot` 最多等待 `non_interruptible_sends` 3 秒（单条网络发送超时为 18 秒），超时后仍会取消剩余任务。
3. **落盘事务边界**：`ChatStateRepo` 在同一 SQLite 事务内原子写入触发消息的 `answered` 标记与机器人发出的消息历史；`corpus_usage` 按群避重记录（单条文字与单张表情包各自独立记账）与 `rate_events` 限流账本分别独立写入，且部分异常会被捕获并继续，三者并非单一跨库事务。

## 回复策略与动态抑频

策略解析入口在 `relic/domain/settings.py`（`effective_reply_policy`、`compute_mention_suppression`），运行时执行与账本统计位于 `relic/runtime/bot_engine.py` 与 `relic/storage/chat_state_repo.py`（`rate_events`）：

- **活跃时段（`quiet_hours`）**：尽管字段名为 `quiet_hours`，语义上定义的是 **Asia/Shanghai 时区下允许主动插话的时段**（例如 `[9, 23]` 表示 09:00–23:00 允许主动插话）。
- **群聊与私聊授权分离**：群聊受 `enabled_groups` 白名单与分群策略约束；私聊由 `private_chat`（总开关与可选账号白名单，已配置 `owner` 始终可用）控制，并受当前角色的「全局保险」控制（开启保险即 `live_reply=false`，群聊和私聊均不外发消息）；私聊仅在收到消息时直连回复、绝不主动发言，且跳过概率略过、活跃时段、动态抑频与小时限流（也不计入 `rate_events`）。
- **分群覆盖继承**：单群 `group_policies[chat]` 中为 `null` 或省略的字段自动继承角色默认 `reply_policy` / `proactive_interval`。
- **连发句间间隔**：首条消息不额外等待。后续每条在本轮生效的 `bubble_delay_range` 范围内独立抽取等待秒数，长句倾向较长间隔，短句和表情包倾向较短间隔。两端相等时使用固定间隔，`[0, 0]` 关闭等待。等待结束后仍须通过发前门禁。
- **滚动 60 分钟限流**：按全角色轮数、单群总轮数、单群主动轮数与单群气泡数四个维度在 `rate_events` 上做滚动窗口计数；直连消息是否豁免小时上限由 `hourly_direct_exempt` 控制，豁免不绕过 `direct_reply_prob` 概率掷骰。
- **机器人账号防互刷限流（`bot_peers`）**：可将群内其他机器人账号标注进 `bot_peers.accounts`，按单群每小时回复上限（`hourly_limit`，`0` 表示完全不回）与最小冷却间隔（`cooldown_sec`）在 LLM 推理前独立拦截，且**对被 @ 直连与主动插话同时生效、不受 `hourly_direct_exempt` 豁免**，复用 `rate_events`（`kind='bot_peer_reply'`）记账，杜绝多机器人死循环互刷。
- **高频 @ 动态抑频**：当配置时间窗内某群被 @ 次数达到阈值时，`compute_mention_suppression` 按超额次数线性放大主动间隔（倍率上限 8x、有效间隔上限 604800 秒）并按倒数压低主动通过率。
- **早退与 Trace 边界**：主动插话在创建 `TurnTraceBuilder` 之前可能因活跃时段、间隔或抑频直接返回，不产生完整 `decision_traces`；进入决策后的策略快照记录在 Trace 的策略节点中。
- **自定义被戳反应与叠放队列**：`BotEngine` 接收归一化 `event_type="poke"` 事件（忽略未授权群/私聊、自戳与非指向自身的戳一戳），按每会话独立内存计数器（支持按群友 `per_user` 或按整群 `per_room`，无新戳达 `reset_sec` 秒后自动清零，`0` 不按时间重置）匹配阶梯反应，并压入每群有界 FIFO 队列（最多 20 条等待项）由单协程顺序消费。单档位可同时组合「戳回去（对 `bot_peers` 跳过）」「管理员预定静态消息（单次占位符替换，纳入不可取消记账）」「请求模型回复（跳过 `direct_reply_prob`，禁用引用合成事件 ID，发前与多气泡间复核 `poke_policy.enabled` 与模式/原话边界）」，单个动作失败不阻断同档后续动作；小时限流（`hourly_chat_turns` / `hourly_global_turns` / `hourly_chat_bubbles`）与轮数/条数记账仅适用于模型回复（含被戳触发的 `call_model`），戳回去与预定静态消息等脚本回复不计入也不受小时限流约束（仅对 `bot_peers` 明确禁止回复的账号跳过）；叫停、关保险或停用被戳反应时即时撤掉受影响任务且不误删叫停后的新戳或不同模式任务。
