# 数据库与迁移

Relic 使用三类本地 SQLite 数据库（均启用 `WAL` 模式），全部通过 `relic/storage/migrations.py` 的 `schema_migrations` 显式版本迁移框架管理。

## 三类数据库职责

| 数据库 | 位置 | 仓库与迁移入口 | 职责 |
| --- | --- | --- | --- |
| `registry.db` | `data/registry.db` | `relic/storage/registry_repo.py`（`REGISTRY_MIGRATIONS`） | 多角色注册表、永久平台/账号绑定（`bot_accounts`、`bot_platforms`）、共享模型 API 配置 |
| `panel.db` | `data/<bot_id>/panel.db` | `relic/storage/panel.py`（`_make_panel_migrations`） | 单角色设置与乐观锁 `rev`、已知群聊、表情包资产、语料与倒排/向量/卡片索引、3 小时冷却表 `corpus_usage`、人物记忆 `persona_memory` |
| `state.db` | `data/<bot_id>/state.db` | `relic/storage/chat_state_repo.py`（`STATE_MIGRATIONS`） | 单角色聊天历史 `messages`、媒体引用表 `media`（含旧媒体隔离表 `media_legacy_unmatched`）、限流账本 `rate_events`、可观测性表（`event_logs`、`decision_traces`、`telemetry`） |

## 迁移硬规则

1. **连续递增版本**：每个库的迁移列表必须形成从 `1` 到 `N` 的严格连续整数序列，由 `run_migrations` 强制校验；已合入的历史迁移不得原地修改，修正问题必须追加新版本号 `N+1`。
2. **禁止隐式提交**：多条 DDL 必须经 `exec_ddl_statements(db, sql)` 执行，单条 DDL 可经 `db.execute(...)` 执行；严禁调用 `sqlite3.Connection.executescript()`（其隐式 `COMMIT` 会破坏外层事务原子性）。
3. **事务边界与幂等**：`run_migrations` 若检测到连接未处于事务中，会为每条迁移开启 `BEGIN IMMEDIATE` 并在失败时回滚；若调用方已开启外层事务，则复用该外层事务。建表、加列与建索引写法须兼容无版本号旧库（如 `IF NOT EXISTS`、先查 `PRAGMA table_info` 再 `ALTER TABLE`）。
4. **拒绝降级**：若库中 `MAX(version)` 大于代码已知的最大版本，`run_migrations` 必须抛出 `RuntimeError` 拒绝启动，防止旧版代码破坏新版结构。
5. **不可逆绑定一致性**：涉及 `bot_accounts` 与 `bot_platforms` 的迁移或写路径必须在 `BEGIN IMMEDIATE` 事务内校验冲突，发现同一 `bot_id` 平台或账号冲突时直接报错中止，不得静默覆盖。
6. **大表重建与歧义隔离**：像 `messages` 从单列主键升级到 `(chat, mid)` 复合主键的重建迁移，必须在替换旧表前校验行数一致性并处理 `NULL` 主键；旧 `media` 记录若无法唯一归属单个会话，必须隔离迁入 `media_legacy_unmatched`，禁止猜测归属造成跨群媒体泄露。

## 离线迁移与锁互斥

- 显式执行全库迁移使用 `./start migrate`（入口 `relic/cli/main.py` 中的 `cli_migrate`），**该命令会执行实际写入迁移**。
- 注意：`--offline-dir <path>` 用于额外迁移离线语料目录，但当默认 `data/` 存在时，`cli_migrate` 仍会一并迁移主数据目录；做隔离验证时必须同时传入独立的 `--data-dir <temp_dir>`。
- 迁移主数据目录前会尝试获取非阻塞排他文件锁 `data/server.lock`（`fcntl.flock`）；若 Relic 服务正在运行则立即退出，避免与在线进程并发执行结构变更。
- 变更任意表的列、索引、约束或 `SETTINGS_SCHEMA_VERSION` 时，必须在 `tests/test_migrations_and_registry.py` 补齐无版本旧库升级、幂等重跑与高版本降级拒绝测试。
