<p align="center">
  <img src="assets/hero-arasaka.svg" alt="RELIC v4.0 — Arasaka Biochip Program // Engram Runtime" width="100%" />
</p>

<p align="center">
  <strong>简体中文</strong> &nbsp;|&nbsp; <a href="README_EN.md">English</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/RELIC-v4.0-ffda38?style=flat-square&labelColor=111110" alt="RELIC v4.0" />
  <img src="https://img.shields.io/badge/Python-3.11+-9dbbff?style=flat-square&labelColor=111110" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Style-Pure%20Verbatim-77dfa8?style=flat-square&labelColor=111110" alt="Pure Verbatim" />
  <img src="https://img.shields.io/badge/Self--Hosted-Local%20First-cfb6ff?style=flat-square&labelColor=111110" alt="Local First" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-c4c3ba?style=flat-square&labelColor=111110" alt="MIT License" /></a>
</p>

<p align="center">
  <strong>“守护你的灵魂。” — 荒坂「Relic」生物芯片计划</strong><br />
  <em>"A thing of beauty — I know — will never fade away."</em>
</p>

---

> *“他们说，人死了就什么都不剩了。荒坂说，只要把神经突触扫进芯片，你就能在神舆里永生——哪怕只剩下一段被反复回放的意识印迹。”*
>
> 我知道有一种痛苦。。。远胜过死亡
>
> *“醒醒，武士。”*

**Relic v4.0** 是一个运行在你自己设备上的**纯原话聊天机器人与可视化控制台**。

以前的聊天机器人，不管怎么调人设，聊两句总有一股洗不干净的 **“AI 味”**。
既然怎么演都像假人——**那不如直接把某个活人「炼化」进芯片里算了。**

把 TA 的历史聊天记录倒进来，接上你的消息流。Relic **绝不替 TA 编造一个字**——大模型只负责在幕后读懂空气，从 TA 真实留下过的原话切片（以及表情包）里，翻出最应景的几句连发出去。

**AI 的脑子，套着真人的嘴。** 这种半人半鬼、像是在房间里搞「赛博招魂」的形态，不仅把 AI 味洗得一干二净，还会时不时冒出一种既熟悉又发毛的荒诞节目效果。

毕竟，它说出的每一个字，都是本人真的留下过的。

*See? I am real...*

---

## 为什么好玩？

| 特色 | 实际体验 |
| :--- | :--- |
| **零 AI 味，「炼化」本人原话** | AI **只挑不写**——绝不端腔作势、绝不胡编台词；哪怕模型忍不住想自己编一句，系统也会当场拦掉。 |
| **半人半鬼的节目效果** | 用大模型的理解力去调度真人的历史金句和表情包，既不复读、又能按真人节奏连发，常常接出意想不到的神回复。 |
| **每句神回复怎么来的，全程可回放** | 打开「实时追踪」，就能看到 AI 读了哪段对话、备选了哪几句原话、拦掉了哪句编造、最后为什么发了这一句。 |
| **多角色分房间随便管，随时能叫停** | 一个页面同时养好几个角色；每个房间可以单独挑模型、调活跃度；上线前可开「观察试跑」只看不发，右上角还有一键「**全局保险**」立刻全场静音。 |
| **数据全在本地** | 运行在自己的电脑或服务器上，打开浏览器就能操作；没开白名单的房间一条消息都不会留存。 |

---

## 控制台实录演示

> 以下为 Relic v4.0 真实暗色控制台录屏演示，使用虚构角色 **强尼铁手（Johnny Ironhand）** 与 **亚当剪子（Adam Scissors）**。

### 1. 实时追踪：看清每一句原话是怎么挑出来的

收到消息后，右侧会实时展开完整的决策过程：先核对候选句子是不是库里的原话、自动避开近期重复，再把选中的真实原话分条发送出去。点击任意节点都能直接查看明细。

<p align="center">
  <img src="assets/demo-monitor.gif" alt="Relic v4.0 真实暗色控制台实录 — 实时追踪与原话核对" width="100%" />
</p>

### 2. 多角色与分房间调度看板

不同角色、不同房间的模型可以分开配置——给重点房间指定更聪明的模型，其余房间直接跟随全局默认，切换即时生效，不用重启。

<p align="center">
  <img src="assets/demo-harness.gif" alt="Relic v4.0 真实暗色控制台实录 — 多角色与分房间调度看板" width="100%" />
</p>

---

## 架构方案

### 1. 总体架构与模块划分

Relic 采用**单进程多角色**架构，代码按单向依赖组织，整体分成四大块，底层由零外部依赖的 `relic.domain` 统一领域模型与扩展契约：

<p align="center">
  <img src="assets/architecture.svg" alt="Relic v4.0 总体架构与四大模块分层" width="100%" />
</p>

- **平台接入层（`relic.platforms`）**：将标准事件流、Generic Webhook 等不同消息通道协议归一为统一的入站事件与出站接口，接入新通道只需新增平台驱动，不改动核心逻辑。
- **运行时与本地存储（`relic.runtime` + `relic.storage`）**：在单进程事件循环内托管多个角色，负责单群到达序调度、定时合批、限流与停机门禁；持久化全部收敛到本地 SQLite（WAL）与角色独立目录，不引入外部数据库或消息队列。
- **决策管线与推理路由（`relic.pipeline` + `relic.providers`）**：离线构建去重原话库与人物记忆，在线执行全量语料「只挑不写」决策，并通过统一网关路由至 OpenAI 兼容 API 或可选的多 ACP Harness 进程池。
- **可观测与控制台（`relic.observability` + `relic.web` / `relic.cli`）**：提供全链路 Decision Trace、实时 SSE 事件流与零构建链原生 Web 控制台，保持 `./start` 单命令自托管。

---

### 2. 核心算法：全量语料「只挑不写」

Relic 不让模型自由续写人设台词，而是把「风格还原」转化为「在真实原话库中挑句」：

<p align="center">
  <img src="assets/pipeline.svg" alt="全量语料「只挑不写」核心算法链路" width="100%" />
</p>

- **离线建库**：解析多格式历史聊天记录，整理出带稳定短编号的去重原话库（`1..N`）、表情包白名单（`E1..EM`）和人物记忆档案。
- **在线挑句与双重核对**：在线不做词面预筛选，直接将全量去重原话送入模型上下文，由模型按「编号: 原句」挑出候选。服务端对每行执行**编号 + 原文双重核对**——命中则强制回填库内精确原句，两者皆失配（编造或幻觉）则直接丢弃并截断该候选后续句子，彻底守住纯原话边界。
- **避重、抽签与发前复核**：按频道独立执行四维避重（对方刚说、近期文字、近期表情包、并发在途），对合法候选加权抽签；外发前再在锁内做一次库内精确复核与并发占坑，随后按门禁逐条拟人连发。
- **模型能力依赖**：这套策略把语境理解与全库挑梗完全交给大模型完成，**非常依赖主模型的长上下文理解与精准挑句能力；当角色语料较多时，建议优先选用能力更强的主模型**。

---

### 3. 推理架构：动静分离组装与多 Harness 路由

为了兼顾全量语料的推理成本、多通道接入与线上稳定性，模型调用层围绕**动静分离**与**多 Harness 路由**展开：

<p align="center">
  <img src="assets/routing-harness.svg" alt="动静分离上下文与多 Harness 推理路由" width="100%" />
</p>

- **动静分离组装**：决策层产出统一的推理请求，将角色规则、全量原话与表情包白名单固化为带稳定指纹的**静态前缀**（利于跨频道复用前缀缓存），将本轮场景、近期对话、图片与本群避重列表放在**动态后缀**。
- **多 ACP Harness 持久会话池**：统一推理契约同时支持 OpenAI 兼容网关与可选的 ACP Harness 进程池（默认关闭，在隔离临时空目录运行并在协议层拒绝未授权工具调用）。业务会话事实始终由本地 `state.db` 持有，按 `(频道, Harness)` 维护持久会话：同 Harness 续轮仅发增量对话与新增避重；切换 Harness 时由本地自动重放语料与近期上下文完成无感接续。
- **轻量门控与六级降级**：主动插话可先走无语料、低成本的轻量门控判断是否值得开口；主力模型超时、报错、返回零有效候选或触发 30 分钟额度熔断时，沿 `主模型 → 快速 → 备用 → Relay → 本地字词匹配 → 随机原句（仅直连）` 顺次降级。

---

### 4. 工程边界与 AI 友好开发

- **面向 AI 友好开发的工程组织**：仓库按四层载体管理工程上下文，降低人工与 AI 协作时的理解与维护成本——根 [AGENTS.md](AGENTS.md)（同步软链为 `CLAUDE.md`）定义仓库画像与跨层红线，模块级 `AGENTS.md` 约束单层依赖方向，`.agents/skills/` 沉淀数据库迁移、平台接入、决策管线、排障与文档同步等任务工作流，[docs/](docs/architecture/overview.md) 维护唯一事实源，并由 `python3 scripts/check_docs.py` 与测试套件自动校验链接、路径与引用规范，防止文档漂移。
- **隔离、并发与可观测底线**：多角色共享单进程，通过「角色独立目录 + 平台/账号永久绑定 + 事件级 `self_id` 过滤 + `(chat, mid)` 复合主键」实现四层防串号，未开启白名单的频道零消息、零日志落盘；单群到达序状态机保证直连打断主动、叫停即时生效；全链路 Decision Trace 支持事后回放与观察模式零外发试跑。

> 深入阅读：[架构总览](docs/architecture/overview.md) · [决策管线与可观测性](docs/architecture/pipeline-and-observability.md) · [运行时与并发](docs/architecture/runtime-and-concurrency.md) · [扩展与协议契约](docs/protocol/contracts.md)

---

## 快速启动与常用命令

需要 Linux 或 macOS、Python 3.11+（`./start` 会自动初始化 `.venv` 并安装依赖）：

```bash
# 启动 Web 控制台与所有启用角色（默认监听 http://127.0.0.1:18785）
./start

# 无头/远程服务器启动
./start --no-open

# 运行全量模块化单元测试与并发/安全回归套件
./start test

# 显式执行本地 SQLite Schema 与配置版本迁移检查
./start migrate

# 命令行全量导入大体积聊天记录
./start import <bot_id> /path/to/chat.jsonl --speaker "user:12345678"

# 提炼/刷新角色人物记忆档案
./start profile <bot_id> --samples 480
```
