# 验证与测试

本页定义 Relic 的标准验证命令、回归范围映射与并发测试纪律。

## 标准验证命令

```bash
# 全量单元测试与回归套件
./start test

# 控制台交互和路由逻辑（Node.js）
node --test tests/*.test.mjs

# 单独运行指定测试模块
.venv/bin/python -m unittest tests.test_runtime_concurrency -v

# 显式验证隔离目录的数据库迁移（避免改动真实 data/）
./start migrate --data-dir /tmp/relic-migrate-check

# 文档链接、路径、引用方向与结构机械检查
python3 scripts/check_docs.py

# 额外扫描文档中的时效叙事词（人工复核）
python3 scripts/check_docs.py --stale
```

## 改动面与重点回归模块

提交前默认运行全量 `./start test`；开发过程中可先针对改动面运行对应测试模块：

- 迁移、多角色隔离、账号/平台永久绑定、origin 密钥守卫：`tests/test_migrations_and_registry.py`
- 平台驱动（OneBot v11 / Generic Webhook）、SSRF、表情包路径穿越、引用跨群校验：`tests/test_platforms_multi.py`
- 可插拔语料解析、全量语料双重核对、按群避重、6:3:1 抽签、六级降级与 `PostReranker` 安全护栏：`tests/test_pipeline_pluggable.py`
- 回复策略校验、分群覆盖、小时限流、高频 @ 动态抑频：`tests/test_reply_policy.py`
- 按群合批、直连风控、持久水位与保存后重排：`tests/test_proactive_batching.py`、`tests/test_batch_storage.py`、`tests/test_batch_web.py`
- `BotManager` 启停与 `epoch` 守卫、并发回溯乱序、叫停与发中记账保护：`tests/test_runtime_concurrency.py`
- 白名单隐私隔离、观察模式试跑、全链路 Trace、工作线程 SSE 投递：`tests/test_observability_trace.py`
- 实时阶段、进度采样与隐私、模型重试及同群消息关联：`tests/test_inference_progress.py`
- ACP 实例隔离、分群两路模型继承和配置热更新见 `tests/test_acp_harness.py` 与 `tests/test_web_api.py`。
- Web 安全头、Host/Origin/`X-Relic`/`X-Admin-Token` 门禁、Webhook 豁免与 API：`tests/test_web_api.py`
- CLI 入口、`server.lock` 互斥、环境变量端口解析与离线目录挂载：`tests/test_cli_and_provisioning.py`
- 文档结构与机械一致性：`tests/test_docs_integrity.py`

## 确定性测试纪律

- **禁止用固定 `sleep` 判定并发顺序**：验证竞态（如停机打断连发、发中取消主动任务、双引用并发回溯）必须使用 `asyncio.Event`、屏障或可控 hook 精确卡在临界点，禁止依赖墙钟时间或 CPU 速度。
- **随机与时间可控**：涉及概率掷骰（如 `direct_reply_prob`、动态抑频通过率）的测试向 `BotEngine` 注入固定种子的 `random.Random`；涉及冷却或时间窗的逻辑使用显式时间戳或可控数据，不依赖实时等待。
- **环境与数据隔离**：所有测试使用临时目录或内存 SQLite，严禁读写仓库下的 `data/`。注意 `./start test` 经 `relic/cli/main.py` 启动时会在分发子命令前调用 `load_dotenv`，因此环境变量敏感测试必须通过 `unittest.mock.patch.dict(os.environ, ...)` 显式隔离，不能假设 `.env` 未被加载。
- **不依赖外网与真实模型**：模型调用、Webhook 回调、NapCat HTTP/WS 均通过 `tests/helpers.py` 或局部 stub/fake 隔离。
