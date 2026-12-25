# relic/web 开发须知

本目录提供 FastAPI 控制面路由、安全中间件与无构建静态前端（`relic/web/static/`）。
API 与 SSE 契约见 [扩展与协议契约](../../docs/protocol/contracts.md#web-api-与-sse-契约)，通用开发约束见 [开发规范](../../docs/development/conventions.md)。

## 安全中间件与路由边界

- 所有路由统一经 `relic/web/app_factory.py` 挂载并受 `relic/web/security.py` 保护：强制校验 `Host`、写操作（`POST`/`PUT`/`DELETE`）校验 `Origin`（若提供）与 `X-Relic: 1`、配置 `RELIC_ADMIN_TOKEN` 后所有 `/api/` 要求 `X-Admin-Token`。
- 唯一豁免 `Origin` / `X-Relic` / `X-Admin-Token` 的路径是 `POST /api/platforms/webhook/{bot_id}/events`，该路径由驱动与路由层的 `X-Webhook-Signature` / `Authorization: Bearer` 验签与时间戳窗口独立守卫，禁止扩大豁免面。
- 读取请求体必须使用 `read_json_bounded` / `read_raw_bounded` 以流式限制峰值内存（防 chunked transfer 绕过 `Content-Length`）。
- 重型 SQLite 扫描、语料导入、文件读写或模型探活在 async 路由中统一通过 `asyncio.to_thread` 卸载，不阻塞主事件循环（现有部分轻量注册表读取仍为同步调用，新增或改造 I/O 路径应优先卸载）。
- 角色设置保存必须走 `SettingsRepo.save_state` 的乐观锁（`rev`），冲突返回 HTTP 409，不静默覆盖。

## 静态前端约定

- 前端位于 `relic/web/static/`，采用原生 ES Module（`js/main.js`、`js/api.js`、`js/dom.js`、`js/policy.js`、`js/graph.js`、`js/tabs/`），不引入打包器或外部 CDN 脚本。
- 严格遵守 `Content-Security-Policy`（`script-src 'self'`、`frame-ancestors 'none'`）：禁止在 HTML 或模板字符串中写内联 `<script>` 或 `onclick=` 等内联事件属性，所有交互通过 DOM 事件绑定完成。
- 所有写请求统一经 `relic/web/static/js/api.js` 发送，确保自动附带 `X-Relic: 1` 与可选 `X-Admin-Token`。
- 不可信文本（聊天内容、群名、昵称、错误详情）一律使用 `textContent` 或转义渲染，禁止直接拼入 `innerHTML`。
