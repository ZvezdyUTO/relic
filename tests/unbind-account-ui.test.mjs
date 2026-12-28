import assert from "node:assert/strict";
import { test } from "node:test";
import { applyBotPatch, initAccount, showGatewayAccount } from "../relic/web/static/js/account.js";
import { nextSeq, setActiveSession } from "../relic/web/static/js/api.js";

globalThis.customElements = { define() {} };
globalThis.HTMLElement = class {};
const { buildBotPayloadFromForm, initRoomSync, initRules } = await import("../relic/web/static/js/tabs/rules.js");

function element() {
  return {
    children: [], textContent: "", className: "", dataset: {}, validity: { valid: true },
    get classList() {
      return { contains: name => this.className.split(/\s+/).includes(name), add() {}, toggle() {} };
    },
    append(...items) { this.children.push(...items); },
    prepend(...items) { this.children.unshift(...items); },
    replaceChildren(...items) { this.children = items; },
    addEventListener() {}, setCustomValidity() {},
    setAttribute(key, value) { this[key] = value; },
    querySelector() { return this; },
    querySelectorAll() { return []; },
    getBoundingClientRect() { return { width: 0 }; },
    showModal() {}, remove() {},
    close(value) { this.returnValue = value; this.onclose?.(); },
  };
}

function setup(t, bot = {}) {
  const nodes = new Map();
  const el = id => {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
  };
  globalThis.document = { getElementById: el, body: element(), createElement: element, createElementNS: element };
  globalThis.sessionStorage = { getItem: () => null };
  t.mock.method(globalThis, "setTimeout", () => 0);
  const calls = [], requests = [];
  const s = {
    bot: { name: "小雨", platform: "onebot_v11", self_id: "100001", active: true,
      connected: true, online: true, live_reply: true, ...bot },
    saved: { live_reply: true, persona: "原文" }, state: { live_reply: true, persona: "草稿" },
    rev: 4, seq: nextSeq(), controller: new AbortController(), napSeq: 0, path: "bots/alice",
    fillConnection() { calls.push("fill"); fields.self_id.value = s.bot.self_id; },
    updateDraft() { calls.push("draft"); },
    refreshSafety() { calls.push("safety"); },
  };
  setActiveSession(s);
  t.after(() => setActiveSession(null));
  const fields = el("editForm").elements = { self_id: { value: s.bot.self_id }, owner: { value: "12345" } };
  const reply = (data, status = 200) => ({ ok: status === 200, status, json: async () => data });
  t.mock.method(globalThis, "fetch", async (url, options) => {
    requests.push([url, options.method, options.headers["X-Relic"], options.body && JSON.parse(options.body)]);
    if (url.endsWith("/state")) return s.stateResponse;
    return s.response || reply({ rev: 5, config_rev: 8, account_unbound: true, napcat: { local: true, stopped: true } });
  });
  initAccount(s, {
    patchRole: applyBotPatch, overview() { calls.push("overview"); }, refreshNap() { calls.push("nap"); },
  });
  function confirm(accept = true) {
    const dialog = document.body.children.at(-1);
    const message = dialog.children[1].children[0].textContent;
    dialog.children[2].children[Number(accept)].onclick();
    return message;
  }
  return { el, fields, s, requests, calls, confirm, reply };
}

function setupRules(t, bot = {}) {
  const ctx = setup(t, { bot_id: "alice", ws_url: "ws://localhost", config_rev: 7, ...bot });
  const { s, el, fields } = ctx;
  Object.assign(document, { addEventListener() {}, querySelector: el });
  globalThis.ResizeObserver = class { observe() {} };
  globalThis.Option = class {};
  t.mock.method(globalThis, "FormData", function (form) {
    return Object.entries(form.elements).filter(([, field]) => !field.disabled && field.value !== undefined)
      .map(([key, field]) => [key, field.value]);
  });
  el("connectionFields").content = { cloneNode: element };
  Object.assign(fields, {
    namedItem(key) { return this[key]; }, name: { closest: element }, platform: {}, bot_id: {}, ws_url: {},
  });
  s.rooms = new Map();
  s.groups = {};
  Object.assign(s.saved, {
    enabled_groups: [], quiet_hours: [0, 0], auto_collect: { enabled: false, targets: [] },
  });
  initRules(s, { patchRole: applyBotPatch, chatHint() {}, refreshNap() {} });
  s.state.persona = "草稿";
  return ctx;
}

test("both entry points confirm the displayed QQ and keep all unrelated drafts", async t => {
  const { el, fields, s, calls, requests, confirm, reply } = setupRules(t);
  s.stateResponse = reply({
    bot: { ...s.bot, self_id: "", active: false, connected: false, online: false, status: "已解绑账号", config_rev: 8, account_unbound: true },
    rev: 6,
    state: { ...s.saved, live_reply: false, quiet_hours: [1, 7] },
    groups: {},
  });
  assert.equal(el("unbindAccount").onclick, el("napUnbind").onclick);
  assert.equal(el("napUnbind").textContent, "解绑 QQ");
  assert.equal(el("napUnbind").hidden, false);
  assert.equal(fields.self_id.readOnly, true);
  fields.owner.value = "12345";
  el("editForm").oninput();
  const pending = el("unbindAccount").onclick();
  assert.equal(requests.length, 0);
  const text = confirm();
  assert.match(text, /角色「小雨」解绑 QQ 100001.*角色本身、语料、人格、记忆、表情包.*群聊.*私聊.*完整保留/);
  assert.match(text, /立即断开连接.*自动开启全局保险/);
  assert.match(text, /NapCat.*清除自动登录配置.*停止/);
  await pending;
  assert.deepEqual(requests, [
    ["/api/bots/alice/unbind", "POST", "1", { expected_self_id: "100001" }],
    ["/api/bots/alice/state", "GET", undefined, undefined],
  ]);
  assert.equal(s.rev, 6);
  assert.deepEqual([s.saved.live_reply, s.state.live_reply, s.saved.persona, s.state.persona], [false, false, "原文", "草稿"]);
  assert.deepEqual(s.saved.quiet_hours, [1, 7]);
  assert.deepEqual(s.state.quiet_hours, [1, 7]);
  assert.deepEqual([s.bot.account_unbound, s.bot.config_rev, s.connectionConfigRev], [true, 8, 7]);
  assert.deepEqual([s.bot.self_id, s.bot.active, s.bot.connected, s.bot.online, s.bot.live_reply, s.bot.status],
    ["", false, false, false, false, "已解绑账号"]);
  assert.deepEqual(calls, ["nap", "overview"]);
  assert.equal(s.connectionDirty, true);
  assert.equal(fields.owner.value, "12345");
  assert.deepEqual(fields.self_id, { value: "", readOnly: false });
  assert.ok(el("napUnbind").hidden && el("unbindAccount").hidden);
  assert.equal(el("unboundConnHint").hidden, false);
  assert.equal(el("napUnbound").hidden, false);
  assert.match(el("napError").textContent, /本机网关已停止.*扫码/);
  assert.equal(el("toast").textContent, el("editMsg").textContent);
});

test("failed state refresh after unbind keeps old revisions and enables safety locally", async t => {
  const { s, el, confirm, reply, requests } = setupRules(t);
  s.stateResponse = reply({ error: "同步失败" }, 502);
  const pending = el("napUnbind").onclick();
  confirm();
  await pending;
  assert.deepEqual(requests.map(([url]) => url), ["/api/bots/alice/unbind", "/api/bots/alice/state"]);
  assert.deepEqual([s.rev, s.saved.live_reply, s.state.live_reply], [4, false, false]);
  assert.deepEqual([s.saved.persona, s.state.persona], ["原文", "草稿"]);
  assert.equal(el("safetyLabel").textContent, "已开启");
  assert.equal(s.connectionConfigRev, 7);
  assert.equal(s.bot.account_unbound, true);
  assert.match(el("editMsg").textContent, /已解绑 QQ/);
});

test("clean unbind syncs latest connection fields and config_rev together from /state", async t => {
  const { s, el, fields, confirm, reply } = setupRules(t);
  s.stateResponse = reply({
    bot: {
      ...s.bot,
      owner: "999999",
      ws_url: "ws://127.0.0.1:19999",
      self_id: "",
      active: false,
      status: "已解绑账号",
      config_rev: 9,
      account_unbound: true,
    },
    rev: 6,
    state: { ...s.saved, live_reply: false },
    groups: {},
  });
  const pending = el("napUnbind").onclick();
  confirm();
  await pending;
  assert.equal(s.connectionDirty, false);
  assert.equal(s.connectionConfigRev, 9);
  assert.equal(fields.owner.value, "999999");
  assert.equal(fields.ws_url.value, "ws://127.0.0.1:19999");
});

test("an older settings poll cannot advance the revision while unbinding", async t => {
  const { s, el, confirm, reply } = setupRules(t);
  let finishPoll, finishUnbind;
  s.bot.live_reply = false;
  s.stateResponse = new Promise(resolve => { finishPoll = resolve; });
  const poll = s.refreshSettings();
  s.response = new Promise(resolve => { finishUnbind = resolve; });
  const pending = el("napUnbind").onclick();
  confirm();
  finishPoll(reply({ rev: 5, state: { ...s.saved, live_reply: false }, groups: {} }));
  await poll;
  assert.equal(s.saving, true);
  assert.equal(s.rev, 4);
  s.stateResponse = reply({ rev: 6, state: { ...s.saved, live_reply: false }, groups: {} });
  finishUnbind(reply({ rev: 6, config_rev: 8, account_unbound: true }));
  await pending;
  assert.equal(s.rev, 6);
  assert.equal(s.safetyStale, false);
});

test("overview keeps the draft revision through a 409 until the user resets the connection form", async t => {
  const { s, el, fields, requests, reply } = setupRules(t, { config_rev: 0 });
  fields.owner.value = "12345";
  el("editForm").oninput();
  applyBotPatch(s, { config_rev: 1, owner: "67890" });
  assert.deepEqual([s.bot.config_rev, s.connectionConfigRev, fields.owner.value], [1, 0, "12345"]);
  s.response = reply({ error: "连接配置已变更" }, 409);
  el("editForm").onsubmit({ preventDefault() {} });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests.length, 1);
  const [url, method, header, body] = requests[0];
  assert.deepEqual([url, method, header], ["/api/bots", "POST", "1"]);
  assert.deepEqual([body.expected_config_rev, body.self_id, body.owner], [0, "100001", "12345"]);
  applyBotPatch(s, { self_id: "", active: false, account_unbound: true, config_rev: 2 });
  assert.equal(el("editMsg").textContent, "连接配置已变更");
  assert.deepEqual([s.connectionConfigRev, fields.self_id.value, fields.owner.value], [0, "", "12345"]);
  el("discardConnection").onclick();
  assert.equal(el("editMsg").textContent, "");
  assert.deepEqual([s.connectionConfigRev, s.connectionDirty, fields.owner.value], [2, false, "67890"]);
  applyBotPatch(s, { config_rev: 3, owner: "76543" });
  assert.deepEqual([s.connectionConfigRev, fields.owner.value], [3, "76543"]);
});

test("new roles and legacy connection edits omit expected_config_rev", async t => {
  const { s, el, requests, reply } = setupRules(t, { config_rev: undefined });
  assert.equal(s.connectionConfigRev, null);
  assert.ok(!Object.hasOwn(buildBotPayloadFromForm({ ...s.bot, config_rev: 8 }), "expected_config_rev"));
  s.response = reply({});
  s.stateResponse = reply({ bot: { ...s.bot, config_rev: 1 } });
  el("editForm").onsubmit({ preventDefault() {} });
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(!Object.hasOwn(requests[0][3], "expected_config_rev"));
  assert.equal(s.connectionConfigRev, 1);
});

test("startup failure is not an unbind and explicit flags override legacy status in both directions", async t => {
  const { s, el, requests } = setup(t, { self_id: "", active: false, status: "启动失败" });
  assert.ok(el("napUnbound").hidden && el("unboundConnHint").hidden);
  await el("reconnectRole").onclick();
  assert.equal(requests.length, 0);
  applyBotPatch(s, { status: "已解绑账号" });
  assert.equal(el("napUnbound").hidden, false);
  applyBotPatch(s, { account_unbound: false });
  assert.equal(el("napUnbound").hidden, true);
  assert.equal(el("autoConnHint").hidden, false);
  applyBotPatch(s, { status: "启动失败" });
  applyBotPatch(s, { account_unbound: true });
  assert.equal(el("napUnbound").hidden, false);
  assert.equal(el("autoConnHint").hidden, true);
});

test("Webhook confirmation, cancellation and rebind guidance omit NapCat", async t => {
  const { s, el, confirm, requests, calls, reply } = setup(t, { platform: "generic_webhook", self_id: "agent.a" });
  assert.equal(el("unbindAccount").textContent, "解绑账号");
  assert.equal(el("napUnbind").textContent, "解绑账号");
  const cancelled = el("napUnbind").onclick();
  const message = confirm(false);
  await cancelled;
  assert.match(message, /解绑账号 agent\.a/);
  assert.doesNotMatch(message, /NapCat|QQ/);
  assert.equal(requests.length, 0);
  s.response = reply({ rev: "5" });
  const pending = el("napUnbind").onclick();
  confirm();
  await pending;
  assert.equal(s.rev, 4);
  assert.ok(calls.includes("fill"));
  assert.match(el("napUnboundText").textContent, /Webhook 推送.*重新连接/);
  assert.match(el("editMsg").textContent, /Webhook/);
});

test("busy operations and an account change during confirmation prevent unbinding", async t => {
  const { s, el, requests, confirm } = setup(t);
  for (const key of ["saving", "groupSaving", "napBusy"]) {
    s[key] = true;
    await el("napUnbind").onclick();
    assert.match(el("toast").textContent, /稍候/);
    s[key] = false;
  }
  assert.equal(document.body.children.length, 0);
  const pending = el("napUnbind").onclick();
  applyBotPatch(s, { self_id: "200002" });
  confirm();
  await pending;
  assert.equal(requests.length, 0);
  assert.match(el("toast").textContent, /绑定账号已变更/);
});

test("gateway status updates preserve warnings and distinguish online and offline accounts", async t => {
  const { el, s, confirm, reply } = setup(t);
  s.response = reply({ napcat_warning: "<未停止>", napcat: { local: false } });
  showGatewayAccount(s, { online: true, uin: "100001" });
  const pending = el("napUnbind").onclick();
  confirm();
  await pending;
  assert.match(el("napUnboundText").textContent, /当前在线账号为 100001.*退出原账号.*确认目标账号/);
  applyBotPatch(s, { active: 0 });
  showGatewayAccount(s, { online: false, uin: "100001" });
  assert.match(el("napUnboundText").textContent, /重启本机网关扫码或切换外部网关账号/);
  for (const id of ["napError", "editMsg"]) {
    assert.match(el(id).className, /warn/);
    assert.match(el(id).textContent, /<未停止>.*外部网关/);
  }
});

test("reconnect uses saved settings, preserves typed ID until overview binds an account", async t => {
  const { s, fields, el, reply, requests, calls } = setup(t, { active: false, self_id: "", account_unbound: true });
  s.connectionDirty = true;
  fields.self_id.value = "123456";
  s.response = reply({ active: true, status: "连接中", account_unbound: false, config_rev: 9 });
  await el("reconnectRole").onclick();
  assert.deepEqual(requests, [["/api/bots/alice/connect", "POST", "1", {}]]);
  assert.ok(s.bot.active);
  assert.deepEqual([s.bot.account_unbound, s.bot.config_rev], [false, 9]);
  assert.equal(s.bot.status, "连接中");
  assert.ok(el("napUnbound").hidden && el("unboundConnHint").hidden && el("napUnbind").hidden);
  assert.deepEqual(fields.self_id, { value: "123456", readOnly: false });
  assert.ok(calls.includes("overview") && calls.includes("nap"));
  applyBotPatch(s, { self_id: "200002" });
  assert.deepEqual(fields.self_id, { value: "200002", readOnly: true });
  assert.equal(el("unbindAccount").hidden, false);
  applyBotPatch(s, { self_id: "", active: false, account_unbound: true });
  assert.deepEqual(fields.self_id, { value: "", readOnly: false });
  assert.equal(el("napUnbound").hidden, false);
  assert.equal(fields.owner.value, "12345");
});

test("failed unbind and reconnect retain state and release controls for retry", async t => {
  const { el, s, confirm, reply } = setup(t);
  s.response = reply({ error: "绑定账号已变更" }, 409);
  const pending = el("unbindAccount").onclick();
  confirm();
  await pending;
  assert.equal(s.bot.self_id, "100001");
  assert.equal(s.saved.live_reply, true);
  assert.equal(el("editMsg").textContent, "绑定账号已变更");
  applyBotPatch(s, { active: false, self_id: "", account_unbound: true });
  for (const id of ["napError", "editMsg"]) {
    assert.equal(el(id).textContent, "绑定账号已变更");
    assert.ok(el(id).classList.contains("err"));
  }
  s.response = reply({ detail: "启动失败" }, 502);
  await el("reconnectRole").onclick();
  assert.equal(el("napError").textContent, "启动失败");
  assert.equal(el("napUnbound").hidden, false);
  assert.equal(s.bot.active, false);
  assert.ok(!s.saving && !s.napBusy && !el("botView").inert);
  applyBotPatch(s, { status: "已解绑账号" });
  for (const id of ["napError", "editMsg"]) assert.equal(el(id).textContent, "启动失败");
  s.response = reply({ status: "连接中", account_unbound: false });
  const retry = el("reconnectRole").onclick();
  for (const id of ["napError", "editMsg"]) assert.equal(el(id).textContent, "");
  await retry;
  for (const id of ["napError", "editMsg"]) assert.ok(el(id).classList.contains("good"));
});

test("inactive room sync skips requests and ignores a late failure after unbinding", async t => {
  const { el, s, requests, reply } = setup(t, { active: false });
  initRoomSync(s);
  el("groupSync").textContent = "旧错误";
  await s.refreshRooms();
  assert.equal(el("groupSync").textContent, "");
  assert.equal(el("toast").textContent, "");
  await el("refreshRooms").onclick();
  assert.equal(el("toast").textContent, "角色当前未连接，请先重新连接后再刷新群聊");
  assert.equal(requests.length, 0);
  s.bot.active = true;
  s.response = reply({ error: "离线" }, 502);
  const pending = s.refreshRooms();
  applyBotPatch(s, { active: false, self_id: "" });
  await pending;
  assert.equal(requests.length, 1);
  assert.equal(el("groupSync").textContent, "");
  assert.equal(el("refreshRooms").disabled, false);
});

test("a second reconnect cannot start while the first request is pending", async t => {
  const { s, el, reply, requests } = setup(t, { active: false, self_id: "", account_unbound: true });
  let finish;
  s.response = new Promise(resolve => { finish = resolve; });
  const pending = el("reconnectRole").onclick();
  assert.ok(s.saving && s.napBusy);
  await el("reconnectRole").onclick();
  assert.equal(requests.length, 1);
  assert.match(el("toast").textContent, /稍候/);
  finish(reply({ active: true, status: "连接中" }));
  await pending;
  assert.ok(!s.saving && !s.napBusy);
});
