<p align="center">
  <img src="https://static.wikia.nocookie.net/cyberpunk/images/b/b3/Arasaka_Tower_Database_CP2077.png" alt="Arasaka Tower — Night City" width="100%" />
</p>

<h1 align="center">RELIC</h1>

<p align="center">
  <strong>“守护你的灵魂。” — 荒坂「Relic」生物芯片计划</strong><br />
  <em>"A thing of beauty — I know — will never fade away."</em>
</p>

<p align="center">
  自托管、单进程多账号的 QQ 纯原话记忆体（Engram）运行时<br />
  基于 <strong>FastAPI · asyncio · NapCat / OneBot v11 · OpenAI 兼容大模型</strong>
</p>

---

> *“他们说，人死了就什么都不剩了。荒坂说，只要把神经突触扫进芯片，你就能在神舆里永生——哪怕只剩下一段被反复回放的意识印迹。”*
>
> *“醒醒，武士。我们还有群聊要接。”*

在夜之城，**Relic** 是一块用来承载人类数字化意识（**Engram / 记忆体**）的实验性生物芯片；在你的本地服务器上，**Relic** 将一个真实群友的历史聊天记录刻录进本地记忆体，提炼出他的人格画像与语义索引，并在群聊中**严格只使用他本人真正说过的话**进行 2～5 句自然连发。

拒绝自由编造，拒绝塑料角色扮演。每一次回应，都来自本人真实留下的原话。

---

## 架构总览

### 1. 神舆多账号架构（Multi-Engram Runtime）

Relic 采用 **单进程 `asyncio` 异步运行时（FastAPI + Uvicorn）**，在一个服务进程内同时挂载多个独立的 QQ 角色记忆体，通过 **逻辑实例、本地存储、账号身份、NapCat 接入仓四层隔离** 保证多开互不串扰：

```mermaid
flowchart LR
  UI["Relic 深色控制台<br/>127.0.0.1:18785"] --> API["FastAPI 控制面 & 安全网关<br/>Host / Origin / X-Relic / CSP"]
  API --> BM["BotManager（单进程 asyncio 事件循环）"]

  subgraph ENGRAMS["多角色独立运行时（按 bot_id 隔离）"]
    direction TB
    B1["BotRuntime #1<br/>OneBotBridge · Bot · Engine · Vision<br/>data/role_a/ (panel.db · state.db · stickers)"]
    B2["BotRuntime #2<br/>OneBotBridge · Bot · Engine · Vision<br/>data/role_b/ (panel.db · state.db · stickers)"]
  end

  BM --> B1
  BM --> B2

  B1 <-->|"正向 OneBot v11 WS + HTTP"| N1["独立 NapCat 仓 #1<br/>独立 HOME / 端口 / Token"]
  B2 <-->|"正向 OneBot v11 WS + HTTP"| N2["独立 NapCat 仓 #2<br/>独立 HOME / 端口 / Token"]

  B1 & B2 --> LLM["共享模型网关（热更新）<br/>Chat / Vision / Embedding"]
```

- **单进程并发与生命周期锁**
  - `BotManager` 为每个 `bot_id` 维护独立的 `BotRuntime`（含正向 WebSocket 桥接 `OneBotBridge`、发送器 `OneBotSender`、状态机 `Bot`、决策引擎 `Engine`、识图器 `Vision` 与缓存 `Panel`）。
  - 角色的注册、启停、重连、删除、语料增强与人物记忆提炼均受 **per-bot `asyncio.Lock`** 串行保护，并引入单调递增的 **生命周期代际版本号（`epoch`）**——删除或重建角色时立即递增代际，任何在途后台写入在 SQLite `BEGIN IMMEDIATE` 事务内复核代际后自动中止，杜绝孤儿连接或迟到写入污染新角色。
- **四重防串号与数据隔离**
  - **目录隔离**：每个角色独占 `data/<bot_id>/`（`panel.db` 语料/语义卡/向量/人物记忆/冷却、`state.db` 群聊历史、`persona_memory.md` 可读人物档案、`stickers/` 表情包）。
  - **原子账号绑定**：`registry.db` 中的 `bot_accounts` 表记录 `bot_id ↔ self_id` 永久绑定关系；WebSocket 建连握手时在单个写事务中完成 `bind_identity` 校验，HTTP 同步群列表时同样核对绑定账号，防止切号导致语料混流。
  - **事件级账号过滤**：`Bot.receive()` 对每一条收到的 OneBot 事件强制校验 `event.self_id == self.self_id`，缺失或不匹配直接丢弃。
  - **跨群复合主键**：`state.db` 的 `messages` 与 `media` 表采用 `(chat, mid)` 复合主键，确保不同群出现相同消息 ID 时正文与图片引用完全隔离。
- **独立 NapCat 接入仓与 WebUI 扫码**
  - 通过 `setup_napcat.py` 与 `start-napcat.sh` 为每个角色分配独立的 `HOME`、`--user-data-dir`、`NAPCAT_WORKDIR`、WebUI / WS / HTTP 端口及随机 Token，并在拉起 QQ 进程前清理模型密钥环境变量。
  - 控制台顶部内置 **NapCat WebUI 状态巡检与网页扫码登录**（实时二维码 SVG 渲染、刷新二维码、快速登录列表），支持多角色各自独立登录与上下线。
- **共享热更新模型网关**
  - 所有角色共享一份可热更新的 OpenAI 兼容配置（对话模型、可选视觉识图模型、可选语义向量模型），更换 API 域名/端口时强制阻止复用旧 Key。

---

### 2. 核心算法：纯原话记忆体决策管线

Relic 的核心算法由 **离线刻录索引**、**神经上下文装配** 与 **三阶段在线推理（意图规划 → 五路召回与分层 MMR → 工具选句与删句审稿）** 组成，确保角色“知道自己是谁、听懂群里在聊什么、只说自己说过的话、且不复读”：

```mermaid
flowchart TD
  MSG["群聊事件 / 被 @ / 引用回复"] --> CTX["1. 神经上下文装配<br/>12-36 条活跃窗口 + 相对时间 + get_msg 引用回溯 + Kiroshi 识图标签"]
  CTX --> PLAN["2. 意图检索规划（Plan / HyDE）<br/>输入最近 16 条 + quoted_message + persona_memory<br/>输出 reply_intent · mood · 2-4 条 HyDE 短句 · response_act"]
  PLAN --> RECALL["3. 五路混合召回（RRF, k=60）<br/>HyDE(1.0) · 向量(0.90) · 12类动作桶(0.85) · 原句与引用(0.35) · 条件探索(0.10)"]
  RECALL --> MMR["4. 质量加权 · 3h 跨群冷却 · 200 候选分层 MMR<br/>短反应锚点 10% · HyDE 43% · 动作桶 27% · 原生连发 17%"]
  MMR --> DECIDE["5. 严格 Function Calling 选句（Decide）<br/>仅允许 reply_with_corpus(2-5 IDs) / send_sticker / stay_silent"]
  DECIDE --> CRITIC["6. 只删不改审稿（Deletion-Only Critic）<br/>结合最近 8 条 + 引用 + 识图复核连贯性，剔除跑偏句"]
  CRITIC --> SEND["7. 逐条连发与原子记账<br/>首条引用原消息 · 间隔 0.85s · 发送成功后写入 3h 跨群冷却"]
```

#### ① 离线刻录与语义索引（Engram Indexing）
- **双模式语料解析**：自动识别 QQ TXT / OneBot JSON / JSONL / CSV / TSV。多人聊天提取「他人前文 → 本人回复」对话对（`pairs`）；纯单人发言记录走 `solo` 模式，严禁将本人相邻两句误配为触发语。
- **倒排索引与原生连发图谱**：入库时构建中英文词项倒排表 `corpus_terms`；同时按 `(batch_id, speaker)` 扫描 25 秒内连续发送的 2～5 条完整短句，构建原生连发缓存 `burst_map`（自动剔除过短残片与孤立看图指代）。
- **人物记忆档案（Persona Memory）**：跨全库均匀分层抽样代表性发言（默认 480 条），通过 Map-Reduce 分批提炼并综合为结构化档案（`summary`、`traits`、`style`、`interests`、`catchphrases`），同步落盘至 `panel.db` 与 `persona_memory.md`。
- **可选语义卡片与向量索引**：支持对全库或新增语料异步生成语义卡片（`intents`、`emotions`、`topics`、`synthetic_triggers`，写入倒排索引参与召回）与单位化 Float32 语义向量（按供应商 Origin + 模型名隔离键），后台自动标注支持 1 分钟～6 小时指数退避重试。

#### ② 神经上下文装配与并发调度（Context & Turn State Machine）
- **动态活跃窗口**：`state.db` 持久保存白名单群的完整本地历史。每次触发时以目标消息为锚点固定置于 `rows[-1]`，向前抽取 12～36 条上下文（最近 12 条无条件保留，超出后遇 >2 小时静默断层自动止步），并为超过 2 分钟的历史消息标注相对时间（如 `[5分钟前]`）。
- **跨重启引用回溯（`get_msg`）**：若被引用消息不在本地，自动调用 NapCat `get_msg` 拉取原消息并校验群归属；回溯记录以 `is_backfilled=1` 标记隔离，既能供上下文与识图使用，又不污染自动收集的真实前文。长引用采用首尾保留截断（Head+Tail Clipping），保留开篇语境与结尾转折/提问。
- **结构化上下文一致透传**：规划（16 条）、选句（36 条）、审稿（8 条）三阶段统一接收干净的 `messages`、`reply_to`、`quoted_message`、`image_tags` 与相对时间，避免位置编号漂移；人物记忆置于结构化数据字段中，与系统指令边界隔离。
- **到达序状态机与毫秒响应**：每个群维护单调 `arrival_seq`、`direct_seq` 与 `stop_seq`。被 `@` / 引用机器人 / 点名时 `0.2s` 快速响应，立刻取消在途主动轮次；双未知引用并发回溯严格按原始到达序裁决，叫停指令不会被旧回溯绕过；单条气泡一旦进入发送与记账阶段即受原子保护，不会因取消丢失发送记录或漏记冷却；无关群友的普通插话不会打断直连回复。

#### ③ 阶段一：意图检索规划（Retrieval Planning / HyDE）
在接触任何候选原话之前，模型先读懂当前对话、引用消息、视觉标签与人物记忆，独立构思“换作这个角色本人此刻会怎么接话”，输出结构化 JSON：
- `reply_intent`：一句话概括想表达的核心意思；
- `mood`：当下的自然情绪与口吻；
- `queries`：2～4 句简短口语化的 **HyDE 假设回复**（分别覆盖开头直觉反应、补充调侃与收尾追问）；
- `response_act`：1～3 个回应动作类别，映射到 12 个本地动作桶（`self_mock` 自嘲、`roast` 吐槽、`envy` 羡慕、`praise` 夸赞、`shock` 震惊、`agree` 赞同、`deny` 否认、`comfort` 安慰、`question` 追问、`clarify` 解释、`resign` 摆烂、`playful` 玩梗）。

#### ④ 阶段二：五路混合召回、冷却过滤与 200 候选分层 MMR
- **五路 RRF 融合（`RRF_K = 60`）**：
  1. **HyDE 语义短句路（权重 `1.0`）**：用规划出的假设回复在原话与语义卡片倒排索引中执行 BM25 检索；
  2. **语义向量路（权重 `0.90`）**：配置向量模型并建有索引时，流式扫描单位向量计算余弦相似度；
  3. **12 类动作桶路（权重 `0.85`）**：零模型成本本地召回符合 `response_act` 的自包含短句，结合使用频次衰减与分层随机化，防止少数金句垄断；
  4. **原句与显式引用路（权重 `0.35`）**：直接匹配当前提问与被引用原句（`quoted_text`）；
  5. **条件探索路（权重 `0.10`）**：仅当候选与当前情绪/话题/动作有明确信号交集时引入低频新鲜语料，避免随机噪声。
- **本地质量乘子 & 防复读机制**：
  - 降权残缺断句、孤立指代与简单复读用户原话的回声候选（`_is_solo_echo`），加权高表现力短句、动作命中句与原生连发。
  - **跨群 3 小时硬冷却（`COOLDOWN = 10800s`）**：同一角色在任意群发过的原话 3 小时内全局不可再用，并叠加频次平滑衰减 `1 / (1 + 0.65 × use_count)`。
- **200 候选分层贪心 MMR（`λ = 0.68`）**：按配额组合高密度候选池——约 **10% 短反应锚点**、**43% HyDE 精准匹配**、**27% 动作桶接梗**、**17% 原生连发** 及余量补齐，每步通过词项 Jaccard 冗余惩罚确保 200 条候选语义丰富、不扎堆重复。

#### ⑤ 阶段三：严格纯原话 Function Calling 与删句审稿
- **纯原话工具沙箱**：决策阶段仅向模型开放有限工具——`reply_with_corpus(ids)`（强制 2～5 个互不重复的真实候选编号）、可选的 `send_sticker(id)`（仅开启表情包开关时暴露）以及 `stay_silent()`。任何模型直接输出的散文正文一律拒收，确保发进群的每一个字都 100% 源自语料库原话。
- **只删不改审稿（Deletion-Only Critic）**：将候选原话连成整段放回最近 8 条对话、引用消息与识图标签中通读复核，专门揪出凭空引入无关事件/人物/背景的句子并按原序删去（`revise`）；若删后不足 2 条自然连贯的话则整轮静默（`reject`）。
- **逐条发送与冷却落盘**：群聊首条气泡附带 `reply` 引用原消息，后续气泡间隔 `0.85s` 依次发送；发送前热复查白名单、观察模式与表情包总开关，每条发送成功后立即写入 `state.db` 与跨群 3 小时冷却表。

---

### 3. 辅助义体：白名单、光学义眼、表情包与实时采集

- **黑墙严格群白名单（Strict Whitelist）**：所有群默认关闭，只有显式加入 `enabled_groups` 的群才会记录历史、执行自动收集与发言；支持一键从 NapCat 同步群列表或手填群号放行。支持「观察模式 / 正式开口」一键切换，观察模式下零消息外发。
- **歧路司光学义眼（Vision）**：配置视觉模型后自动识别直发或被引用的图片，输出严格受限于中文安全标签白名单（防截图内嵌提示词注入），并将 `image_tags` 透传给规划、选句与审稿。
- **按需表情包模块（Opt-in Stickers）**：按角色提供独立的 `stickers_enabled` 总开关（默认关闭），支持本地上传与缩略图预览。
- **实时纯文本采集（Auto-Collect）**：每个角色可配置最多 20 个目标 QQ 号，在白名单群内自动捕获其新纯文本发言（严格过滤图片、表情、卡片、音视频、链接与控制指令），去重入库并可配合后台增量自动语义标注。

---

## 接入终端（快速启动）

需要 Linux 或 macOS、Python 3.11+（`./start` 会自动创建 `.venv` 并安装依赖）：

```bash
./start
```

服务默认监听 `http://127.0.0.1:18785`，直接打开浏览器即可进入 **Relic** 深色多角色控制台。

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

想在同一进程里同时运行多个不同人格的 Relic 角色，只需 5 步：

1. **拉起独立 NapCat 接入仓**（为新角色指定独立 `bot_id` 与端口，自动隔离目录与随机 Token）：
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
4. **导入语料 & 刻录人物记忆**：在「语料 & 人物记忆」页导入聊天记录（超过 10 MB 使用 `./start import <bot_id> ...`），一键点击「更新人物记忆」并按需开启新增语料自动标注。
5. **配置白名单并上线**：保持「观察模式」，在「群白名单 & 规则」中同步群列表并只打开目标群；在「试聊沙盒」（支持模拟引用某条消息）验证语气与召回效果后，再切换为「正式开口」。

---

## 黑墙与数据边界（Security & Storage）

- 所有神经印迹与运行状态仅保存在本地 `data/` 目录（`0700` / `0600` 权限）：
  - `data/registry.db`：多角色注册表、QQ 账号绑定记录、NapCat 连接配置与共享 API 配置。
  - `data/<bot_id>/panel.db`：白名单、表情包开关、自动收集规则、全量语料库、倒排索引、语义卡片、向量索引、人物记忆与 3 小时跨群冷却表。
  - `data/<bot_id>/persona_memory.md`：可读的本地人物记忆镜像档案。
  - `data/<bot_id>/state.db`：白名单群完整本地聊天历史与媒体引用缓存（`(chat, mid)` 复合主键隔离）。
- 默认仅绑定 `127.0.0.1:18785`（可在 `.env` 中通过 `RELIC_PORT` 调整）。接口强制校验 `Host` / `Origin` / `X-Relic` 自定义头与严格 CSP，媒体下载执行域名白名单、公网 IP 校验与重定向限跳，并支持通过 `RELIC_ADMIN_TOKEN` 开启额外 `X-Admin-Token` 鉴权。请勿将无鉴权控制台直接暴露在公网。
