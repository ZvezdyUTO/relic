import assert from "node:assert/strict";
import { test } from "node:test";
import { nextSeq, setActiveSession } from "../relic/web/static/js/api.js";
import { renderActivity, renderBoard } from "../relic/web/static/js/tabs/harness-board.js";
import { chatHint, initChat } from "../relic/web/static/js/tabs/sandbox.js";

function element() {
  return {
    children: [], classList: { toggle() {} },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    setAttribute(key, value) { this[key] = value; },
    querySelector() { return null; },
  };
}
const all = node => [node, ...(node.children || []).flatMap(all)];

function setup() {
  const elements = new Map();
  const byId = id => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  globalThis.document = {
    createElement: element, createElementNS: element, querySelectorAll: () => [], getElementById: byId,
  };
  const label = { hidden: true };
  byId("simAllowTools").closest = selector => selector === "label" ? label : null;
  return byId;
}

test("AI sandbox needs a model, while corpus mode still supports offline chat", () => {
  const byId = setup();
  const s = { bot: { name: "角色" }, saved: {}, state: { reply_mode: "ai" }, turn: 0 };
  const hint = byId("chatHint"), send = byId("send"), model = byId("useModel");
  model.checked = false;
  initChat(s);
  assert.match(hint.textContent, /离线本地匹配/);
  assert.equal(send.disabled, false);
  s.saved.reply_mode = "ai";
  chatHint(s);
  assert.match(hint.textContent, /AI 直回需要接入 Harness 或大模型/);
  byId("clearChat").onclick();
  assert.equal(send.disabled, true);
  byId("message").value = "测试";
  byId("chatForm").onsubmit({ preventDefault() {} });
  assert.equal(byId("message").value, "测试");
  model.checked = true;
  model.onchange();
  assert.equal(send.disabled, false);
  assert.match(hint.textContent, /AI 直回.*生成回复/);
  assert.doesNotMatch(hint.textContent, /语料|调用工具/);
  s.saved.allow_harness_tools = true;
  byId("recordTrace").onchange();
  const tools = byId("simAllowTools");
  assert.equal(tools.closest("label").hidden, false);
  assert.equal(tools.checked, false);
  assert.match(hint.textContent, /试聊默认不执行真实工具，如需测试工具请勾选本轮允许调用工具/);
  tools.checked = true;
  tools.onchange();
  assert.match(hint.textContent, /本轮允许调用真实工具/);
  s.saved.allow_harness_tools = false;
  chatHint(s);
  assert.equal(tools.closest("label").hidden, true);
  assert.equal(tools.checked, false);
  s.saved.allow_harness_tools = true;
  chatHint(s);
  tools.checked = true;
  s.saved.reply_mode = "corpus";
  chatHint(s);
  assert.equal(tools.closest("label").hidden, true);
  assert.equal(tools.checked, false);
  assert.match(hint.textContent, /全量去重语料/);
});

test("sandbox submits the saved revision and consumes tool consent even on a 409", async t => {
  const byId = setup();
  const s = { bot: { name: "角色" }, saved: { reply_mode: "ai", allow_harness_tools: true },
    rev: 7, turn: 0, controller: new AbortController(), seq: nextSeq(), path: "bots/test" };
  setActiveSession(s);
  t.after(() => setActiveSession(null));
  globalThis.sessionStorage = { getItem() { return null; } };
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    requests.push({ url, ...JSON.parse(options.body) });
    const conflict = requests.length === 2;
    return { ok: !conflict, status: conflict ? 409 : 200, async json() { return {}; } };
  });
  byId("useModel").checked = true;
  const tools = byId("simAllowTools");
  tools.checked = true;
  initChat(s);
  const submit = () => new Promise(resolve => {
    Object.defineProperty(byId("send"), "disabled", {
      configurable: true, set(value) { if (!value) resolve(); },
    });
    byId("message").value = "试聊";
    byId("chatForm").onsubmit({ preventDefault() {} });
  });
  await submit();
  tools.checked = true;
  tools.onchange();
  await submit();
  assert.equal(tools.checked, false);
  assert.equal(byId("message").value, "试聊");
  assert.ok(all(byId("chat")).some(n => /刷新.*同步最新设置/.test(n.textContent)));
  s.rev = 8;
  await submit();
  s.saved.reply_mode = "corpus";
  chatHint(s);
  tools.checked = true;
  await submit();
  assert.deepEqual(requests.map(r => [r.expected_rev, r.allow_tools]), [[7, false], [7, true], [8, false], [8, false]]);
  assert.ok(requests.every(r => r.url === "/api/bots/test/simulate"));
});

test("AI sandbox shows generation while the model request is pending", async t => {
  const byId = setup();
  const s = { bot: { name: "角色" }, saved: { reply_mode: "ai", allow_harness_tools: true }, turn: 0,
    controller: new AbortController(), seq: nextSeq(), path: "bots/test" };
  setActiveSession(s);
  globalThis.sessionStorage = { getItem() { return null; } };
  t.mock.method(globalThis, "fetch", async () => ({
    ok: true, async json() { return { action: { bubbles: ["你好"] } }; },
  }));
  byId("useModel").checked = true;
  initChat(s);
  const tools = byId("simAllowTools");
  tools.checked = true;
  tools.onchange();
  const finished = new Promise(resolve => Object.defineProperty(byId("send"), "disabled", {
    set(value) { if (!value) resolve(); },
  }));
  byId("message").value = "测试";
  byId("chatForm").onsubmit({ preventDefault() {} });
  assert.ok(all(byId("chat")).some(n => n.textContent?.startsWith("正在由 AI 生成回复…")));
  assert.equal(tools.disabled, true);
  assert.match(byId("chatHint").textContent, /本轮允许调用真实工具/);
  await finished;
  assert.equal(tools.checked, false);
  assert.equal(tools.disabled, false);
  assert.match(byId("chatHint").textContent, /默认不执行真实工具/);
  assert.deepEqual(s.history, [["本人", "测试"], ["机器人", "你好"]]);
  setActiveSession(null);
});

test("Harness room mode is independent from live session tool permissions", () => {
  setup();
  globalThis.Option = class { constructor(name, id) { this.textContent = name; this.value = id; } };
  const session = { bot_id: "ai", chat_key: "group", harness_id: "a", state: "thinking" };
  const route = { backend: "acp:a", model: "m" };
  const s = { models: {
    config: { harnesses: [{ id: "a", enabled: true }], routing: { proactive_gate: route, primary: route } },
    runtime: { harnesses: [{ id: "a", catalog: { models: [{ id: "m" }] } }], active_sessions: [session] },
    rooms: [{ bot_id: "ai", reply_mode: "ai", chat_key: "group", override: {} },
      { bot_id: "legacy", chat_key: "group", override: {} }],
  } };
  renderBoard(s, () => {});
  const [ai, legacy] = s.tiles;
  assert.ok(all(ai.article).some(n => n.textContent === "AI 直回"));
  assert.ok(all(ai.article).some(n => n["aria-label"]?.endsWith("生成回复模型")));
  assert.ok(all(legacy.article).some(n => n["aria-label"]?.endsWith("选择回复模型")));
  assert.ok(!all(legacy.article).some(n => n.textContent === "AI 直回"));
  assert.doesNotMatch(ai.activity.title, /工具/);
  session.allow_tools = true;
  renderActivity(s);
  assert.match(ai.activity.title, /允许调用工具/);
  assert.doesNotMatch(legacy.activity.title, /工具/);
  session.allow_tools = false;
  renderActivity(s);
  assert.doesNotMatch(ai.activity.title, /工具/);
});
