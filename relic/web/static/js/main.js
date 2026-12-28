import { applyBotPatch, initAccount, showGatewayAccount } from "./account.js";
import { confirmAction, initControls } from "./controls.js";
import { lastTab, lastView, onlineFirst, panelId, rememberApi, rememberTab, roleOnline } from "./navigation.js";
import {
  authCancelled,
  botApi,
  current,
  getActiveSession,
  initAuthDialog,
  nextSeq,
  request,
  resetAuthCancelled,
  run,
  setActiveSession,
} from "./api.js";
import { $, badge, button, dot, feedback, format, formData, node, onSubmit, qqRe, toast } from "./dom.js";
import { napOnline, nextNapPollDelay, nextOverviewPollDelay } from "./nap-login.js";
import { refreshRoleAvatars, roleAvatar, syncPersonaAvatar } from "./role-avatar.js";
import { initMemory, paintMemoryControls } from "./tabs/memory.js";
import { initModels, refreshHarness, startModelStream, stopModelStream } from "./tabs/models.js";
import { initMonitor, refreshMonitorAll, startMonitorStream, stopMonitorStream } from "./tabs/monitor.js";
import { buildBotPayloadFromForm, initRules, syncPlatformFieldGroups, validateConnectionForm } from "./tabs/rules.js";
import { chatHint, initChat } from "./tabs/sandbox.js";
import { initStickers, paintStickers } from "./tabs/stickers.js";

const workspaceTemplate = $("botView").cloneNode(true);
let overviewSeq = 0, latestOverviewTicket, overviewTimer;
let bots = [], config = {}, apiDirty = false, apiBusy = false, creating = false;

initControls();
initAuthDialog();

function menu(open) {
  document.body.classList.toggle("menu", open);
  $("menu").setAttribute("aria-expanded", open);
}
$("menu").onclick = () => menu(true);
$("closeMenu").onclick = $("shade").onclick = () => menu(false);
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !e.target.closest("dialog")) menu(false); });

async function canLeave() {
  const session = getActiveSession();
  if (session?.groupSaving && !await session.groupSaving) return false;
  if (session !== getActiveSession()) return false;
  if (session?.saving || session?.harnessBusy || apiBusy || creating) { toast("请等待保存完成"); return false; }
  if (!(session?.dirty || session?.connectionDirty || session?.webDirty || session?.harnessDirty || apiDirty)) return true;
  const discard = await confirmAction("有未保存的更改。放弃这些更改并离开吗？", {
    title: "离开当前页面", confirmLabel: "放弃更改", signal: session?.controller.signal,
  });
  return discard && session === getActiveSession() && !session?.groupSaving &&
    !session?.saving && !session?.harnessBusy && !apiBusy && !creating;
}

window.addEventListener("beforeunload", (e) => {
  const session = getActiveSession();
  if (session?.dirty || session?.groupSaving || session?.saving || session?.connectionDirty || session?.webDirty || session?.harnessDirty || apiDirty || creating) {
    e.preventDefault();
    e.returnValue = "";
  }
});

function clearTimers(s) {
  clearTimeout(s?.napTimer);
  clearTimeout(s?.searchTimer);
  clearTimeout(s?.platformStatusTimer);
  if (s) s.platformStatusTimer = null;
  stopModelStream(s);
  stopMonitorStream(s);
}

function navigate(view, id = "") {
  const prev = getActiveSession();
  clearTimers(prev);
  prev?.controller.abort();
  prev?.observer?.disconnect();
  const s = {
    view,
    id,
    seq: nextSeq(),
    controller: new AbortController(),
    path: "bots/" + encodeURIComponent(id),
    tab: "monitor",
    napSeq: 0,
    turn: 0,
    fileSeq: 0,
    previewSeq: 0,
    corpusSeq: 0,
    images: new Map(),
    names: new Map(),
  };
  setActiveSession(s);
  menu(false);
  $("botView").replaceWith(workspaceTemplate.cloneNode(true));
  $("apiForm").reset();
  $("apiModels").replaceChildren();
  apiDirty = false;
  $("apiDraft").textContent = "";
  feedback("apiMsg");
  $("shared").hidden = view !== "api";
  $("launch").hidden = view !== "empty";
  $("problem").hidden = $("savebar").hidden = $("roleActions").hidden = true;
  $("roleTitle").textContent = view === "api" ? "模型与接入" : "Relic";
  $("identity").textContent = view === "api" ? "全局设置 · 所有角色共享" : view === "empty" ? "多平台角色控制台 · 炼化原话与 AI 直回" : "正在加载角色…";
  $("toast").textContent = "";
  window.scrollTo(0, 0);
  renderRoles();
  return s;
}

function problem(text, retry) {
  $("problem").hidden = false;
  $("problem").replaceChildren(node("span", text + "  "), button("重试", () => {
    resetAuthCancelled();
    retry();
  }, "thin"));
}

const tone = (bot) => roleOnline(bot) ? "good" : bot.active ? "warn" : "";
const roleStatus = (bot) => bot.connected && !roleOnline(bot) ? "离线" : bot.status;
const platformShort = (p) => p === "generic_webhook" ? "Webhook" : "事件流";

function renderRoles() {
  const session = getActiveSession();
  $("roleCount").textContent = String(bots.length).padStart(2, "0");
  $("navApi").setAttribute("aria-current", session?.view === "api");
  $("modelDot").className = config.ready || config.harness?.enabled ? "dot good" : "dot";
  const list = $("roles");
  const existing = new Map([...list.children].map(el => [el.dataset.botId, el]));
  // Rank on first paint only. A reconnect must not move another role under the pointer.
  for (const bot of existing.size ? bots : onlineFirst(bots)) {
    const id = bot.bot_id;
    const avatar = roleAvatar(bot);
    let role = existing.get(id);
    if (!role) {
      role = button(null, () => selectRole(id), "role");
      role.dataset.botId = id;
      const info = node("div", null, "grow");
      info.append(node("strong"), node("small", null, "num"), node("small"));
      role.append(avatar, info);
      list.append(role);
    } else if (role.firstElementChild !== avatar) {
      role.firstElementChild.replaceWith(avatar);
    }
    existing.delete(id);
    const selected = String(session?.id === id);
    if (role.getAttribute("aria-current") !== selected) role.setAttribute("aria-current", selected);
    const platform = platformShort(bot.platform);
    const title = `${bot.name} · ${platform} · ${roleStatus(bot)}`;
    if (role.title !== title) role.title = title;
    const [name, ident, stats] = role.lastElementChild.children;
    const account = platform + " " + (bot.self_id || "待绑定");
    const mode = bot.reply_mode === "ai" ? (bot.allow_harness_tools ? "AI 直回 · Agent" : "AI 直回")
      : format(bot.corpus_total) + " 条语料";
    const counts = format(bot.enabled_group_count) + " 个会话 · " + mode;
    if (name.textContent !== bot.name) name.textContent = bot.name;
    if (ident.textContent !== account) ident.textContent = account;
    if (stats.textContent !== counts) stats.textContent = counts;
  }
  for (const stale of existing.values()) stale.remove();
}

function header(s) {
  const bot = s.bot;
  $("roleTitle").textContent = bot.name;
  s.refreshPersonaName?.();
  syncPersonaAvatar(bot);
  const plat = platformShort(bot.platform);
  $("identity").replaceChildren(
    dot(tone(bot)),
    node("span", [roleStatus(bot), bot.self_id ? `${plat} ${bot.self_id}` : `${plat} 待识别`, s.id].join(" · "))
  );
  if (s.saved.reply_mode === "ai") {
    $("identity").append(node("span", s.saved.allow_harness_tools ? "AI Agent" : "AI 直回", "identity-mode"));
  }
}

function paintModeTabs(s) {
  const ai = s.saved.reply_mode === "ai";
  $("memoryTabLabel").textContent = ai ? "人格与记忆" : "人物记忆";
  s.tabs.find(b => panelId(b) === "corpus").hidden = ai;
  if (ai && s.tab === "corpus") showTab(s, "memory");
}

function patchRole(s, patch) {
  overviewSeq++;
  applyBotPatch(s, patch);
  const item = bots.find((b) => b.bot_id === s.id);
  if (item) Object.assign(item, patch);
  header(s);
  if ("reply_mode" in patch) paintModeTabs(s);
  renderRoles();
}

async function overview(preferredId) {
  clearTimeout(overviewTimer);
  const ticket = latestOverviewTicket = ++overviewSeq;
  try {
    const result = await request("overview");
    if (ticket !== overviewSeq) return;
    const changed = JSON.stringify(result.bots) !== JSON.stringify(bots);
    bots = result.bots;
    config = result.api;
    $("version").textContent = "v" + result.version;
    $("serverDot").className = "dot good";
    $("serverState").textContent = "服务在线";
    $("modelDot").className = config.ready || config.harness?.enabled ? "dot good" : "dot";
    if (changed) renderRoles();
    refreshRoleAvatars(bots);
    const session = getActiveSession();
    if (preferredId || !session || (session.view === "empty" && bots.length)) {
      const target = preferredId ? { id: preferredId } : lastView(bots);
      if (target.view === "api") $("navApi").click();
      else if (target.id) selectRole(target.id, true);
      else navigate("empty");
    } else if (session.view === "api") {
      paintConfig(config);
    } else if (session.bot) {
      const bot = bots.find((item) => item.bot_id === session.id);
      if (bot) {
        const online = roleOnline(bot);
        const cameOnline = !roleOnline(session.bot) && online;
        const boundAccount = !session.bot.self_id && Boolean(bot.self_id);
        applyBotPatch(session, bot);
        if (online) {
          session.fastOverviewUntil = 0;
          session.napLoginSynced = false;
        }
        if (cameOnline) session.invalidateRooms();
        if (cameOnline || boundAccount) refreshNap(session);
        header(session);
        session.refreshSettings?.();
        if (session.tab === "rules") session.refreshRooms?.();
        if (changed) session.refreshPeerShortcut();
        paintMemoryControls(session, config);
      } else {
        problem("当前角色已被移除。", () => bots.length ? selectRole(bots[0].bot_id) : navigate("empty"));
      }
    }
  } catch (e) {
    if (ticket !== overviewSeq) return;
    $("serverDot").className = "dot warn";
    $("serverState").textContent = "连接中断";
    if (!getActiveSession() || authCancelled) problem(e.message, () => overview(preferredId));
  } finally {
    // 本地配置更新可以使快照失效，最新的请求仍要继续轮询。
    if (ticket === latestOverviewTicket && !authCancelled && !document.hidden) {
      overviewTimer = setTimeout(() => overview(), nextOverviewPollDelay(getActiveSession()?.fastOverviewUntil));
    }
  }
}

function initPlatformMenu(s) {
  const panel = $("nap"), trigger = $("monitorNapToggle");
  if (!("popover" in panel)) return;
  panel.popover = "auto";
  const position = () => {
    const rect = trigger.getBoundingClientRect();
    panel.style.setProperty("--nap-center", (rect.left + rect.width / 2) + "px");
    panel.style.setProperty("--nap-top", (rect.bottom + 10) + "px");
  };
  const observer = new ResizeObserver(position);
  const stop = () => {
    observer.disconnect();
    window.removeEventListener("resize", position);
  };
  panel.addEventListener("beforetoggle", event => {
    if (event.newState !== "open") return stop();
    position();
    observer.observe(trigger);
    observer.observe(trigger.closest("header"));
    window.addEventListener("resize", position);
    refreshNap(s);
  });
  s.controller.signal.addEventListener("abort", stop, { once: true });
}

function clearNapLogin(s) {
  $("napLogin").hidden = true;
  $("qr").removeAttribute("src");
  $("quickLogins").replaceChildren();
  s.quickKey = "";
}

function initPlatformBar(s) {
  clearNapLogin(s);
  const isWebhook = s.bot.platform === "generic_webhook";
  $("monitorNapToggle").title = "";
  $("monitorNapToggle").querySelector(".track-check").textContent = "待检查";
  $("platformLabel").textContent = isWebhook ? "Webhook 通道" : "事件流网关";
  $("webForm").hidden = isWebhook;
  $("restartNap").hidden = isWebhook;
  $("webhookEndpointHint").hidden = !isWebhook;
  if (isWebhook) {
    $("webhookEndpointHint").textContent = `入站事件推送端点：POST ${location.origin}/api/platforms/webhook/${s.id}/events （支持 X-Webhook-Signature: sha256=... 或 Authorization: Bearer <密钥>）`;
  }

  function fillWeb() {
    const fields = $("webForm").elements;
    fields.webui_url.value = s.bot.webui_url || "";
    fields.webui_token.value = "";
    fields.webui_token.placeholder = s.bot.has_webui_token ? "已设置，留空保留" : "选填";
    fields.webui_token.disabled = $("clearWeb").checked = false;
    s.webDirty = false;
  }
  s.fillWeb = fillWeb;
  fillWeb();

  $("discardWeb").onclick = () => { fillWeb(); feedback("webMsg"); };
  $("webForm").oninput = () => {
    s.webDirty = true;
    $("webForm").elements.webui_token.disabled = $("clearWeb").checked;
  };
  onSubmit("webForm", () => run(s, $("webForm"), "webMsg", async () => {
    const body = formData("webForm");
    body.clear_token = $("clearWeb").checked;
    body.webui_token ||= "";
    const edit = $("editForm").elements;
    if (s.connectionDirty && (edit.webui_url.value !== s.bot.webui_url || edit.webui_token.value)) {
      throw Error("连接设置中也有 WebUI 修改，请先重置其中一处。");
    }
    if (body.webui_token && !body.webui_url) throw Error("请输入 WebUI 地址。");
    if (!body.webui_url && s.bot.webui_url && !await confirmAction("确定移除 WebUI 地址和已保存的令牌？", {
      title: "移除 WebUI 配置", confirmLabel: "确认移除", signal: s.controller.signal,
    })) return;
    const result = await botApi(s, "/napcat/config", body);
    patchRole(s, { webui_url: result.webui_url, has_webui_token: result.has_webui_token });
    fillWeb();
    const fields = $("editForm").elements;
    fields.webui_url.value = result.webui_url;
    fields.webui_token.value = "";
    fields.webui_token.placeholder = result.has_webui_token ? "已设置，留空保留" : "选填";
    feedback("webMsg", "WebUI 配置已保存。", "good");
    refreshNap(s, { force: true });
  }));
  initPlatformMenu(s);
  initAccount(s, { patchRole, overview, refreshNap });
  $("restartNap").onclick = () => restartNap(s);
  $("refreshQr").onclick = () => refreshNap(s, { action: "refresh-qr" });
  refreshNap(s);
}

async function restartNap(s) {
  if (!current(s) || s.napBusy) return;
  if (!await confirmAction(`重启「${s.bot.name}」的本地网关进程？\n仅影响当前角色，重启后约需 5～15 秒自动重连上线。`, {
    title: "重启网关", confirmLabel: "确认重启", signal: s.controller.signal,
  }) || !current(s) || s.napBusy) return;
  clearTimeout(s.napTimer);
  const ticket = ++s.napSeq;
  const valid = () => current(s) && ticket === s.napSeq;
  clearNapLogin(s);
  s.napBusy = $("restartNap").disabled = true;
  badge("napState", "正在重启网关…", "warn");
  $("napState").prepend(dot("warn"));
  feedback("napError");
  showGatewayAccount(s);
  let delay = 2500;
  try {
    const res = await botApi(s, "/napcat/restart", {});
    if (!valid()) return;
    delay = 800;
    const killed = (res.killed_pids || []).length;
    toast(`已重启网关（清理 ${killed} 个旧进程，新 PID ${res.started_pid}），等待重连…`);
    overview();
  } catch (e) {
    if (valid()) {
      badge("napState", "重启失败", "warn");
      feedback("napError", e.message, "err");
    }
  } finally {
    if (valid()) {
      s.napBusy = $("restartNap").disabled = false;
      scheduleNap(s, delay);
    }
  }
}

function showNap(s, data) {
  const isWebhook = s.bot.platform === "generic_webhook";
  const online = napOnline(data);
  const confirming = !online && data.login_phase === "waiting_confirm";
  const identity = [data.nickname, data.uin && "(" + data.uin + ")"].filter(Boolean).join(" ");
  const names = {
    unconfigured: isWebhook ? "未设置签名密钥" : "未配置登录检测",
    unreachable: "暂时无法连接",
    waiting_qr: "等待扫码",
    offline: "通道离线",
  };
  const label = online
    ? (isWebhook ? "Webhook 就绪" : "已连接") + (identity ? " · " + identity : "")
    : confirming ? "已扫码 · 等待确认" : names[data.state] || "检查中";
  const kind = online ? "good" : confirming || data.configured ? "warn" : "";
  badge("napState", data.auto_login ? label + " · 自动登录已开" : label, kind);
  $("napState").prepend(dot(kind));
  $("monitorNapToggle").title = label;
  $("monitorNapToggle").querySelector(".track-check").textContent = confirming ? "待确认" : {
    online: "在线", unconfigured: "未配置", unreachable: "连接失败", waiting_qr: "待扫码", offline: "离线",
  }[online ? "online" : data.state] || "检查中";

  const login = $("napLogin");
  login.hidden = isWebhook || online || confirming || !data.has_webui || data.can_login === false;
  const img = $("qr");
  const uri = data.state === "waiting_qr" ? data.qrcode_data_uri || "" : "";
  img.hidden = login.hidden || !/^data:image\/(?:svg\+xml|png|jpeg|webp);base64,[A-Za-z0-9+/=]+$/.test(uri);
  if (img.hidden) img.removeAttribute("src");
  else if (img.getAttribute("src") !== uri) img.src = uri;
  $("qrTitle").textContent = img.hidden ? "暂未获取到二维码" : "扫码登录";
  $("qrHint").textContent = img.hidden ? "请刷新二维码或检查下方 WebUI 设置。" : "请使用客户端扫码并确认，请勿转发二维码。";
  showGatewayAccount(s, { online, uin: data.uin });
  feedback("napStatusError", [data.login_error, ...(data.errors || [])].filter(Boolean).join(" · "), confirming ? "warn" : "err");
  const accounts = login.hidden ? [] : data.quick_accounts || [];
  if (JSON.stringify(accounts) !== s.quickKey) {
    s.quickKey = JSON.stringify(accounts);
    $("quickLogins").replaceChildren();
    if (accounts.length) $("quickLogins").append(node("small", "快速登录"));
    for (const a of accounts) {
      if (!qqRe.test(a.uin)) continue;
      $("quickLogins").append(button([a.nickName, a.uin].filter(Boolean).join(" · "),
        () => refreshNap(s, { action: "quick-login", uin: String(a.uin) }), "chip"));
    }
  }
}

function handleNapLogin(s, data) {
  if (s.bot.platform !== "onebot_v11") return;
  if (!napOnline(data)) {
    s.awaitingNapLogin = Boolean(data.configured);
    s.napLoginSynced = false;
    return;
  }
  const online = roleOnline(s.bot);
  if (s.napLoginSynced || (!s.awaitingNapLogin && online)) return;
  if (data.uin && s.bot.self_id && String(data.uin) !== s.bot.self_id) return;

  // WebUI 可能先于角色连接上线。保留当前工作区和草稿，账号绑定以服务端概览为准。
  s.awaitingNapLogin = false;
  s.napLoginSynced = true;
  if (!online) s.fastOverviewUntil = Date.now() + 20000;
  s.invalidateRooms();
  overview();
  syncPersonaAvatar(s.bot, true);
  s.refreshMemory();
  if (s.tab === "monitor") refreshMonitorAll(s);
  if (s.tab === "rules") s.refreshRooms?.();
}

function scheduleNap(s, delay) {
  if (!authCancelled && !document.hidden) s.napTimer = setTimeout(() => refreshNap(s), delay);
}

async function refreshNap(s, { action = "status", uin, force = false } = {}) {
  if (!current(s) || s.napBusy) return;
  const write = action !== "status";
  if (!write && !force && s.napInFlight === s.napSeq) return;
  clearTimeout(s.napTimer);
  const ticket = ++s.napSeq;
  const valid = () => current(s) && ticket === s.napSeq;
  let delay = action === "quick-login" ? 700 : 4000;
  if (write) s.napBusy = $("napLogin").inert = true;
  else s.napInFlight = ticket;
  try {
    let data = await botApi(s, "/napcat/" + action, action === "status" ? undefined : uin ? { uin } : {});
    if (!valid()) return;
    if (action === "quick-login") {
      toast("已请求快速登录 " + uin);
      data = await botApi(s, "/napcat/status");
      if (!valid()) return;
    }
    showNap(s, data);
    handleNapLogin(s, data);
    delay = nextNapPollDelay({
      data, action, popoverOpen: $("nap").matches?.(":popover-open"), runtimeOnline: roleOnline(s.bot),
      awaitingLogin: s.awaitingNapLogin,
    });
  } catch (e) {
    if (valid()) {
      clearNapLogin(s);
      badge("napState", "状态待确认", "warn");
      $("monitorNapToggle").title = "状态待确认";
      $("monitorNapToggle").querySelector(".track-check").textContent = "待确认";
      showGatewayAccount(s);
      feedback("napStatusError", e.message, "err");
    }
  } finally {
    if (s.napInFlight === ticket) s.napInFlight = null;
    if (valid()) {
      if (write) s.napBusy = $("napLogin").inert = false;
      scheduleNap(s, delay);
    }
  }
}

function onPlatformStatus(s, payload) {
  if (payload?.online === undefined && !payload?.self_id &&
      (payload?.status === "连接中" || payload?.status === "重连中")) return;

  const refresh = () => {
    s.platformStatusTimer = null;
    if (!current(s) || document.hidden) return;
    s.nextPlatformStatusRefresh = Date.now() + 200;
    overview();
    refreshNap(s, { force: true });
  };
  const delay = (s.nextPlatformStatusRefresh ?? 0) - Date.now();
  if (delay <= 0) {
    clearTimeout(s.platformStatusTimer);
    refresh();
  } else if (s.platformStatusTimer == null) {
    s.platformStatusTimer = setTimeout(refresh, delay);
  }
}

function showTab(s, tab) {
  if (tab === "corpus" && s.saved.reply_mode === "ai") tab = "memory";
  s.tab = tab;
  rememberTab(s.id, tab);
  $("policyStatus").open = false;
  for (const b of s.tabs) {
    const selected = panelId(b) === tab;
    b.setAttribute("aria-current", selected);
    $(panelId(b)).hidden = !selected;
    if (selected) b.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
  s.updateDraft();
  if (tab === "monitor") {
    refreshMonitorAll(s);
    startMonitorStream(s);
  } else {
    stopMonitorStream(s);
  }
  if (tab === "rules") {
    s.revealRoom();
    s.refreshRooms();
  }
  if (tab === "stickers") paintStickers(s);
  if (tab === "sandbox") {
    $("chat").scrollTop = $("chat").scrollHeight;
    chatHint(s);
  }
}

async function selectRole(id, force = false) {
  const cur = getActiveSession();
  if (!force && id === cur?.id && cur?.bot) return menu(false);
  if (!force && !await canLeave()) return;
  const s = navigate("role", id);
  try {
    const data = await botApi(s, "/state");
    if (!current(s)) return;
    Object.assign(s, data);
    s.saved = structuredClone(data.state);
    s.rooms = new Map(Object.entries(data.groups));
    $("botView").hidden = $("roleActions").hidden = false;
    header(s);
    initMonitor(s, { onPlatformStatus: payload => onPlatformStatus(s, payload) });
    initRules(s, {
      patchRole,
      refreshNap: () => refreshNap(s, { force: true }),
      navigate,
      overview,
      getBots: () => bots,
      paintStickers,
      chatHint,
    });
    initMemory(s, { getConfig: () => config, patchRole });
    initStickers(s);
    initChat(s);
    initPlatformBar(s);
    s.tabs = [...document.querySelectorAll("[data-tab]")];
    paintModeTabs(s);
    for (const b of s.tabs) b.onclick = () => showTab(s, panelId(b));
    // 窄屏上把用量放进概览，切换页面时保持导航栏可用宽度不变。
    const compact = matchMedia("(max-width: 970px)");
    const placeUsage = () => {
      if (compact.matches) $("metricsGrid").after($("policyStatus"));
      else s.tabs[0].closest(".role-nav").append($("policyStatus"));
    };
    compact.addEventListener("change", placeUsage, { signal: s.controller.signal });
    placeUsage();
    showTab(s, lastTab(id, s.tabs.map(panelId)));
  } catch (e) {
    if (current(s)) problem(e.message, () => selectRole(id, true));
  }
}

// Global Model & API config panel
function paintConfig(api) {
  if (apiDirty || apiBusy) return;
  $("apiBase").value = api.base_url;
  $("apiModel").value = api.chat_model;
  $("apiVision").value = api.vision_model;
  $("apiEmbedding").value = api.embedding_model;
  $("keyHint").textContent = api.has_api_key ? " · " + api.api_key_masked : " · 未设置";
  $("apiKey").value = "";
  $("fetchModels").disabled = $("testApi").disabled = $("apiKey").disabled = $("clearKey").checked = false;
  const ready = [api.ready && "对话", api.vision_ready && "识图", api.embedding_ready && "向量"].filter(Boolean);
  badge("apiBadge", ready.length ? ready.join(" · ") + " 已配置" : "尚未配置", ready.length ? "good" : "");
}

$("navApi").onclick = async () => {
  if (getActiveSession()?.view === "api") return menu(false);
  if (!await canLeave()) return;
  const s = navigate("api");
  rememberApi();
  initModels(s, (api) => {
    overviewSeq++;
    config = api;
    renderRoles();
  });
  run(s, $("apiForm"), "apiMsg", async () => {
    config = await request("api-config", { scope: s });
    paintConfig(config);
  });
};
$("apiForm").oninput = () => {
  apiDirty = true;
  $("apiDraft").textContent = "尚未保存";
  $("fetchModels").disabled = $("testApi").disabled = $("apiKey").disabled = $("clearKey").checked;
  feedback("apiMsg");
};

async function modelAction(test) {
  if (apiBusy) return;
  const s = getActiveSession();
  const body = {
    base_url: $("apiBase").value.trim(),
    api_key: $("apiKey").value.trim(),
    chat_model: $("apiModel").value.trim(),
  };
  if (test && (!body.base_url || !body.chat_model)) return feedback("apiMsg", "请填写接口地址和对话模型。", "err");
  if (!test) {
    Object.assign(body, {
      vision_model: $("apiVision").value.trim(),
      embedding_model: $("apiEmbedding").value.trim(),
      clear_key: $("clearKey").checked,
    });
    if (body.clear_key) body.api_key = "";
    if (config.has_api_key && (body.clear_key || (!body.base_url && !body.api_key)) &&
        !await confirmAction("将清空所有角色共用的 API Key，继续吗？", {
          title: "清空 API Key", confirmLabel: "确认清空", signal: s.controller.signal,
        })) return;
  }
  apiBusy = true;
  await run(s, $("apiForm"), "apiMsg", async () => {
    feedback("apiMsg", test ? "正在测试连接…" : "正在保存…");
    const result = await request(test ? "api-config/test" : "api-config", { body, scope: s });
    if (test) {
      feedback("apiMsg", result.ok ? `连接成功 · ${result.latency_ms} ms · ${result.reply || "无返回文本"}` : "模型连接失败", result.ok ? "good" : "err");
    } else {
      overviewSeq++;
      config = result.api;
      apiDirty = apiBusy = false;
      $("apiDraft").textContent = "";
      paintConfig(config);
      renderRoles();
      refreshHarness(s);
      feedback("apiMsg", "模型配置已更新，所有角色下次调用时生效。", "good");
    }
  });
  apiBusy = false;
}
onSubmit("apiForm", () => modelAction(false));
$("testApi").onclick = () => modelAction(true);
$("apiBase").oninput = $("apiKey").oninput = () => $("apiModels").replaceChildren();
$("fetchModels").onclick = () => {
  const s = getActiveSession();
  return run(s, $("apiForm"), "apiMsg", async () => {
    const body = { base_url: $("apiBase").value.trim(), api_key: $("apiKey").value.trim() };
    feedback("apiMsg", "正在拉取模型列表…");
    const { models } = await request("models/api-models", { body, scope: s });
    $("apiModels").replaceChildren(...models.map(model => new Option(model.name, model.id)));
    feedback("apiMsg", "已获取 " + models.length + " 个模型，可在模型输入框中选择。", "good");
  });
};

// New character creation dialog
$("newFields").append($("connectionFields").content.cloneNode(true));
$("newForm").elements.platform.onchange = () => syncPlatformFieldGroups($("newForm"));
syncPlatformFieldGroups($("newForm"));

$("newRole").onclick = $("firstRole").onclick = () => {
  menu(false);
  $("newForm").reset();
  syncPlatformFieldGroups($("newForm"));
  feedback("newMsg");
  $("create").showModal();
};
$("cancelNew").onclick = () => $("create").close();
$("create").oncancel = (e) => { if (creating) e.preventDefault(); };
$("create").onclose = () => { $("newForm").reset(); syncPlatformFieldGroups($("newForm")); };

onSubmit("newForm", async () => {
  if (creating || !await canLeave()) return;
  creating = true;
  $("newForm").inert = true;
  try {
    const raw = formData("newForm");
    validateConnectionForm(raw);
    if (raw.platform === "generic_webhook" && !raw.inbound_secret) {
      throw Error("请为 Webhook 角色设置入站签名密钥。");
    }
    const latest = await request("overview");
    if (latest.bots.some((b) => b.bot_id === raw.bot_id.toLowerCase())) {
      throw Error("此角色 ID 已存在，请换一个 ID。");
    }
    const result = await request("bots", { body: buildBotPayloadFromForm(raw) });
    $("create").close();
    await overview(result.bot_id);
  } catch (e) {
    feedback("newMsg", e.message, "err");
  } finally {
    creating = $("newForm").inert = false;
  }
});

document.addEventListener("visibilitychange", () => {
  const s = getActiveSession();
  if (document.hidden) {
    clearTimeout(overviewTimer);
    clearTimeout(s?.napTimer);
    stopModelStream(s);
    if (s?.bot) stopMonitorStream(s);
    return;
  }
  overview();
  if (s?.view === "api") {
    refreshHarness(s, false);
    startModelStream(s);
    return;
  }
  if (!s?.bot) return;
  refreshNap(s);
  if (s.tab === "monitor") {
    refreshMonitorAll(s);
    startMonitorStream(s);
  }
});

window.addEventListener("pagehide", () => {
  clearTimers(getActiveSession());
  clearTimeout(overviewTimer);
});
window.addEventListener("pageshow", (e) => {
  if (!e.persisted) return;
  overview();
  const s = getActiveSession();
  if (s?.view === "api") startModelStream(s);
  if (s?.bot) {
    refreshNap(s);
    if (s.tab === "monitor") {
      refreshMonitorAll(s);
      startMonitorStream(s);
    }
  }
});

overview();
