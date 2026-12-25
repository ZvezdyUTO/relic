<p align="center">
  <img src="https://static.wikia.nocookie.net/cyberpunk/images/b/b3/Arasaka_Tower_Database_CP2077.png" alt="Arasaka Tower — Night City" width="100%" />
</p>

<h1 align="center">RELIC</h1>

<p align="center">
  <strong>“守护你的灵魂。” — 荒坂「Relic」生物芯片计划</strong><br />
  <em>"A thing of beauty — I know — will never fade away."</em>
</p>

<p align="center">
  自托管、单进程多角色的 QQ 纯原话记忆体（Engram）运行时<br />
  基于 <strong>FastAPI · asyncio · NapCat / OneBot v11 · OpenAI 兼容大模型</strong>
</p>

---

> *“他们说，人死了就什么都不剩了。荒坂说，只要把神经突触扫进芯片，你就能在神舆里永生——哪怕只剩下一段被反复回放的意识印迹。”*
>
> *“醒醒，武士。我们还有群聊要接。”*

在夜之城，**Relic** 是一块用来承载人类数字化意识（**Engram / 记忆体**）的实验性生物芯片；在你的本地服务器上，**Relic** 做着一件更克制、也更真实的事：

**把一个真实群友的历史聊天记录刻进本地数据库，提炼出他的人格印迹，但绝不让大模型替他“瞎编台词”——每一次开口，都只从他自己真正说过的话里挑选 2～5 句自然连发。**

不造塑料假人，不玩拙劣角色扮演。他以前怎么吐槽、怎么自嘲、怎么接梗，插上芯片之后，依然只用他自己的声音说话。

---

## 核心义体与协议

### 1. 神舆多槽位架构（Multi-Engram Runtime）
- **单进程异步多开**：单个 FastAPI + Uvicorn 进程内通过 `asyncio` 并发托管多个 Relic 角色，彻底告别多进程冗余开销。
- **记忆体物理隔离**：每个角色独占 `data/<bot_id>/` 目录（`panel.db` 语料/语义卡/向量/人物记忆/冷却、`state.db` 完整本地聊天历史、`persona_memory.md` 可读人物档案、`stickers/` 表情包目录），不同记忆体之间语料、白名单、连接状态与冷却严格隔离，防止“人格覆写”。
- **独立接入仓**：内置 `setup_napcat.py` 与 `start-napcat.sh`，支持为不同角色拉起完全隔离的 NapCat 实例，控制台顶部集成 **NapCat WebUI 状态巡检与网页扫码登录**。

### 2. 灵魂印迹与纯原话协议（Zero-Hallucination Engram）
- **人物记忆刻录（Persona Memory）**：导入聊天记录后，一键跨全库分层抽样，经 Map-Reduce 提炼该人物的 **画像、性格标签、说话节奏、关注圈子与高频口癖**，持久化写入 `panel.db` 与可读的 `data/<bot_id>/persona_memory.md`。
- **五路混合召回 + 200 候选分层去重**：每轮对话先结合上下文与人物记忆规划回复意图（`reply_intent`）、语气（`mood`）、HyDE 检索短句与回应动作类别（`response_act`），再通过 **HyDE / 12 类回应动作桶 / 可选语义向量 / 原句与引用触发 / 条件探索** 五路 RRF 融合，结合 **跨群 3 小时防复读冷却** 与分层 MMR 筛出最多 200 条高质量候选原话。
- **严格工具选句 & 删句复核**：对话模型被锁定在 Function Calling 沙箱内，只能调用 `reply_with_corpus(ids)`（按顺序连发 2～5 条历史原话）、可选的 `send_sticker(id)` 或 `stay_silent()`，**任何自由生成的模型散文都绝不会发进 QQ 群**；发送前由审稿阶段做“只删不改”的语境连贯性复核。

### 3. 神经直连上下文与引用回溯（Full-History Context）
- **完整本地历史**：`state.db` 以 `(chat, mid)` 复合主键持久留存白名单群的完整聊天记录（不再 14 天强清），按对话间隔动态抽取 12～36 条活跃上下文并附相对时间标尺。
- **跨重启引用回溯**：遇到引用历史消息或服务重启前的消息时，自动调用 NapCat `get_msg` 拉取原消息（严格校验群边界），将结构化 `quoted_message` 同步注入规划、选句与审稿全流程；哪怕群友只引用了机器人旧消息而未 `@`，也会自动识别为直连对话。
- **毫秒级响应 `@`**：被 `@` / 被引用 / 被点名时 `0.2s` 快速接管并立刻取消在途主动插话，普通群友的无关水群不会打断正在生成的直连回复。

### 4. 歧路司光学义眼与可选表情包模块（Kiroshi Optics & Stickers）
- **视觉识图（Vision）**：配置视觉模型后，自动解析群友直发或被引用的图片，经严格白名单标签过滤（防止截图内嵌文字进行提示词注入），让记忆体真正“看得见”图里在聊什么。
- **表情包独立开关（默认关闭）**：按角色手工启停表情包库；关闭时彻底隐藏 `send_sticker` 工具并在发送前热复查，确保每一轮都把机会留给纯原话。

### 5. 黑墙白名单与静默观测（Blackwall Whitelist & Observe Mode）
- **默认全封锁**：所有群默认关闭，**只有你在控制台显式加入白名单（`enabled_groups`）的群**，才会记录上下文、执行自动收集或允许发言；支持一键从 NapCat 同步群列表或手填群号放行。
- **观察模式 / 正式开口**：支持随时一键切换。观察模式下静默积累上下文并可照常收集语料，**严格保证零消息外发**（含群聊与私聊）。

### 6. 实时神经采集与增量刻录（Live Auto-Collect & Auto-Cards）
- **群聊纯文本自动收集**：每个角色可追踪最多 20 个目标 QQ 号，自动在白名单群内捕获其新的纯文本发言（严格过滤图片、表情、卡片、音视频、链接与控制指令），去重入库。
- **后台增量语义卡**：按需开启「自动标注此后新增的语料」后，后台每 10 秒扫描一次新入库发言，调用当前对话模型补全意图、情绪、话题与模拟触发语，临时失败按指数退避（1 分钟～6 小时）自动重试。

---

## 接入终端（快速启动）

需要 Linux 或 macOS、Python 3.11+（`./start` 会自动创建 `.venv` 并安装依赖）：

```bash
./start
```

服务默认监听 `http://127.0.0.1:18785`，直接打开浏览器即可进入 **Relic** 深色多角色控制台（无一次性登录链接门槛）。

### 常用指令

```bash
# 无头/远程服务器启动（配合 SSH 端口转发：ssh -N -L 18785:127.0.0.1:18785 user@host）
./start --no-open

# 运行离线单元测试套件
./start test

# 命令行全量导入超大聊天记录（支持 QQ TXT / OneBot JSON / JSONL / CSV / TSV）
./start import <bot_id> /path/to/chat.jsonl --speaker "qq:12345678"

# 仅导入到独立未联网离线语料目录（不写入 registry.db）
./start import role1 /path/to/chat.jsonl --mode solo --offline-dir data/offline-corpus/role1

# 从该角色语料库提炼/刷新本地人物记忆档案（写入 panel.db 与 persona_memory.md）
./start profile <bot_id> --samples 480
```

---

## 刻录新记忆体（多开部署指南）

想在同一进程里同时唤醒第二、第三块不同人格的 Relic 芯片，只需 5 步：

1. **拉起独立 NapCat 接入仓**（每个非默认 `bot_id` 自动隔离到 `data/napcat-instances/<bot_id>/`，独立端口与 Token）：
   ```bash
   RELIC_NAPCAT_BOT_ID=silverhand \
   RELIC_NAPCAT_BOT_NAME="银手" \
   RELIC_NAPCAT_WEBUI_PORT=6200 \
   RELIC_NAPCAT_WS_PORT=18788 \
   RELIC_NAPCAT_HTTP_PORT=18789 \
   ./start-napcat.sh
   ```
2. **注册新角色并扫码上线**：在控制台左侧点击「+ 新建角色」，填入角色 ID、名称及 NapCat WS / HTTP / WebUI 地址与 Token，随后在顶部状态条扫码登录 QQ。
3. **接入模型接口**：点击左侧「模型与 API」，填写 OpenAI 兼容接口的 Base URL、API Key、对话模型，按需配置视觉识图模型与语义向量模型，保存即热生效。
4. **导入语料 & 刻录人物记忆**：在「语料 & 人物记忆」页导入聊天记录（超过 10 MB 建议用 `./start import <bot_id> ...`），一键点击「更新人物记忆」并按需开启新增语料自动标注。
5. **通过黑墙放行**：保持「观察模式」，在「群白名单 & 规则」中同步群列表并只打开目标群；在「试聊沙盒」（支持模拟引用某条消息）确认语气到位后，再切换为「正式开口」。

---

## 黑墙与数据边界（Security & Storage）

- 所有神经印迹与运行状态均仅保存在本地 `data/` 目录（`0700` / `0600` 权限）：
  - `data/registry.db`：多角色注册表、QQ 账号绑定防串号记录、NapCat 连接配置与共享 API 配置。
  - `data/<bot_id>/panel.db`：白名单、表情包开关、自动收集规则、全量语料库、倒排索引、语义卡片、向量索引、人物记忆与 3 小时跨群冷却表。
  - `data/<bot_id>/persona_memory.md`：可读的本地人物记忆镜像档案。
  - `data/<bot_id>/state.db`：白名单群完整本地聊天历史与媒体引用缓存（`(chat, mid)` 复合主键隔离）。
- 默认仅绑定 `127.0.0.1:18785`（可在 `.env` 中通过 `RELIC_PORT` 调整，兼容旧 `TUNER_*` 环境变量）。接口强制校验 `Host` / `Origin` / `X-Relic` 自定义头与严格 CSP，并支持通过 `RELIC_ADMIN_TOKEN` 开启额外 `X-Admin-Token` 鉴权。请勿将无鉴权控制台直接暴露在公网。
