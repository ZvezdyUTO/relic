import assert from "node:assert/strict";
import { test } from "node:test";
import { initTuning, ruleOverrideCount } from "../relic/web/static/js/tabs/tuning.js";

function element(tag) {
  return {
    tag, children: [], dataset: {}, classList: { add() {}, toggle() {} },
    append(...nodes) { this.children.push(...nodes); },
    prepend(...nodes) { this.children.unshift(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    setAttribute(key, value) { this[key] = value; },
    close() { this.open = false; },
    showModal() { this.open = true; },
    get valueAsNumber() { return Number(this.value); },
  };
}

function setup() {
  const root = element("div");
  globalThis.document = { createElement: element, createElementNS: element, getElementById: () => root };
  const state = {
    reply_policy: {
      text_cooldown_sec: 604800, text_avoid_recent_count: 30, direct_reply_prob: 1,
      bubble_range: [2, 5], bubble_delay_range: [10, 20],
    },
    group_policies: { x: { text_cooldown_sec: 60, model_id: "custom" }, y: { text_avoid_recent_count: 5 } },
  };
  const writes = [];
  const changed = () => writes.push(structuredClone(state));
  const saved = structuredClone(state);
  const tuning = initTuning({ saved, state, controller: new AbortController() }, {
    changed, savePolicy(apply) { apply(state); changed(); return true; },
  });
  const all = node => [node, ...node.children.flatMap(all)];
  const find = label => all(root).find(n => n.textContent === label);
  const input = label => all(root).find(n => n.tag === "input" && n["aria-label"] === label);
  const summary = () => all(root).find(n => n.className === "tc-reuse").children[0].textContent;
  const dialog = root.children.at(-1);
  const undo = root.children[1].children.at(-1);
  return { tuning, state, saved, cards: root.children[0].children, writes, find, input, summary, dialog, undo };
}

test("only saved AI mode hides corpus reuse, preserving room overrides", () => {
  const { tuning, state, saved, cards, writes, input } = setup();
  state.reply_mode = "ai";
  tuning.paint("x");
  assert.equal(cards[1].hidden, false);
  saved.reply_mode = "ai";
  for (const id of ["", "x", "y"]) {
    tuning.paint(id);
    assert.deepEqual(cards.filter(card => !card.hidden), [cards[0], cards[2]]);
  }
  saved.reply_mode = "corpus";
  tuning.paint("x");
  assert.equal(cards[1].hidden, false);
  assert.equal(input("原话冷却时间").valueAsNumber, 60);
  tuning.paint("y");
  assert.equal(input("原话避重条数").valueAsNumber, 5);
  assert.equal(writes.length, 0);
});

test("per-room changes support zero time, time-only cooldown and inheritance", () => {
  const { tuning, state, writes, find, input, summary } = setup();
  tuning.paint("x");
  const seconds = input("原话冷却时间");
  assert.equal(seconds.valueAsNumber, 60);
  assert.match(summary(), /1 分钟.*30 条/);
  seconds.validity = { valid: true };
  seconds.value = "0";
  seconds.onchange();
  assert.equal(state.group_policies.x.text_cooldown_sec, 0);
  assert.match(summary(), /已关闭/);
  assert.equal(ruleOverrideCount(state.group_policies.x), 1);
  find("小语料 · 10 分钟 / 0 条").onclick();
  assert.equal(writes.length, 2);
  assert.deepEqual(state.group_policies.x, { text_cooldown_sec: 600, text_avoid_recent_count: 0, model_id: "custom" });
  assert.match(summary(), /10 分钟/);
  assert.equal(ruleOverrideCount(state.group_policies.x), 2);
  seconds.value = "604800";
  seconds.onchange();
  assert.deepEqual(state.group_policies.x, { text_avoid_recent_count: 0, model_id: "custom" });
  tuning.paint("y");
  assert.match(summary(), /7 天.*5 条/);
  seconds.validity = { valid: false };
  seconds.value = "2592001";
  seconds.onchange();
  assert.equal(seconds.valueAsNumber, 604800);
  assert.equal(writes.length, 3);
});

test("the small-corpus preset confirms and undoes both global fields in one write each", async () => {
  const { tuning, state, writes, find, dialog, undo } = setup();
  tuning.paint("");
  const original = structuredClone(state);
  find("小语料 · 10 分钟 / 0 条").onclick();
  assert.equal(dialog.open, true);
  assert.equal(writes.length, 0);
  assert.deepEqual(state, original);
  await find("应用到全部群聊").onclick();
  assert.equal(writes.length, 1);
  assert.equal(state.reply_policy.text_cooldown_sec, 600);
  assert.equal(state.reply_policy.text_avoid_recent_count, 0);
  assert.deepEqual(state.group_policies, { x: { model_id: "custom" } });
  await undo.onclick();
  assert.equal(writes.length, 2);
  assert.deepEqual(state, original);
});
