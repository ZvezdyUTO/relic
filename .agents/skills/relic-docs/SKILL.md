---
name: relic-docs
description: 完成代码开发、修复或重构后的文档影响检查与同步，以及维护 AGENTS.md、CLAUDE.md、`.agents/skills/`、`docs/`、README 或执行文档与代码一致性审计时必读；载体分工、引用方向、校验脚本或同步规则变化时改本 SKILL。
---

# 文档与 skill 维护

四层载体各管一类内容。先过「先判要不要写」，再决定归属与落点；文档漂移几乎都来自复制代码可推导清单或复制另一处正文。

## 先判要不要写

文档影响检查的默认结论是「不改」。改完代码先过以下判据：

**必须写**（不写，后续读者或 AI 会做错事）：

| 变了什么 | 写到 |
| --- | --- |
| 对外契约、扩展 Protocol、Webhook 验签、Web 安全门禁或 SSE 语义 | `docs/protocol/contracts.md` |
| 跨层不变量、防串号隔离、并发/停机语义、纯原话与可观测性边界、已定边界 | `docs/architecture/` 对应文档 |
| SQLite 表迁移规则、配置 Schema 版本规则、全仓安全/编码规范 | `docs/development/` 对应文档 |
| 长期验证命令、重点回归映射、确定性测试纪律 | `docs/testing/verification.md` |
| 新的排障路径、取证点、症状判别条件 | `docs/troubleshooting/runbook.md` |
| 模块专属结构约束（平台层、Web 层） | 对应目录 `AGENTS.md` |
| 某个工作流的触发条件、操作步骤或阅读入口 | 对应 `.agents/skills/<name>/SKILL.md` |

**不能写**：

- 一次性过程产物：验收表、评审记录、临时实施批次与任务进度。
- 代码可推导的清单：完整字段表、枚举全集、默认值表、目录树、测试用例清单（用例名即清单）。
- 时效叙事：临时版本号、日期、人名、个人路径、无条件限制的实测耗时。
- 讨论过程：中间方案推演与反复试错（只保留最终边界与否决理由）。
- 复制：另一处正文的复制、把共享规范全文搬进 skill、跨 skill 引用。

**三问**（任一为「否」就不写）：机制/契约/规则真的变了吗？删掉这段后，后续无关读者会因此做错事吗？这段内容是否无法直接从代码或测试推导出来？

## 载体分工

| 层 | 载体 | 何时被读 | 只放 | 不放 |
| --- | --- | --- | --- | --- |
| L0 | 根 `AGENTS.md`（`CLAUDE.md` 为其软链） | 每次会话 | 仓库画像、按任务加载 skill 与模块 AGENTS 的入口、全仓跨层约定（每条一句、不带链接）、文档同步义务 | 单模块规则正文、长篇配方、代码清单 |
| L0′ | 模块 `AGENTS.md`（`CLAUDE.md` 为其软链） | 改动该模块时 | 该模块的依赖方向与结构约束正文 | 跨模块通用规范 |
| L1 | `.agents/skills/<name>/SKILL.md` | 按 description 触发 | 独立工作流：先读哪些 docs → 执行步骤 → 验证 → 汇报；只链接 `docs/` 与自身 `references/` | 其他 skill 的链接或名称；被两个及以上载体共享的正文（须下沉 `docs/`） |
| L2 | `docs/` | 被入口或 skill 指到时 | 事实源正文：架构不变量、对外契约、共享规范、验证与排障 runbook | 指向 skill 或 `AGENTS.md` 的链接；skill 名称；代码可推导清单 |
| L3 | `README.md` | 人类首次进入 | 项目介绍、架构概览、快速启动与常用命令 | 内部开发规则与细粒度不变量 |

## 引用方向与书写约束

- 允许的 Markdown 链接方向固定为四类：
  - 根 `AGENTS.md` → 模块 `AGENTS.md`、skill、`docs/`
  - 模块 `AGENTS.md` → `docs/`
  - skill → `docs/` 与自身 `references/`
  - `docs/` → `docs/`
- 禁止 skill 互引（含链接、路径或名称提及），禁止 `docs/` 链接或提及任何 skill，禁止 `docs/` 与 skill 反向链接 `AGENTS.md`。
- 同一事实只留一个正文；skill 引用共享规范时写一句风险摘要 + 具体节锚点链接，不复制规则全文。
- skill frontmatter 中 `name` 必须等于目录名；`description` 只写触发面与何时改本 SKILL。
- 新增或删除 skill 时，同步更新根 `AGENTS.md` 的入口链接；若模块新增 `AGENTS.md`，同步创建同目录相对软链 `CLAUDE.md -> AGENTS.md`。

## 提交前验证

1. 运行 `python3 scripts/check_docs.py`：校验相对链接与 `#anchor` 可达、反引号仓库路径存在、引用方向合法、无个人路径与隐藏控制字符、skill frontmatter 与入口路由完整、`CLAUDE.md` 与 `.claude/skills` 相对软链有效。
2. 运行 `python3 scripts/check_docs.py --stale`：逐条人工复核时效叙事词命中（规则原文引用除外）。
3. 运行 `./start test` 确认包含 `tests/test_docs_integrity.py` 在内的全量测试通过。
4. 最终汇报中明确写清受影响的事实源（或写明「文档影响检查：无需更新」）。
