"use strict";

const $ = (id) => document.getElementById(id);
const qq = /^[1-9][0-9]{4,14}$/;
const format = (value) => Number(value || 0).toLocaleString("zh-CN");
const date = (seconds) => new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
const first = (text) => [...text][0] || "R";
const workspaceTemplate = $("botView").cloneNode(true);
let session = null, panelLoadSeq = 0, overviewSeq = 0, overviewTimer, toastTimer;
let bots = [], config = {}, apiDirty = false, apiBusy = false, creating = false;

function node(tag, text, cls) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}
function button(label, fn, cls) {
  const el = node("button", label, cls);
  el.type = "button";
  el.onclick = fn;
  return el;
}
function toggle(label, checked, fn) {
  const el = node("input", null, "toggle");
  el.type = "checkbox";
  el.setAttribute("aria-label", label);
  el.checked = checked;
  el.onchange = () => fn(el.checked);
  return el;
}
function dot(tone) { return node("i", null, "dot " + tone); }
function badge(id, text, tone = "") {
  $(id).textContent = text;
  $(id).className = "tag " + tone;
}
function feedback(id, message = "", tone = "") {
  $(id).textContent = message;
  $(id).className = "notice " + tone;
}
function toast(message) {
  clearTimeout(toastTimer);
  $("toast").textContent = message;
  toastTimer = setTimeout(() => { $("toast").textContent = ""; }, 3600);
}
function onSubmit(id, handler) {
  $(id).onsubmit = (e) => { e.preventDefault(); handler(); };
}
function formData(id) {
  const values = {};
  for (const [name, value] of new FormData($(id))) values[name] = value.trim();
  return values;
}
function dataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(Error("读取文件失败"));
    reader.readAsDataURL(blob);
  });
}

// All pages, including authenticated asset thumbnails, share a single 401 challenge.
const tokenKey = "relic.admin";
let authPending = null, authCancelled = false;
function authenticate() {
  if (authPending) return authPending;
  authPending = new Promise((resolve) => {
    const dialog = $("auth");
    $("adminToken").value = "";
    feedback("authError");
    dialog.onclose = () => {
      const ok = dialog.returnValue === "verified";
      authCancelled = !ok;
      $("adminToken").value = "";
      authPending = null;
      resolve(ok);
    };
    dialog.returnValue = "";
    dialog.showModal();
  });
  return authPending;
}
$("cancelAuth").onclick = () => $("auth").close();
$("auth").oncancel = (e) => { if ($("authForm").inert) e.preventDefault(); };
onSubmit("authForm", async () => {
  const token = $("adminToken").value.trim();
  if (!token) return;
  $("authForm").inert = true;
  try {
    const res = await fetch("/api/overview", {
      headers: { "X-Admin-Token": token }, cache: "no-store", redirect: "error",
    });
    if (!res.ok) throw Error(res.status === 401 ? "令牌不正确，请重试。" : "验证失败，请检查服务状态。");
    sessionStorage.setItem(tokenKey, token);
    $("auth").close("verified");
  } catch (e) {
    feedback("authError", e.message, "err");
  } finally {
    $("authForm").inert = false;
  }
});

const current = (s) => s === session && s.seq === panelLoadSeq;
function check(s) {
  if (s && !current(s)) throw new DOMException("视图已切换", "AbortError");
}
async function request(path, { body, method, scope, image = false } = {}) {
  check(scope);
  const headers = {};
  const token = sessionStorage.getItem(tokenKey);
  if (token) headers["X-Admin-Token"] = token;
  const options = { method: method || (body === undefined ? "GET" : "POST"), headers,
    cache: "no-store", redirect: "error", signal: scope?.controller.signal };
  if (options.method !== "GET") {
    headers["X-Relic"] = "1";
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body ?? {});
  }
  let res = await fetch("/api/" + path, options);
  if (res.status === 401) {
    check(scope);
    if (sessionStorage.getItem(tokenKey) === token && !(await authenticate())) throw Error("需要管理令牌才能访问控制台");
    check(scope);
    headers["X-Admin-Token"] = sessionStorage.getItem(tokenKey) || "";
    res = await fetch("/api/" + path, options);
  }
  const data = image && res.ok ? await dataUrl(await res.blob()) : await res.json().catch(() => null);
  check(scope);
  if (!res.ok || !data) throw Error(data?.error || data?.detail || "请求失败 · HTTP " + res.status);
  return data;
}
function botApi(s, endpoint, body, method) {
  return request(s.path + endpoint, { scope: s, body, method });
}

// An operation may finish after navigation. Only its originating workspace can consume it.
async function run(s, control, output, fn) {
  if (!current(s) || control?.inert) return;
  if (control) control.inert = true;
  if (output) feedback(output);
  try {
    await fn();
  } catch (e) {
    if (current(s)) output ? feedback(output, e.message, "err") : toast(e.message);
  } finally {
    if (control) control.inert = false;
  }
}

function menu(open) {
  document.body.classList.toggle("menu", open);
  $("menu").setAttribute("aria-expanded", open);
}
$("menu").onclick = () => menu(true);
$("closeMenu").onclick = $("shade").onclick = () => menu(false);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") menu(false); });
function canLeave() {
  if (session?.saving || apiBusy || creating) { toast("请等待保存完成"); return false; }
  return !(session?.dirty || session?.connectionDirty || session?.webDirty || apiDirty) ||
    confirm("有未保存的更改。放弃这些更改并离开吗？");
}
window.addEventListener("beforeunload", (e) => {
  if (session?.dirty || session?.saving || session?.connectionDirty || session?.webDirty || apiDirty || creating) {
    e.preventDefault();
    e.returnValue = "";
  }
});
function clearTimers(s) {
  clearTimeout(s?.napTimer);
  clearTimeout(s?.jobTimer);
}
function navigate(view, id = "") {
  clearTimers(session);
  session?.controller.abort();
  session?.observer?.disconnect();
  const s = { view, id, seq: ++panelLoadSeq, controller: new AbortController(),
    path: "bots/" + encodeURIComponent(id), tab: "rules", napSeq: 0, jobSeq: 0, turn: 0,
    fileSeq: 0, previewSeq: 0, corpusSeq: 0, images: new Map(), names: new Map() };
  session = s;
  menu(false);
  $("botView").replaceWith(workspaceTemplate.cloneNode(true));
  $("apiForm").reset();
  apiDirty = false;
  $("apiDraft").textContent = "";
  feedback("apiMsg");
  $("shared").hidden = view !== "api";
  $("launch").hidden = view !== "empty";
  $("problem").hidden = $("savebar").hidden = $("roleActions").hidden = true;
  $("roleTitle").textContent = view === "api" ? "全局设置" : "Relic";
  $("identity").textContent = view === "api" ? "适用于所有角色" : view === "empty" ? "纯原话记忆体控制台" : "正在加载角色…";
  $("toast").textContent = "";
  window.scrollTo(0, 0);
  renderRoles();
  return s;
}
function problem(text, retry) {
  $("problem").hidden = false;
  $("problem").replaceChildren(node("span", text + "  "), button("重试", () => {
    authCancelled = false;
    retry();
  }, "thin"));
}
const tone = (bot) => bot.connected ? "good" : bot.active ? "warn" : "";
function renderRoles() {
  $("roleCount").textContent = String(bots.length).padStart(2, "0");
  $("models").setAttribute("aria-current", session?.view === "api");
  $("modelDot").className = config.ready ? "dot good" : "dot";
  const rows = bots.map((bot) => {
    const role = button(null, () => selectRole(bot.bot_id), "role");
    role.setAttribute("aria-current", session?.id === bot.bot_id);
    role.title = bot.name + " · " + bot.status;
    const info = node("div", null, "grow");
    info.append(node("strong", bot.name), node("small", bot.self_id ? "QQ " + bot.self_id : "QQ 待识别", "num"),
      node("small", format(bot.enabled_group_count) + " 个群 · " + format(bot.corpus_total) + " 条语料"));
    role.append(node("span", first(bot.name), "avatar"), info, dot(tone(bot)));
    return role;
  });
  $("roles").replaceChildren(...rows);
}
function header(s) {
  const bot = s.bot;
  $("roleTitle").textContent = bot.name;
  $("identity").replaceChildren(dot(tone(bot)), node("span", [bot.status, bot.self_id ? "QQ " + bot.self_id : "QQ 待识别", s.id].join(" · ")));
  $("toggleBot").textContent = bot.active ? "暂停连接" : "启动连接";
}
function patchRole(s, patch) {
  overviewSeq++;
  Object.assign(s.bot, patch);
  const item = bots.find((b) => b.bot_id === s.id);
  if (item) Object.assign(item, patch);
  header(s);
  renderRoles();
}
async function overview(preferredId) {
  clearTimeout(overviewTimer);
  const ticket = ++overviewSeq;
  try {
    const result = await request("overview");
    if (ticket !== overviewSeq) return;
    const changed = JSON.stringify(result.bots) !== JSON.stringify(bots);
    bots = result.bots;
    config = result.api;
    $("version").textContent = "v" + result.version;
    $("serverDot").className = "dot good";
    $("serverState").textContent = "服务在线";
    $("modelDot").className = config.ready ? "dot good" : "dot";
    if (changed) renderRoles();
    if (preferredId || !session || (session.view === "empty" && bots.length)) {
      if (bots.length) selectRole(preferredId || bots[0].bot_id, true);
      else navigate("empty");
    } else if (session.view === "api" && !apiDirty && !apiBusy) {
      paintConfig(config);
    } else if (session.bot) {
      const bot = bots.find((item) => item.bot_id === session.id);
      if (bot) {
        Object.assign(session.bot, bot);
        header(session);
        paintMemoryControls(session);
        updateJobControls(session);
      } else {
        problem("当前角色已被移除。", () => bots.length ? selectRole(bots[0].bot_id) : navigate("empty"));
      }
    }
  } catch (e) {
    if (ticket !== overviewSeq) return;
    $("serverDot").className = "dot warn";
    $("serverState").textContent = "连接中断";
    if (!session || authCancelled) problem(e.message, () => overview(preferredId));
  } finally {
    if (!authCancelled) {
      clearTimeout(overviewTimer);
      overviewTimer = setTimeout(() => overview(), 8000);
    }
  }
}
async function selectRole(id, force = false) {
  if (!force && id === session?.id && session?.bot) return menu(false);
  if (!force && !canLeave()) return;
  const s = navigate("role", id);
  try {
    const data = await botApi(s, "/state");
    if (!current(s)) return;
    Object.assign(s, data);
    s.saved = structuredClone(data.state);
    s.rooms = new Map(Object.entries(data.groups));
    $("botView").hidden = $("roleActions").hidden = false;
    header(s);
    initConnection(s);
    initRules(s);
    initMemory(s);
    initStickers(s);
    initChat(s);
    initNapcat(s);
    document.querySelectorAll("[data-tab]").forEach((b) => { b.onclick = () => showTab(s, b.dataset.tab); });
    showTab(s, "rules");
  } catch (e) {
    if (current(s)) problem(e.message, () => selectRole(id, true));
  }
}
function showTab(s, tab) {
  s.tab = tab;
  for (const b of document.querySelectorAll("[data-tab]")) {
    const selected = b.dataset.tab === tab;
    b.setAttribute("aria-current", selected);
    $(b.dataset.tab).hidden = !selected;
  }
  if (tab === "memory") refreshJob(s);
  if (tab === "stickers") paintStickers(s);
  if (tab === "sandbox") {
    $("chat").scrollTop = $("chat").scrollHeight;
    chatHint(s);
  }
}

// Shared model configuration. Overview polling updates saved values only when clean.
function paintConfig(api) {
  if (apiDirty || apiBusy) return;
  $("apiBase").value = api.base_url;
  $("apiModel").value = api.chat_model;
  $("apiVision").value = api.vision_model;
  $("apiEmbedding").value = api.embedding_model;
  $("keyHint").textContent = api.has_api_key ? " · " + api.api_key_masked : " · 未设置";
  $("apiKey").value = "";
  $("testApi").disabled = $("apiKey").disabled = $("clearKey").checked = false;
  const ready = [api.ready && "对话", api.vision_ready && "识图", api.embedding_ready && "向量"].filter(Boolean);
  badge("apiBadge", ready.length ? ready.join(" · ") + " 已配置" : "尚未配置", ready.length ? "good" : "");
}
$("models").onclick = () => {
  if (session?.view === "api") return menu(false);
  if (!canLeave()) return;
  const s = navigate("api");
  run(s, $("apiForm"), "apiMsg", async () => {
    config = await request("api-config", { scope: s });
    paintConfig(config);
  });
};
$("apiForm").oninput = () => {
  apiDirty = true;
  $("apiDraft").textContent = "尚未保存";
  $("testApi").disabled = $("apiKey").disabled = $("clearKey").checked;
  feedback("apiMsg");
};
async function modelAction(test) {
  if (apiBusy) return;
  const s = session;
  const body = { base_url: $("apiBase").value.trim(), api_key: $("apiKey").value.trim(), chat_model: $("apiModel").value.trim() };
  if (test && (!body.base_url || !body.chat_model)) return feedback("apiMsg", "请填写接口地址和对话模型。", "err");
  if (!test) {
    Object.assign(body, { vision_model: $("apiVision").value.trim(), embedding_model: $("apiEmbedding").value.trim(), clear_key: $("clearKey").checked });
    if (body.clear_key) body.api_key = "";
    if (config.has_api_key && (body.clear_key || (!body.base_url && !body.api_key)) && !confirm("将清空所有角色共用的 API Key，继续吗？")) return;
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
      feedback("apiMsg", "模型配置已更新，所有角色下次调用时生效。", "good");
    }
  });
  apiBusy = false;
}
onSubmit("apiForm", () => modelAction(false));
$("testApi").onclick = () => modelAction(true);

// Creating and editing use the same forward WebSocket contract.
$("newFields").append($("connectionFields").content.cloneNode(true));
$("newRole").onclick = $("firstRole").onclick = () => {
  menu(false);
  $("newForm").reset();
  feedback("newMsg");
  $("create").showModal();
};
$("cancelNew").onclick = () => $("create").close();
$("create").oncancel = (e) => { if (creating) e.preventDefault(); };
$("create").onclose = () => $("newForm").reset();
function validateConnection(body) {
  if (!/^[a-z0-9][a-z0-9_-]{1,47}$/i.test(body.bot_id)) throw Error("角色 ID 须以字母或数字开头，长度为 2–48 位。");
  if (!body.name) throw Error("请填写角色名称。");
  if (body.webui_token && !body.webui_url) throw Error("请一并填写 WebUI 地址。");
}
onSubmit("newForm", async () => {
  if (creating || !canLeave()) return;
  creating = true;
  $("newForm").inert = true;
  try {
    const body = formData("newForm");
    validateConnection(body);
    const latest = await request("overview");
    if (latest.bots.some((b) => b.bot_id === body.bot_id.toLowerCase())) throw Error("此角色 ID 已存在，请换一个 ID。");
    const result = await request("bots", { body });
    $("create").close();
    await overview(result.bot_id);
  } catch (e) {
    feedback("newMsg", e.message, "err");
  } finally {
    creating = $("newForm").inert = false;
  }
});
function fillWeb(s) {
  const fields = $("webForm").elements;
  fields.webui_url.value = s.bot.webui_url || "";
  fields.webui_token.value = "";
  fields.webui_token.placeholder = s.bot.has_webui_token ? "已设置，留空保留" : "选填";
  fields.webui_token.disabled = $("clearWeb").checked = false;
  s.webDirty = false;
}
function fillConnection(s) {
  const fields = $("editForm").elements;
  for (const key of ["bot_id","name","ws_url","http_url","self_id","owner","webui_url"]) fields[key].value = s.bot[key] || "";
  fields.bot_id.readOnly = true;
  fields.self_id.readOnly = !!s.bot.self_id;
  fields.webui_token.value = fields.access_token.value = "";
  fields.access_token.placeholder = s.bot.has_token ? "已设置，留空保留" : "选填";
  fields.webui_token.placeholder = s.bot.has_webui_token ? "已设置，留空保留" : "选填";
  s.connectionDirty = false;
}
function initConnection(s) {
  $("editFields").append($("connectionFields").content.cloneNode(true));
  fillConnection(s);
  $("discardConnection").onclick = () => { fillConnection(s); feedback("editMsg"); };
  $("editForm").oninput = () => { s.connectionDirty = true; };
  $("toggleBot").disabled = false;
  $("toggleBot").onclick = () => run(s, $("toggleBot"), null, async () => {
    const enabled = !s.bot.active;
    await botApi(s, "/switch", { enabled });
    patchRole(s, { active: enabled, connected: false, status: enabled ? "连接中" : "已暂停" });
    toast(enabled ? "已启动连接" : "连接已暂停");
    refreshNap(s);
    refreshJob(s);
  });
  onSubmit("editForm", () => run(s, $("editForm"), "editMsg", async () => {
    const body = formData("editForm");
    validateConnection(body);
    if (s.webDirty) throw Error("顶部 WebUI 设置还有草稿，请先保存或放弃。");
    if (s.bot.webui_url && !body.webui_url) throw Error("如需移除 WebUI，请在顶部 WebUI 设置中清空地址并保存。");
    if (s.bot.owner && !body.owner && !confirm("保存后将清除管理员 QQ，继续吗？")) return;
    await request("bots", { body, scope: s });
    const { bot } = await botApi(s, "/state");
    patchRole(s, bot);
    fillConnection(s);
    fillWeb(s);
    refreshNap(s);
    feedback("editMsg", "连接配置已更新，正在重新连接。", "good");
  }));
  $("deleteRole").onclick = () => {
    if (!confirm(`删除角色「${s.bot.name}」并停止连接？未保存的设置会丢失，本地数据目录仍会保留。`)) return;
    run(s, $("editForm"), "editMsg", async () => {
      await botApi(s, "", {}, "DELETE");
      bots = bots.filter((b) => b.bot_id !== s.id);
      navigate("empty");
      await overview();
    });
  };
}

function initNapcat(s) {
  fillWeb(s);
  $("discardWeb").onclick = () => { fillWeb(s); feedback("webMsg"); };
  $("webToggle").onclick = () => {
    $("webForm").hidden = !$("webForm").hidden;
    $("webToggle").setAttribute("aria-expanded", !$("webForm").hidden);
  };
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
    if (!body.webui_url && s.bot.webui_url && !confirm("确定移除 WebUI 地址和已保存的令牌？")) return;
    const result = await botApi(s, "/napcat/config", body);
    patchRole(s, { webui_url: result.webui_url, has_webui_token: result.has_webui_token });
    fillWeb(s);
    const fields = $("editForm").elements;
    fields.webui_url.value = result.webui_url;
    fields.webui_token.value = "";
    fields.webui_token.placeholder = result.has_webui_token ? "已设置，留空保留" : "选填";
    feedback("webMsg", "WebUI 配置已保存。", "good");
    refreshNap(s);
  }));
  $("refreshNap").onclick = () => refreshNap(s);
  $("refreshQr").onclick = () => refreshNap(s, "refresh-qr");
  refreshNap(s);
}
function showNap(s, data) {
  const online = data.online || data.state === "online";
  const identity = [data.nickname, data.uin && "(" + data.uin + ")"].filter(Boolean).join(" ");
  const names = { unconfigured: "未配置登录检测", unreachable: "暂时无法连接", waiting_qr: "等待扫码", offline: "QQ 离线" };
  const label = online ? "QQ 在线" + (identity ? " · " + identity : "") : names[data.state] || "检查中";
  const kind = online ? "good" : data.configured ? "warn" : "";
  badge("napState", label, kind);
  $("napState").prepend(dot(kind));
  const login = $("napLogin");
  login.hidden = online || !data.has_webui;
  const img = $("qr");
  const uri = data.qrcode_data_uri || "";
  img.hidden = login.hidden || !/^data:image\/(?:svg\+xml|png|jpeg|webp);base64,[A-Za-z0-9+/=]+$/.test(uri);
  if (img.hidden) img.removeAttribute("src");
  else if (img.getAttribute("src") !== uri) img.src = uri;
  $("qrTitle").textContent = img.hidden ? "暂未获取到二维码，请检查 WebUI 配置" : "扫码登录 QQ";
  feedback("napError", [data.login_error, ...(data.errors || [])].filter(Boolean).join(" · "), "err");
  const accounts = login.hidden ? [] : data.quick_accounts || [];
  if (JSON.stringify(accounts) !== s.quickKey) {
    s.quickKey = JSON.stringify(accounts);
    $("quickLogins").replaceChildren();
    if (accounts.length) $("quickLogins").append(node("small", "快速登录"));
    for (const a of accounts) {
      if (!qq.test(a.uin)) continue;
      $("quickLogins").append(button([a.nickName, a.uin].filter(Boolean).join(" · "),
        () => refreshNap(s, "quick-login", String(a.uin)), "chip"));
    }
  }
}
async function refreshNap(s, action = "status", uin) {
  if (!current(s) || s.napBusy) return;
  clearTimeout(s.napTimer);
  const ticket = ++s.napSeq;
  const valid = () => current(s) && ticket === s.napSeq;
  let delay = 4000;
  $("refreshNap").disabled = true;
  s.napBusy = $("napLogin").inert = action !== "status";
  try {
    let data = await botApi(s, "/napcat/" + action, action === "status" ? undefined : uin ? { uin } : {});
    if (!valid()) return;
    if (action === "quick-login") {
      toast("已请求快速登录 " + uin);
      data = await botApi(s, "/napcat/status");
      if (!valid()) return;
    }
    showNap(s, data);
    if (data.online || !data.configured) delay = 30000;
  } catch (e) {
    if (valid()) {
      badge("napState", "状态待确认", "warn");
      feedback("napError", e.message, "err");
    }
  } finally {
    if (valid()) {
      s.napBusy = $("refreshNap").disabled = $("napLogin").inert = false;
      if (!authCancelled) s.napTimer = setTimeout(() => refreshNap(s), delay);
    }
  }
}

// Rules and stickers are one revisioned draft. No other API reloads it.
function setMode(s, live) {
  s.state.live_reply = live;
  $("live").setAttribute("aria-pressed", live);
  $("observe").setAttribute("aria-pressed", !live);
  const pending = s.saved.live_reply !== live;
  const text = pending
    ? live ? "保存后才会正式开口。目前仍在观察。" : "保存后才会停止在群聊发言。目前仍允许回复。"
    : live ? "正式开口 · 只在已启用的群中回复和收集。" : "观察模式 · 暂不在群里发言，仍可在白名单群中记录和收集。";
  feedback("modeHint", text, live || pending ? "warn" : "good");
  updateDraft(s);
}
function targetError(s) {
  const targets = s.state.auto_collect.targets;
  if (targets.length > 20) return "最多添加 20 个不同的 QQ 号";
  if (targets.some((id) => !qq.test(id))) return "QQ 号应为 5–15 位数字，首位不能为 0";
  return "";
}
function updateDraft(s) {
  const pace = s.state.proactive_interval;
  const error = targetError(s) || (Number.isInteger(pace) && (pace === 0 || (pace >= 30 && pace <= 86400))
    ? "" : "请输入 0 或 30–86400 的整数秒数");
  s.dirty = JSON.stringify(s.saved) !== JSON.stringify(s.state);
  $("savebar").hidden = !s.dirty;
  $("save").disabled = !!error || !!s.saving || !!s.uploading;
  $("discard").disabled = !!s.uploading;
  $("saveHint").textContent = error || (s.uploading ? "正在上传表情包…" : s.saved.live_reply !== s.state.live_reply
    ? s.state.live_reply ? "保存后正式开口" : "保存后进入观察模式" : "保存后应用到 " + s.bot.name);
  $("groupCount").textContent = "已启用 " + s.state.enabled_groups.length + " / " + s.rooms.size;
  $("personaLength").textContent = " · " + s.state.persona.length + " / 600";
  chatHint(s);
}
function paintTargets(s) {
  const { targets, enabled } = s.state.auto_collect;
  const error = targetError(s);
  $("collect").checked = enabled;
  $("targetCount").textContent = " · " + targets.length + " / 20";
  $("targetList").hidden = !targets.length;
  $("targetList").replaceChildren(...targets.slice(0, 20).map((id) => {
    const item = button(id + " ×", () => {
      s.state.auto_collect.targets = targets.filter((t) => t !== id);
      $("targets").value = s.state.auto_collect.targets.join(", ");
      paintTargets(s);
    }, "chip");
    item.setAttribute("aria-label", "移除目标 " + id);
    return item;
  }));
  feedback("targetMsg", error || (enabled && !targets.length ? "请添加目标 QQ 号，否则不会收集发言。" : ""), error ? "err" : "warn");
  updateDraft(s);
}
function changeGroup(s, id, enable) {
  const selected = new Set(s.state.enabled_groups);
  if (enable && !selected.has(id) && selected.size >= 500) {
    feedback("groupMsg", "最多启用 500 个群。", "err");
    return false;
  }
  if (enable) selected.add(id);
  else selected.delete(id);
  s.state.enabled_groups = [...selected];
  updateDraft(s);
  return true;
}
function paintGroups(s) {
  const query = $("groupSearch").value.trim().toLowerCase();
  const list = $("groups");
  list.replaceChildren();
  const enabled = new Set(s.state.enabled_groups);
  const rooms = [...s.rooms].sort(([a], [b]) => Number(enabled.has(b)) - Number(enabled.has(a)));
  for (const [id, name] of rooms) {
    if (query && !(id + " " + name).toLowerCase().includes(query)) continue;
    const row = node("div", null, "row item");
    const info = node("div", null, "grow");
    info.append(node("strong", name && name !== id ? name : "未命名群"), node("small", id));
    const tag = node("span");
    const mark = (on) => {
      tag.className = on ? "tag good" : "tag";
      tag.textContent = on ? "已启用" : "已关闭";
    };
    mark(enabled.has(id));
    const control = toggle("启用群 " + id, enabled.has(id), (on) => {
      if (!changeGroup(s, id, on)) control.checked = !on;
      mark(control.checked);
    });
    row.append(info, tag, control);
    list.append(row);
  }
  if (!list.childElementCount) {
    const empty = node("div", null, "empty");
    empty.append(node("strong", query ? "没有匹配的群" : "暂无群聊"),
      node("span", query ? "试试其他群名或群号" : "连接 NapCat 后同步群列表，或手动输入群号。"));
    list.append(empty);
  }
  updateDraft(s);
}
function paintRules(s) {
  const st = s.state;
  for (const id of st.enabled_groups) if (!s.rooms.has(id)) s.rooms.set(id, id);
  $("pace").value = [0,75,180,600].includes(st.proactive_interval) ? String(st.proactive_interval) : "custom";
  $("customPace").hidden = $("pace").value !== "custom";
  $("interval").value = st.proactive_interval;
  [$("startHour").value, $("endHour").value] = st.quiet_hours;
  $("persona").value = st.persona;
  $("targets").value = st.auto_collect.targets.join(", ");
  paintTargets(s);
  paintGroups(s);
  setMode(s, st.live_reply);
}
function initRules(s) {
  for (const id of ["startHour", "endHour"]) {
    for (let i = 0; i <= 24; i++) $(id).append(new Option(String(i).padStart(2, "0") + ":00", i));
    $(id).onchange = () => {
      s.state.quiet_hours = [Number($("startHour").value), Number($("endHour").value)];
      updateDraft(s);
    };
  }
  $("live").onclick = () => setMode(s, true);
  $("observe").onclick = () => setMode(s, false);
  $("pace").onchange = () => {
    const custom = $("pace").value === "custom";
    $("customPace").hidden = !custom;
    if (!custom) $("interval").value = $("pace").value;
    $("interval").oninput();
    if (custom) $("interval").focus();
  };
  $("interval").oninput = () => { s.state.proactive_interval = $("interval").valueAsNumber; updateDraft(s); };
  $("persona").oninput = () => { s.state.persona = $("persona").value; updateDraft(s); };
  $("collect").onchange = () => { s.state.auto_collect.enabled = $("collect").checked; paintTargets(s); };
  $("targets").oninput = () => {
    s.state.auto_collect.targets = [...new Set($("targets").value.split(/[,，\r\n]+/).map((v) => v.trim()).filter(Boolean))];
    paintTargets(s);
  };
  $("targets").onblur = () => { $("targets").value = s.state.auto_collect.targets.join(", "); };
  $("groupSearch").oninput = () => paintGroups(s);
  onSubmit("groupTools", () => {
    const id = $("gid").value.trim();
    if (!qq.test(id)) return feedback("groupMsg", "请输入 5–15 位群号，首位不能为 0。", "err");
    if (!changeGroup(s, id, true)) return;
    if (!s.rooms.has(id)) s.rooms.set(id, id);
    $("gid").value = $("groupSearch").value = "";
    paintGroups(s);
    $("groups").scrollTop = 0;
    feedback("groupMsg", "已将群 " + id + " 加入白名单。", "good");
  });
  $("syncGroups").onclick = () => run(s, $("syncGroups"), "groupMsg", async () => {
    feedback("groupMsg", "正在同步群列表…");
    const data = await botApi(s, "/groups/sync", {});
    for (const [id, name] of Object.entries(data.groups)) s.rooms.set(id, name);
    s.groups = data.groups;
    paintGroups(s);
    feedback("groupMsg", "已同步 " + data.synced + " 个群，未更改白名单。", "good");
  });
  $("discard").onclick = () => {
    s.state = structuredClone(s.saved);
    s.rooms = new Map(Object.entries(s.groups));
    feedback("groupMsg");
    paintRules(s);
    paintStickers(s);
    toast("已恢复上次保存的设置");
  };
  $("save").onclick = async () => {
    if (s.saving || !s.dirty || $("save").disabled) return;
    s.saving = true;
    $("save").textContent = "保存中…";
    $("savebar").inert = $("roleActions").inert = true;
    await run(s, $("botView"), null, async () => {
      const draft = structuredClone(s.state);
      draft.persona = draft.persona.trim();
      const result = await botApi(s, "/save", { rev: s.rev, state: draft });
      s.rev = result.rev;
      s.groups = result.groups;
      s.rooms = new Map(Object.entries(result.groups));
      s.saved = draft;
      // Keep the objects bound to the visible sticker switches after a save.
      s.state.persona = draft.persona;
      patchRole(s, { enabled_group_count: draft.enabled_groups.length, live_reply: draft.live_reply });
      feedback("groupMsg");
      paintRules(s);
      toast("设置已保存");
    });
    if (!current(s)) return;
    s.saving = $("savebar").inert = $("roleActions").inert = false;
    $("save").textContent = "保存更改";
    updateDraft(s);
  };
  paintRules(s);
}

// Corpus mutations and memory builds are persisted separately from the rules draft.
const maxTextBytes = 10 * 1024 * 1024;
const builds = new Map();
function paintMemoryControls(s) {
  const mem = s.persona_memory;
  const hasMemory = !!mem?.summary;
  const total = s.enrichment?.total ?? s.corpus.total_pairs;
  const changed = hasMemory && mem.corpus_total !== total;
  badge("memoryBadge", s.building ? "提炼中" : changed ? "语料已变化" : hasMemory ? "已提炼" : "未提炼",
    changed ? "warn" : hasMemory ? "good" : "");
  $("buildMemory").textContent = s.building ? "正在抽样提炼…" : hasMemory ? "更新人物记忆" : "提炼人物记忆";
  const hint = !total ? "请先导入或收集语料。" : !config.ready ? "请先在模型与 API 中配置对话模型。" : "";
  $("buildMemory").disabled = !!s.building || !!s.reading || !!hint;
  $("reloadMemory").disabled = !!s.building || !!s.reading;
  const info = hasMemory ? `抽样 ${format(mem.sample_count)} / ${format(mem.corpus_total)} 条 · ${mem.model} · ${date(mem.updated_at)}` : "";
  $("memoryMeta").textContent = [info, hint].filter(Boolean).join(" · ");
}
function paintMemory(s) {
  const profile = $("profile"), mem = s.persona_memory;
  profile.replaceChildren();
  if (mem?.summary) {
    profile.append(node("p", mem.summary, "box"));
    for (const [title, values] of [["性格", mem.traits], ["说话风格", mem.style], ["兴趣", mem.interests], ["常用表达", mem.catchphrases]]) {
      if (!values?.length) continue;
      const row = node("div");
      row.append(node("small", title));
      if (Array.isArray(values)) {
        const tags = node("div", null, "tags");
        for (const value of values) tags.append(node("span", value, "tag"));
        row.append(tags);
      } else row.append(node("p", values));
      profile.append(row);
    }
  } else {
    const empty = node("div", null, "box empty");
    empty.append(node("strong", "尚未生成人物记忆"), node("span", "从历史发言中提炼性格、口吻、兴趣与常用表达，帮助模型选择合适的原话。"));
    profile.append(empty);
  }
  paintMemoryControls(s);
}
async function memoryAction(s, build) {
  if (s.building || s.reading) return;
  s.building = build;
  s.reading = !build;
  paintMemoryControls(s);
  feedback("memoryMsg", build ? "正在抽样提炼人物记忆…" : "正在读取本地档案…");
  let pending = builds.get(s.id);
  try {
    if (build && !pending) {
      // Keep tracking the server-side build when switching away and back.
      pending = request(s.path + "/persona-memory/build", { body: { sample_limit: 480 } });
      builds.set(s.id, pending);
    }
    const data = build ? await pending : await botApi(s, "/persona-memory");
    if (!current(s)) return;
    s.persona_memory = build ? data.persona_memory : data;
    paintMemory(s);
    feedback("memoryMsg", build ? "已更新本地人物记忆。" : "已读取本地档案。", "good");
  } catch (e) {
    if (current(s)) feedback("memoryMsg", e.message, "err");
  } finally {
    if (build && pending === builds.get(s.id)) builds.delete(s.id);
    if (current(s)) {
      s.building = s.reading = false;
      paintMemoryControls(s);
    }
  }
}
function invalidateImport(s) {
  s.previewSeq++;
  s.preview = null;
  $("import").disabled = true;
  $("previewBox").hidden = true;
  $("speakers").replaceChildren();
  $("samples").replaceChildren();
  feedback("importMsg");
}
function importBody(s) {
  const content = $("content").value;
  if (!content.trim()) throw Error("请先选择文件或粘贴聊天记录。");
  if (new TextEncoder().encode(content).length > maxTextBytes) throw Error("文本超过 10 MB，请拆分文件或使用命令行导入。");
  return { content, filename: s.filename || "手动粘贴", format: "auto", target_speaker: $("speaker").value.trim() };
}
async function previewImport(s) {
  invalidateImport(s);
  const ticket = s.previewSeq;
  try {
    const body = importBody(s);
    feedback("importMsg", "正在解析…");
    const data = await botApi(s, "/import/preview", body);
    if (ticket !== s.previewSeq || !current(s)) return;
    const solo = data.corpus_mode === "solo";
    const warning = data.truncated ? " · 已截取前 " + format(data.max_web_pairs) + " 条" : "";
    feedback("importMsg", `${data.format} · ${format(data.record_count)} 条消息 · ${format(data.pair_count)} 条${solo ? "独立原话" : "前文 → 原话"}${warning}`, data.truncated ? "warn" : "good");
    $("previewBox").hidden = false;
    const selected = new Set(body.target_speaker.split(/[,，]/).map((v) => v.trim()).filter(Boolean));
    for (const speaker of data.speakers) {
      const key = speaker.user_id ? "qq:" + speaker.user_id : "nick:" + speaker.name;
      const chip = button(speaker.label + " · " + speaker.count, () => {
        if (selected.has(key)) selected.delete(key);
        else selected.add(key);
        $("speaker").value = [...selected].join(", ");
        previewImport(s);
      }, "chip");
      chip.setAttribute("aria-pressed", selected.has(key));
      $("speakers").append(chip);
    }
    if (!data.pair_count) $("samples").append(node("small", "没有可导入的原话，请调整目标发言人。"));
    for (const sample of data.sample_pairs) {
      const row = node("div", null, "item");
      row.append(node("small", solo ? "独立原话 · " + sample.speaker : "前文 · " + sample.trigger),
        node("p", (solo ? "" : "→ " + sample.speaker + " · ") + sample.reply));
      $("samples").append(row);
    }
    if (data.pair_count) {
      s.preview = body;
      $("import").disabled = false;
    }
  } catch (e) {
    if (current(s) && ticket === s.previewSeq) feedback("importMsg", e.message, "err");
  }
}
function paintBatches(s) {
  const { total_pairs, batches } = s.corpus;
  badge("corpusCount", format(total_pairs) + " 条语料", "good");
  badge("batchCount", format(batches.length));
  const selected = $("batch").value;
  $("batch").replaceChildren(new Option("全部批次", ""));
  $("batches").replaceChildren();
  if (!batches.length) $("batches").append(node("small", "暂无导入或自动收集的批次"));
  for (const b of batches) {
    $("batch").append(new Option(b.name + " · " + format(b.pair_count) + " 条", b.id));
    const row = node("div", null, "row item");
    const info = node("div", null, "grow");
    const live = b.format === "live_auto";
    info.append(node("strong", b.name),
      node("small", [live ? "群自动收集" : b.format, format(b.pair_count) + " 条", !live && b.target_speaker, date(b.created_at)].filter(Boolean).join(" · ")));
    row.append(info, button("删除", () => {
      if (!confirm(`删除批次「${b.name}」的全部语料及其索引？已有的人物记忆将保留。`)) return;
      changeCorpus(s, "/corpus/delete", { batch_id: b.id });
    }, "danger"));
    $("batches").append(row);
  }
  if (batches.some((b) => b.id === selected)) $("batch").value = selected;
}
function changeCorpus(s, endpoint, body) {
  const applying = endpoint === "/import/apply";
  run(s, $("file").closest("section"), "importMsg", async () => {
    const ticket = ++s.corpusSeq;
    feedback("importMsg", applying ? "正在导入…" : "正在更新批次…");
    const data = await botApi(s, endpoint, body);
    if (ticket !== s.corpusSeq) return;
    s.corpus = data.corpus;
    s.enrichment.total = s.corpus.total_pairs;
    if (applying) {
      invalidateImport(s);
      s.filename = $("file").value = $("content").value = $("speaker").value = "";
    }
    feedback("importMsg", applying ? "已导入 " + format(data.pairs_added) + " 条原话。" : body ? "已删除批次。" : "已刷新批次。", "good");
    paintBatches(s);
    patchRole(s, { corpus_total: s.corpus.total_pairs });
    paintMemoryControls(s);
    refreshJob(s);
  });
}
function initMemory(s) {
  paintMemory(s);
  if (builds.has(s.id)) memoryAction(s, true);
  $("buildMemory").onclick = () => memoryAction(s, true);
  $("reloadMemory").onclick = () => memoryAction(s, false);
  $("file").onchange = async () => {
    const file = $("file").files[0];
    if (!file) return;
    const ticket = ++s.fileSeq;
    invalidateImport(s);
    s.filename = $("content").value = "";
    if (file.size > maxTextBytes) {
      $("file").value = "";
      return feedback("importMsg", "文件超过 10 MB，请拆分文件或使用命令行导入。", "err");
    }
    $("preview").disabled = true;
    try {
      const content = await file.text();
      if (!current(s) || ticket !== s.fileSeq) return;
      $("content").value = content;
      s.filename = file.name;
      feedback("importMsg", "文件已读取，请解析预览。");
    } catch {
      if (current(s) && ticket === s.fileSeq) feedback("importMsg", "文件读取失败。", "err");
    } finally {
      if (current(s) && ticket === s.fileSeq) $("preview").disabled = false;
    }
  };
  $("content").oninput = () => {
    ++s.fileSeq;
    s.filename = $("file").value = "";
    $("preview").disabled = false;
    invalidateImport(s);
  };
  $("speaker").oninput = () => invalidateImport(s);
  $("preview").onclick = () => previewImport(s);
  $("import").onclick = () => { if (s.preview) changeCorpus(s, "/import/apply", s.preview); };
  $("refreshBatches").onclick = () => changeCorpus(s, "/state");
  paintBatches(s);
  $("doCards").checked = config.ready || !config.embedding_ready;
  $("doVectors").checked = !config.ready && config.embedding_ready;
  $("jobFields").oninput = () => updateJobControls(s);
  $("autoCards").onchange = () => refreshJob(s, "/auto", { enabled: $("autoCards").checked });
  $("refreshJob").onclick = () => refreshJob(s);
  $("startJob").onclick = () => refreshJob(s, "", {
    do_cards: $("doCards").checked, do_vectors: $("doVectors").checked,
    limit: $("limit").valueAsNumber, batch_id: $("batch").value,
  });
  $("stopJob").onclick = () => refreshJob(s, "/stop", {});
  paintJob(s);
  scheduleJob(s);
}

function updateJobControls(s) {
  const job = s.enrichment;
  const cards = $("doCards").checked, vectors = $("doVectors").checked;
  let hint = "";
  if (job.running) hint = job.auto_running ? "自动标注中，关闭自动生成可停止后续任务。" : "任务运行中，进度自动刷新。";
  else if (!job.total) hint = "请先导入语料。";
  else if (!cards && !vectors) hint = "请选择增强方式。";
  else if (!$("limit").validity.valid) hint = "请输入 1–20,000 的整数。";
  else if (cards && !config.ready) hint = "请先配置对话模型。";
  else if (vectors && !config.embedding_ready) hint = "请先配置向量模型。";
  $("jobHint").textContent = hint;
  $("jobFields").disabled = !!s.jobBusy || job.running;
  $("autoCards").disabled = $("refreshJob").disabled = !!s.jobBusy;
  $("startJob").disabled = !!hint || !!s.jobBusy;
  $("stopJob").disabled = !job.running || !!s.jobBusy;
}
function paintJob(s) {
  const job = s.enrichment;
  $("autoCards").checked = job.auto_cards;
  $("jobTotal").textContent = format(job.total);
  for (const [type, count] of [["cards",job.cards_done],["vectors",job.vectors_done]]) {
    $(type + "Done").textContent = format(count);
    $(type + "Bar").max = Math.max(job.total, 1);
    $(type + "Bar").value = count;
  }
  badge("jobState", job.running ? job.auto_running ? "自动标注中" : "运行中" : job.last_error ? "任务失败" : "空闲",
    job.last_error ? "warn" : job.running ? "good" : "");
  if (job.last_error) feedback("jobMsg", "增强失败 · " + job.last_error, "err");
  updateJobControls(s);
}
function scheduleJob(s) {
  clearTimeout(s.jobTimer);
  if (!current(s) || authCancelled) return;
  if (s.enrichment.running || (s.enrichment.auto_cards && s.tab === "memory")) {
    s.jobTimer = setTimeout(() => refreshJob(s), s.enrichment.running ? 2500 : 10000);
  }
}
async function refreshJob(s, suffix = "", body) {
  if (!current(s) || s.jobBusy) return;
  clearTimeout(s.jobTimer);
  const ticket = ++s.jobSeq;
  const valid = () => current(s) && ticket === s.jobSeq;
  s.jobBusy = body !== undefined;
  updateJobControls(s);
  try {
    const result = await botApi(s, "/corpus/enrich" + suffix, body);
    if (!valid()) return;
    const ended = s.enrichment.running && !result.running;
    s.enrichment = result;
    feedback("jobMsg", suffix === "/auto" ? (result.auto_cards ? "已开启新增语料自动标注。" : "已关闭自动标注。")
      : suffix === "/stop" ? "已请求停止任务。" : ended ? "本次增强已结束。" : "", "good");
    paintMemoryControls(s);
  } catch (e) {
    if (valid()) feedback("jobMsg", e.message, "err");
  } finally {
    if (valid()) {
      s.jobBusy = false;
      paintJob(s);
      scheduleJob(s);
    }
  }
}

// An img element cannot attach X-Admin-Token. Fetch only visible thumbnails and
// convert the authenticated JPEG response to a CSP-compatible data URL.
function thumbnail(s, id, label) {
  const img = node("img", null, "thumb");
  img.alt = label;
  img.dataset.key = id;
  s.observer.observe(img);
  return img;
}
async function loadThumbnail(s, img) {
  const id = img.dataset.key;
  if (!s.images.has(id)) {
    s.images.set(id, request(s.path + "/asset/" + encodeURIComponent(id), { scope: s, image: true }));
  }
  try {
    const src = await s.images.get(id);
    if (current(s) && img.isConnected) img.src = src;
  } catch {
    s.images.delete(id);
    if (current(s)) img.alt = "缩略图暂不可用";
  }
}
function stickerLabel(s, label) {
  const text = label.trim();
  if (!text || [...text].length > 60) throw Error("请填写 1–60 字的含义标签。");
  if (/[<>@＠{}\x00-\x1f]|https?:\/\//i.test(text)) throw Error("标签不能含链接、@、尖括号、花括号或控制字符。");
  if (s.state.stickers.length >= 400) throw Error("最多添加 400 张表情包。");
  if (s.state.stickers.some((item) => item.text === text)) throw Error("该含义标签已存在。");
  return text;
}
function addSticker(s, id, label) {
  const text = stickerLabel(s, label);
  if (s.state.stickers.some((item) => item.id === id)) throw Error("该图片已在角色表情包中。");
  s.state.stickers.unshift({ id, text, on: true });
  s.names.delete(id);
  paintStickers(s);
  updateDraft(s);
}
function paintCached(s) {
  const list = $("cachedList");
  const ids = new Set(s.state.stickers.map((item) => item.id));
  const unused = s.assets.filter((a) => !ids.has(a.id));
  badge("cacheCount", unused.length);
  list.replaceChildren();
  if (!$("cached").open) return;
  if (!unused.length) list.append(node("small", "暂无可添加的缓存图片。"));
  for (const { id } of unused) {
    const row = node("div", null, "flex item");
    const input = node("input", null, "grow");
    input.placeholder = "输入含义标签";
    input.maxLength = 60;
    input.setAttribute("aria-label", "缓存图片含义");
    input.value = s.names.get(id) || "";
    input.oninput = () => s.names.set(id, input.value);
    const add = button("添加", () => {
      try { addSticker(s, id, input.value); }
      catch (e) { toast(e.message); }
    });
    row.append(thumbnail(s, id, "缓存图片"), input, add);
    list.append(row);
  }
}
function stickerHint(s) {
  const enabled = s.state.stickers_enabled;
  $("allowStickers").checked = enabled;
  feedback("stickerHint", enabled ? "已允许使用启用的表情包。文字回复仍只使用历史原话。" : "已关闭，AI 不会调用表情包，仅使用纯原话回复。", enabled ? "good" : "");
}
function paintStickers(s) {
  stickerHint(s);
  const list = $("stickerList"), items = s.state.stickers;
  list.replaceChildren();
  $("noStickers").hidden = !!items.length;
  badge("stickerCount", "已启用 " + items.filter((i) => i.on).length + " / " + items.length);
  for (const item of items) {
    const tile = node("article", null, "tile");
    const actions = node("div", null, "row");
    actions.append(toggle("启用 " + item.text, item.on, (value) => {
      item.on = value;
      badge("stickerCount", "已启用 " + items.filter((i) => i.on).length + " / " + items.length);
      updateDraft(s);
    }), button("移除", () => {
      items.splice(items.indexOf(item), 1);
      paintStickers(s);
      updateDraft(s);
    }, "danger"));
    tile.append(thumbnail(s, item.id, item.text), node("strong", item.text), actions);
    list.append(tile);
  }
  paintCached(s);
}
function initStickers(s) {
  s.observer = new IntersectionObserver((entries, observer) => {
    for (const item of entries) {
      if (!item.isIntersecting) continue;
      observer.unobserve(item.target);
      if (current(s)) loadThumbnail(s, item.target);
    }
  }, { rootMargin: "360px" });
  $("allowStickers").onchange = () => {
    s.state.stickers_enabled = $("allowStickers").checked;
    stickerHint(s);
    updateDraft(s);
  };
  $("cached").ontoggle = () => { if (current(s)) paintCached(s); };
  onSubmit("upload", () => run(s, $("upload"), "uploadMsg", async () => {
    const file = $("imageFile").files[0];
    if (!file || file.size > 16 * 1024 * 1024) throw Error("请选择 16 MB 以内的图片。");
    const label = stickerLabel(s, $("imageLabel").value);
    feedback("uploadMsg", "正在上传…");
    s.uploading = true;
    updateDraft(s);
    try {
      const data_base64 = await dataUrl(file);
      const { id } = await botApi(s, "/sticker/upload", { data_base64 });
      if (!s.assets.some((a) => a.id === id)) s.assets.unshift({ id });
      addSticker(s, id, label);
      $("upload").reset();
      feedback("uploadMsg", "已添加，保存更改后生效。", "good");
    } finally {
      s.uploading = false;
      if (current(s)) updateDraft(s);
    }
  }));
}

function chatHint(s) {
  const external = $("useModel").checked;
  $("chatHint").textContent = (s.dirty ? "有未保存的更改，试聊使用上次保存的设置。" : "试聊不会发送至 QQ 群。") +
    (external ? "模型会收到消息、引用、上下文、人物记忆、匹配语料、回复偏好及表情包标签等信息。" : "当前仅使用本地检索。");
}
function clearChat(s) {
  s.turn++;
  s.history = [];
  s.sending = $("send").disabled = false;
  $("quotedBy").value = $("quotedText").value = $("message").value = "";
  $("quote").open = false;
  const empty = node("div", null, "empty");
  empty.append(node("strong", "在这里试试 " + s.bot.name + " 的反应"), node("span", "发送一条消息，查看原话回复和检索过程。"));
  $("chat").replaceChildren(empty);
}
function messageRow(s, mine) {
  const row = node("div", null, "message" + (mine ? " me" : ""));
  const body = node("div", null, "body");
  row.append(node("span", mine ? "我" : first(s.bot.name), "avatar"), body);
  $("chat").append(row);
  return body;
}
function diagnostics(result) {
  const meta = result.retrieval_meta || {};
  const routes = meta.routes || {};
  const detail = node("details", null, "diag");
  const box = node("div");
  const source = result.used_model ? "模型选句" : result.fallback ? "回退本地" : "本地选句";
  detail.append(node("summary", `${source} · 召回 ${meta.recalled ?? 0} · 冷却过滤 ${meta.cooldown_filtered ?? 0} · 候选 ${meta.candidate_count ?? 0}`));
  const queries = (meta.queries || []).join("、");
  if (meta.reply_intent) box.append(node("p", "回复意图 · " + meta.reply_intent));
  if (meta.mood) box.append(node("p", "语气 · " + meta.mood));
  if (queries) box.append(node("p", "查询词 · " + queries));
  box.append(node("p", `词法 ${routes.lexical ?? 0} · 回应动作 ${routes.act ?? 0} · 向量 ${routes.vector ?? 0} · 探索 ${routes.exploration ?? 0}`));
  if (meta.vector_error) box.append(node("p", "向量检索异常 · " + meta.vector_error, "gold"));
  if (result.corpus_hits?.length) {
    const top = node("details");
    top.append(node("summary", "查看命中原话 · Top " + result.corpus_hits.length));
    const list = node("ol");
    for (const hit of result.corpus_hits) list.append(node("li", [hit.speaker, hit.trigger && hit.trigger + " →", hit.reply].filter(Boolean).join(" ")));
    top.append(list);
    box.append(top);
  }
  detail.append(box);
  detail.open = true;
  return detail;
}
async function simulate(s) {
  const text = $("message").value.trim();
  if (!text || s.sending) return;
  const quote = $("quote").open && $("quotedText").value.trim()
    ? [$("quotedBy").value.trim() || "群友", $("quotedText").value.trim()] : null;
  const body = { message: text, direct: $("direct").checked, use_model: $("useModel").checked,
    history: s.history.slice(-24), quoted_message: quote };
  const turn = ++s.turn;
  const valid = () => current(s) && turn === s.turn;
  s.sending = $("send").disabled = true;
  const chat = $("chat");
  chat.querySelector(".empty")?.remove();
  const bubble = node("div", null, "bubble");
  if (quote) bubble.append(node("blockquote", quote.join(" · ")));
  bubble.append(node("span", text));
  messageRow(s, true).append(bubble);
  const reply = messageRow(s, false);
  reply.append(node("small", "正在检索…"));
  $("message").value = $("quotedText").value = "";
  chat.scrollTop = chat.scrollHeight;
  try {
    const result = await botApi(s, "/simulate", body);
    if (!valid()) return;
    reply.replaceChildren();
    const act = result.action || {};
    const lines = act.bubbles || [];
    if (act.action === "sticker" && act.id) {
      const label = s.saved.stickers.find((a) => a.id === act.id)?.text || "表情包";
      reply.append(thumbnail(s, act.id, label), node("small", label));
    } else if (lines.length) {
      for (const line of lines) reply.append(node("div", line, "bubble"));
    } else reply.append(node("small", "本次保持沉默"));
    reply.append(diagnostics(result));
    s.history.push(["本人", text], ...lines.map((line) => ["机器人", line]));
    s.history = s.history.slice(-24);
  } catch (e) {
    if (!valid()) return;
    reply.replaceChildren(node("p", e.message, "notice err"));
    if (!$("message").value) $("message").value = text;
    if (quote && !$("quotedText").value) $("quotedText").value = quote[1];
  } finally {
    if (valid()) {
      s.sending = $("send").disabled = false;
      chat.scrollTop = chat.scrollHeight;
    }
  }
}
function initChat(s) {
  clearChat(s);
  $("clearChat").onclick = () => clearChat(s);
  $("useModel").onchange = () => {
    if (s.history.length || s.sending) {
      clearChat(s);
      toast("已切换试聊方式，之前的上下文已清空");
    }
    chatHint(s);
  };
  onSubmit("chatForm", () => simulate(s));
  chatHint(s);
}

window.addEventListener("pagehide", () => {
  clearTimers(session);
  clearTimeout(overviewTimer);
});
window.addEventListener("pageshow", (e) => {
  if (!e.persisted) return;
  overview();
  if (session?.bot) { refreshNap(session); refreshJob(session); }
});
overview();
