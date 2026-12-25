---
name: relic-migration
description: 修改 Relic SQLite 表结构（`registry.db`、`panel.db`、`state.db`）、增删列/索引/约束、修改 `relic/storage/migrations.py`、`relic/storage/registry_repo.py`、`relic/storage/panel.py`、`relic/storage/chat_state_repo.py` 或升级 `SETTINGS_SCHEMA_VERSION`（`relic/domain/settings.py`）时必读；迁移步骤、校验入口或规则变化时改本 SKILL。
---

# 数据库与配置迁移

规则正文与三库职责见 [数据库与迁移](../../../docs/development/database.md#迁移硬规则) 和 [开发规范 · 配置与状态变更](../../../docs/development/conventions.md#配置与状态变更)。

## 1. 判定归属与编写

1. 确定变更归属：`REGISTRY_MIGRATIONS`（`relic/storage/registry_repo.py`）、`_make_panel_migrations`（`relic/storage/panel.py`）或 `STATE_MIGRATIONS`（`relic/storage/chat_state_repo.py`）；若涉及 `settings` 字段或语义升级，同步评估递增 `SETTINGS_SCHEMA_VERSION`（`relic/domain/settings.py`）。
2. 只在迁移列表末尾追加连续整数版本 `N+1`，不修改历史迁移；多条 DDL 经 `exec_ddl_statements`、严禁 `executescript()`，保证兼容无版本旧库、幂等重跑与降级拒绝（详见 [迁移硬规则](../../../docs/development/database.md#迁移硬规则)）。
3. 若涉及 `bot_accounts` / `bot_platforms` 或 `media` 重建，严守冲突报错与 `media_legacy_unmatched` 隔离不变量。
4. 若变更 `settings` 字段，同步更新 `default_settings_dict`、`validate_settings`、`normalize_settings` 与 `SettingsRepo.save_state`。

## 2. 验证

1. 运行迁移与注册表回归：`.venv/bin/python -m unittest tests.test_migrations_and_registry -v`（覆盖无版本旧库升级、幂等重跑与高版本降级拒绝）。
2. 涉及 CLI 迁移入口或锁互斥时，补跑 `.venv/bin/python -m unittest tests.test_cli_and_provisioning -v`。
3. 需实测 CLI 迁移时，传入独立 `--data-dir <temp_dir>` 避免改写默认 `data/`（见 [离线迁移与锁互斥](../../../docs/development/database.md#离线迁移与锁互斥)）。
4. 提交前运行 `./start test` 全量回归。

## 汇报

写明变更的数据库与新版本号、是否涉及 `SETTINGS_SCHEMA_VERSION`、旧库兼容策略以及测试结果。
