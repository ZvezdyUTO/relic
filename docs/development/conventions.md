# 开发规范

本规范适用于 `relic/` 全仓代码修改；平台层与 Web 层的模块专属约束分别维护在 `relic/platforms/AGENTS.md` 与 `relic/web/AGENTS.md`。

## 代码与模块组织

- **Python 版本与类型检查**：目标版本 Python 3.11+，统一使用 `from __future__ import annotations` 与标准类型注解，配置见 `pyproject.toml`（`ruff` 行宽 104，`pyright` basic 模式）。
- **注释准则**：注释只解释代码看不出的设计理由、并发不变量、安全边界或外部协议约束，不复述代码逻辑。
- **单向分层**：新增模块或公共工具时先确认所属层，严禁破坏 `relic/domain` 零外部依赖原则，严禁让 `relic/platforms` 反向依赖 `relic/runtime`、`relic/pipeline` 或 `relic/web`。
- **复杂度预算**：不围绕缺少真实故障证据的假设引入额外持久队列、重试守护进程或冗余抽象层；出现第二个真实消费者后再提取共享抽象。

## 安全、权限与边界防御

- **本地文件权限**：CLI 与启动脚本默认 `umask 077`；创建数据目录使用 `0o700`，写入含角色记忆或敏感状态的文件采用原子替换并保持 `0o600`。
- **环境变量命名空间**：优先读取 `RELIC_*` 前缀环境变量（如 `RELIC_ADMIN_TOKEN`、`RELIC_MEDIA_HOSTS`、`RELIC_PORT`）；新增变量统一经 `env_first`（`relic/storage/registry_repo.py`）封装旧前缀兼容（现有 `relic/platforms/onebot/sender.py` 等处仍保留少量独立兼容读取）。
- **有界输入与防 SSRF**：HTTP 请求体使用 `read_raw_bounded` / `read_json_bounded`；媒体下载遵守域名白名单 + 公网 IP 校验（`validate_media_url`）与大小上限（`MAX_IMAGE_BYTES`）；本地文件路径拼接前必须 `resolve()` 并校验父目录边界。
- **凭据脱敏**：日志、接口返回与错误提示不得泄露明文 API key、access token、webui token 或 webhook secret，统一使用 `mask_key` 或布尔配置标志。

## 配置与状态变更

- **版本化配置**：角色设置 Schema 位于 `relic/domain/settings.py`（`SETTINGS_SCHEMA_VERSION`）。新增配置字段必须同步更新默认值、严格校验（`validate_settings`）、归一化迁移（`normalize_settings`）以及 `SettingsRepo.save_state` 的乐观锁路径。
- **异步与阻塞隔离**：`asyncio` 事件循环内不得直接执行长耗时 SQLite 扫描、大文件解析或同步网络请求，统一经 `asyncio.to_thread` 卸载。
- **原子配置快照**：读取模型客户端与模型名组合（如 embedding client + model + base_url）须从单次网关刷新获取原子快照（参见 `CharacterEngine.embedding_snapshot`），避免并发改配导致客户端与模型名错配。
