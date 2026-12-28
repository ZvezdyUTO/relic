import assert from "node:assert/strict";
import { setImmediate as flush } from "node:timers/promises";
import { test } from "node:test";
import { getActiveSession } from "../relic/web/static/js/api.js";
import { nextNapPollDelay, nextOverviewPollDelay } from "../relic/web/static/js/nap-login.js";

const qr = "data:image/png;base64,YQ==";
const waitingQr = { configured: true, has_webui: true, state: "waiting_qr", qrcode_data_uri: qr };
const waitingConfirm = { ...waitingQr, state: "offline", login_phase: "waiting_confirm", can_login: false };
const gatewayOnline = { configured: true, has_webui: true, state: "online" };

test("NapCat poll delay follows popover visibility and login phase", () => {
  const delay = (data, options) => nextNapPollDelay({ data, ...options });
  assert.equal(delay(waitingQr, { popoverOpen: true }), 700);
  assert.equal(delay(waitingQr), 1200);
  assert.equal(delay(waitingConfirm), 700);
  assert.equal(delay({ ...waitingConfirm, login_phase: "initializing" }), 700);
  assert.equal(delay({ ...waitingConfirm, login_phase: "reconnecting" }), 700);
  assert.equal(delay({ ...waitingQr, state: "offline" }, { action: "quick-login" }), 700);
  assert.equal(delay({ ...waitingQr, state: "offline" }), 1500);
  assert.equal(delay({ ...waitingQr, state: "unreachable" }), 1500);
  assert.equal(delay({ ...waitingQr, state: "unreachable" }, { awaitingLogin: true }), 1200);
  assert.equal(delay(gatewayOnline, { popoverOpen: true, runtimeOnline: false }), 700);
  assert.equal(delay(gatewayOnline, { popoverOpen: true, runtimeOnline: true }), 5000);
  assert.equal(delay({ configured: false }, { popoverOpen: true }), 5000);
});

test("overview polls at 600 ms for the duration of the handshake window", () => {
  assert.equal(nextOverviewPollDelay(20000, 5000), 600);
  assert.equal(nextOverviewPollDelay(20000, 19999), 600);
  assert.equal(nextOverviewPollDelay(20000, 20000), 4000);
  assert.equal(nextOverviewPollDelay(0, 5000), 4000);
});

class Element extends EventTarget {
  children = [];
  dataset = {};
  attributes = new Map();
  textContent = "";
  value = "";
  hidden = false;
  className = "";
  validity = { valid: true };
  style = { setProperty() {} };
  selectors = new Map();
  classList = { toggle() {}, contains: name => this.className.split(" ").includes(name), add() {}, remove() {} };

  set src(value) { this.setAttribute("src", value); }
  get src() { return this.getAttribute("src"); }
  get firstElementChild() { return this.children[0]; }
  get lastElementChild() { return this.children.at(-1); }
  setAttribute(key, value) { this.attributes.set(key, String(value)); }
  getAttribute(key) { return this.attributes.get(key) ?? null; }
  removeAttribute(key) { this.attributes.delete(key); }
  append(...items) { this.children.push(...items); }
  prepend(...items) { this.children.unshift(...items); }
  replaceChildren(...items) { this.children = items; }
  replaceWith() {}
  remove() {}
  close() {}
  reset() {}
  scrollIntoView() {}
  setCustomValidity() {}
  cloneNode() { return new Element(); }
  closest() { return this; }
  matches(selector) { return selector === ":popover-open" && this.open === true; }
  getBoundingClientRect() { return { width: 10, left: 0, bottom: 10 }; }
  querySelector(selector) {
    if (!this.selectors.has(selector)) this.selectors.set(selector, new Element());
    return this.selectors.get(selector);
  }
  querySelectorAll() { return []; }
}

test("popover and platform events refresh immediately and login synchronizes the active workspace", async t => {
  const nodes = new Map();
  const el = id => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  const storage = { getItem: () => null, setItem() {} };
  const tabs = ["monitor", "corpus"].map(tab => Object.assign(new Element(), { dataset: { tab } }));
  globalThis.document = Object.assign(new EventTarget(), {
    hidden: false, body: new Element(), getElementById: el, querySelector: el,
    querySelectorAll: selector => selector === "[data-tab]" ? tabs : [],
    createElement: () => new Element(), createElementNS: () => new Element(),
  });
  globalThis.sessionStorage = storage;
  globalThis.window = Object.assign(new EventTarget(), { sessionStorage: storage, scrollTo() {} });
  globalThis.CSS = { supports: () => true };
  globalThis.customElements = { define() {} };
  globalThis.HTMLElement = Element;
  globalThis.Option = Element;
  globalThis.matchMedia = () => new EventTarget();
  globalThis.ResizeObserver = globalThis.IntersectionObserver = class {
    observe() {}
    disconnect() {}
  };
  el("connectionFields").content = new Element();
  for (const id of ["newForm", "editForm", "webForm"]) {
    const form = el(id);
    form.elements = Object.fromEntries(["platform", "bot_id", "name", "self_id", "webui_url", "webui_token"]
      .map(field => [field, new Element()]));
    form.elements.namedItem = field => form.elements[field];
  }
  const panel = el("nap");
  panel.popover = "";
  const toggle = newState => {
    panel.dispatchEvent(Object.assign(new Event("beforetoggle"), { newState }));
    panel.open = newState === "open";
  };

  let now = 10000;
  t.mock.method(Date, "now", () => now);
  const timers = new Map();
  t.mock.method(globalThis, "setTimeout", (fn, delay) => {
    const id = Symbol();
    timers.set(id, { fn, delay });
    return id;
  });
  t.mock.method(globalThis, "clearTimeout", id => timers.delete(id));
  const runTimer = delay => {
    const found = [...timers].find(([, timer]) => timer.delay === delay);
    assert.ok(found, `expected a pending ${delay} ms timer`);
    timers.delete(found[0]);
    now += delay;
    found[1].fn();
  };

  const requests = [];
  const count = endpoint => requests.filter(path => path.endsWith(endpoint)).length;
  const response = data => ({ ok: true, json: async () => data });
  const bot = { bot_id: "alice", name: "小雨", platform: "onebot_v11", active: true, connected: true, online: false };
  const state = { reply_mode: "corpus", persona: "", enabled_groups: [], quiet_hours: [1, 7],
    auto_collect: { enabled: false, targets: [] } };
  let status = waitingQr;
  let refreshQr;
  let stream;
  t.mock.method(globalThis, "fetch", async path => {
    requests.push(path);
    if (path.endsWith("/overview")) return response({ bots: [{ ...bot }], api: {}, version: "test" });
    if (path.endsWith("/state")) return response({
      bot: { ...bot }, state, groups: {}, persona_memory: {}, corpus: { total_pairs: 0, batches: [] },
    });
    if (path.endsWith("/napcat/status")) return response(await status);
    if (path.endsWith("/napcat/refresh-qr")) return response(await refreshQr);
    if (path.endsWith("/persona-memory")) return response({});
    if (path.endsWith("/stream")) return { ok: true, body: new ReadableStream({ start(controller) { stream = controller; } }) };
    return new Promise(() => {});
  });
  t.after(() => {
    getActiveSession()?.controller.abort();
    stream?.close();
  });

  await import("../relic/web/static/js/main.js");
  await flush();
  assert.equal(el("problem").children[0]?.textContent, undefined);
  assert.equal(count("/napcat/status"), 1);
  assert.equal(el("napLogin").hidden, false);
  assert.equal(el("qr").src, qr);

  let finishStatus;
  status = new Promise(resolve => { finishStatus = resolve; });
  toggle("open");
  assert.equal(count("/napcat/status"), 2);
  assert.ok(![...timers.values()].some(timer => timer.delay === 1200));
  toggle("closed");
  toggle("open");
  assert.equal(count("/napcat/status"), 2);

  let finishRefresh;
  refreshQr = new Promise(resolve => { finishRefresh = resolve; });
  const refreshing = el("refreshQr").onclick();
  assert.equal(count("/napcat/refresh-qr"), 1);
  assert.ok(el("napLogin").inert);
  finishStatus(waitingQr);
  await flush();
  assert.ok(el("napLogin").inert);
  finishRefresh(waitingConfirm);
  await refreshing;
  assert.equal(el("napLogin").inert, false);
  await flush();
  assert.match(el("napState").textContent, /已扫码 · 等待确认/);
  assert.match(el("napState").className, /warn/);
  assert.equal(el("qr").src, null);

  status = gatewayOnline;
  runTimer(700);
  await flush();
  assert.equal(count("/overview"), 2);
  assert.equal(count("/persona-memory"), 1);
  assert.ok(el("napLogin").hidden);
  assert.equal(el("qr").src, null);
  assert.match(el("napState").textContent, /已连接/);
  assert.match(el("napState").className, /good/);
  assert.equal(el("monitorNapToggle").querySelector(".track-check").textContent, "在线");
  assert.ok([...timers.values()].some(timer => timer.delay === 600));

  runTimer(700);
  await flush();
  assert.equal(count("/persona-memory"), 1);

  bot.online = true;
  const checksBeforeOnline = count("/napcat/status");
  runTimer(600);
  await flush();
  assert.equal(count("/napcat/status"), checksBeforeOnline + 1);
  assert.equal(getActiveSession().fastOverviewUntil, 0);
  assert.ok([...timers.values()].some(timer => timer.delay === 4000));

  assert.ok(stream, "monitor SSE did not start");
  const counts = () => [count("/overview"), count("/napcat/status")];
  const sendPlatformStatus = (...payloads) => stream.enqueue(new TextEncoder().encode(
    payloads.map(payload => `data: ${JSON.stringify({ type: "platform_status", ...payload })}\n\n`).join(""),
  ));
  const before = counts();
  sendPlatformStatus({ status: "连接中" }, { status: "重连中" });
  await flush();
  assert.deepEqual(counts(), before);

  sendPlatformStatus({ status: "已验证" });
  await flush();
  assert.deepEqual(counts(), before.map(value => value + 1));
  assert.ok(![...timers.values()].some(timer => timer.delay === 200));

  sendPlatformStatus({ status: "已连接", self_id: "100001" }, { status: "已连接", online: true });
  await flush();
  assert.deepEqual(counts(), before.map(value => value + 1));
  assert.equal([...timers.values()].filter(timer => timer.delay === 200).length, 1);
  runTimer(200);
  await flush();
  assert.deepEqual(counts(), before.map(value => value + 2));

  sendPlatformStatus({ status: "重连中", online: false });
  await flush();
  assert.deepEqual(counts(), before.map(value => value + 2));
  assert.ok([...timers.values()].some(timer => timer.delay === 200));
  window.dispatchEvent(new Event("pagehide"));
  assert.ok(![...timers.values()].some(timer => timer.delay === 200));
  await flush();
  assert.deepEqual(counts(), before.map(value => value + 2));
});
