import assert from "node:assert/strict";
import { test } from "node:test";
import { pokePolicy, pokePolicyError } from "../relic/web/static/js/tabs/poke.js";
import { saveGroupChanges, syncSettings } from "../relic/web/static/js/tabs/settings-draft.js";
import { initTuning, ruleOverrideCount } from "../relic/web/static/js/tabs/tuning.js";

globalThis.customElements = { define() {} };
globalThis.HTMLElement = class {};
const { ensurePolicy } = await import("../relic/web/static/js/tabs/rules.js");

const defaults = { enabled: false, scope: "per_user", reset_sec: 300, overflow_mode: "clamp", steps: [] };
const step = { preset_text: "", call_model: false, poke_back: false };

test("missing poke settings and partial steps get independent defaults", () => {
  const state = { group_policies: { x: { model_id: "m" }, y: { poke_policy: { reset_sec: 0 } } } };
  ensurePolicy(state);
  assert.deepEqual(state.poke_policy, defaults);
  assert.deepEqual(state.group_policies.x, { model_id: "m" });
  assert.deepEqual(state.group_policies.y.poke_policy, { ...defaults, reset_sec: 0 });
  const raw = { enabled: true, reset_sec: 0, steps: [{ poke_back: true }] };
  const policy = pokePolicy(raw);
  assert.deepEqual(policy, { ...defaults, ...raw, steps: [{ ...step, poke_back: true }] });
  policy.steps[0].poke_back = false;
  assert.equal(raw.steps[0].poke_back, true);
  state.poke_policy.steps.push(step);
  assert.deepEqual(pokePolicy(), defaults);
});

test("poke validation accepts inclusive limits and rejects invalid drafts before normalization", () => {
  const validate = patch => pokePolicyError({ ...defaults, ...patch });
  const preset = preset_text => validate({ steps: [{ ...step, preset_text }] });
  for (const reset_sec of [0, 604800]) assert.equal(validate({ reset_sec }), "");
  for (const reset_sec of [-1, 1.5, NaN, 604801]) assert.match(validate({ reset_sec }), /重置/);
  assert.equal(validate({ steps: Array(20).fill(step) }), "");
  assert.match(validate({ steps: Array(21).fill(step) }), /20/);
  for (const patch of [{ enabled: 1 }, { scope: "other" }, { overflow_mode: "never" },
    { steps: [{ poke_back: 1 }] }, { steps: [{ call_model: "yes" }] }, { steps: [{ unknown: true }] }]) {
    assert.ok(validate(patch));
  }
  assert.equal(preset("🙂".repeat(200)), "");
  assert.equal(preset("甲\n乙\t丙"), "");
  assert.match(preset("字".repeat(201)), /200/);
  for (const c of ["\0", "\x1f", "\x7f"]) assert.match(preset("甲" + c + "乙"), /控制字符/);
});

function element(tag) {
  return {
    tag, children: [], dataset: {}, classList: { add() {}, toggle() {} },
    append(...nodes) { this.children.push(...nodes); },
    prepend(...nodes) { this.children.unshift(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    removeChild(child) { this.children.splice(this.children.indexOf(child), 1); },
    focus() { document.activeElement = this; },
    setAttribute(key, value) { this[key] = value; },
    close() { this.open = false; },
    showModal() { this.open = true; },
    get valueAsNumber() { return this.value === "" ? NaN : Number(this.value); },
  };
}

function setup(group_policies = {}, saveOK = true) {
  const root = element("div");
  globalThis.document = { createElement: element, createElementNS: element, getElementById: () => root };
  const state = { group_policies };
  ensurePolicy(state);
  const s = { state, saved: structuredClone(state), controller: new AbortController() };
  const writes = [];
  const { paint } = initTuning(s, {
    changed() { writes.push("group"); },
    async savePolicy(apply) {
      if (s.groupSaving && !await s.groupSaving) return false;
      writes.push("global");
      if (!saveOK) return false;
      const draft = structuredClone(s.saved);
      apply(draft);
      apply(s.state);
      s.saved = draft;
      return true;
    },
  });
  paint("");
  const section = name => root.children.find(n => n.className?.split(" ").includes(name));
  const dialog = section("tc-dialog"), footer = section("tc-footer"), card = section("tc-poke");
  const all = node => [node, ...(node.children || []).flatMap(all)];
  const get = (label, parent = card) => {
    const nodes = all(parent);
    const item = label instanceof RegExp ? nodes.find(n => label.test(n.textContent))
      : nodes.find(n => n["aria-label"] === label) ?? nodes.find(n => n.textContent === label);
    assert.ok(item, "missing " + label);
    return item;
  };
  function click(label, parent) {
    const item = get(label, parent);
    assert.ok(!item.hidden && !item.disabled, "inactive " + label);
    return item.onclick();
  }
  function edit(label, value) {
    const item = get(label);
    if (item.type === "checkbox") item.checked = value;
    else item.value = String(value);
    item.oninput?.();
    item.onchange?.();
  }
  function reload(patch, room = "") {
    const latest = { ...structuredClone(s.saved), ...patch };
    syncSettings(s, { state: latest, rev: (s.rev ?? 0) + 1, groups: {} });
    paint(room);
  }
  return { s, state, writes, paint, get, click, edit, dialog, footer, reload };
}

test("global edits require confirmation and undo restores every previous room override", async () => {
  const { s, state, writes, get, click, edit, dialog, footer } = setup({
    x: { model_id: "m", poke_policy: { ...defaults, reset_sec: 60 } },
    y: { poke_policy: { ...defaults, scope: "per_room" } },
  });
  const original = structuredClone(state);
  edit("启用被戳反应", true);
  edit("计数方式", "per_room");
  edit("计数重置时间", 0);
  edit("超过最大档位时", "loop");
  click("填入 3 档示例");
  click("保存全局被戳设置");
  get(/不自动重置.*从第 1 档循环/, dialog);
  assert.equal(dialog.open, true);
  get(/清除 2 个群/, dialog);
  assert.deepEqual(writes, []);
  assert.deepEqual(state, original);
  await click("应用到全部群聊", dialog);
  assert.equal(s.pokeDirty, false);
  assert.deepEqual(writes, ["global"]);
  assert.deepEqual(state.group_policies, { x: { model_id: "m" } });
  assert.deepEqual(state.poke_policy, {
    enabled: true, scope: "per_room", reset_sec: 0, overflow_mode: "loop",
    steps: [
      { ...step, poke_back: true, preset_text: "干嘛戳我呀" },
      { ...step, poke_back: true, preset_text: "第 {count} 次了别戳啦！" },
      { ...step, poke_back: true, call_model: true },
    ],
  });
  await click("回退", footer);
  assert.deepEqual(writes, ["global", "global"]);
  assert.deepEqual(state, original);
  assert.equal(get("启用被戳反应").checked, false);
});

test("cancelling confirmation and failing to save both leave the draft editable", async () => {
  const { s, state, writes, get, click, edit, paint, dialog } = setup({}, false);
  edit("计数重置时间", 60);
  click("保存全局被戳设置");
  click("继续编辑", dialog);
  assert.equal(dialog.open, false);
  assert.deepEqual(writes, []);
  assert.equal(get("计数重置时间").valueAsNumber, 60);
  click("保存全局被戳设置");
  await click("应用到全部群聊", dialog);
  paint("");
  assert.equal(s.pokeDirty, true);
  assert.equal(get("计数重置时间").valueAsNumber, 60);
  assert.deepEqual(writes, ["global"]);
  assert.deepEqual(state.poke_policy, defaults);
});

test("switching rooms preserves a global draft without exposing it to rooms, and discard clears it", () => {
  const { s, state, writes, get, click, edit, paint } = setup();
  edit("启用被戳反应", true);
  edit("计数重置时间", 42);
  paint("x");
  assert.equal(s.pokeDirty, true);
  assert.equal(get("计数重置时间").valueAsNumber, 300);
  paint("");
  assert.equal(get("计数重置时间").valueAsNumber, 42);
  click("放弃");
  assert.equal(s.pokeDirty, false);
  assert.equal(get("计数重置时间").valueAsNumber, 300);
  assert.equal(get("启用被戳反应").checked, false);
  assert.deepEqual(state.poke_policy, defaults);
  assert.deepEqual(writes, []);
});

test("409 rebases a global draft on each refresh, including while viewing a room", async () => {
  const { s, get, edit, click, reload, paint, dialog } = setup({ x: { poke_policy: defaults } });
  edit("计数重置时间", 42);
  const remote = { ...defaults, enabled: true, scope: "per_room", overflow_mode: "loop",
    steps: [{ ...step, preset_text: "远端第一版" }] };
  reload({ poke_policy: remote }, "x");
  assert.equal(get("启用被戳反应").checked, false);
  paint("");
  assert.equal(get("第 1 次预定消息").value, "远端第一版");
  assert.equal(get("计数重置时间").valueAsNumber, 42);
  const latest = { ...remote, scope: "per_user", steps: [{ ...step, preset_text: "远端第二版" }] };
  reload({ poke_policy: latest });
  assert.equal(get("计数方式").value, "per_user");
  assert.equal(get("第 1 次预定消息").value, "远端第二版");
  get("全局被戳设置尚未保存");
  click("保存全局被戳设置");
  await click("应用到全部群聊", dialog);
  assert.deepEqual(s.saved.poke_policy, { ...latest, reset_sec: 42 });
  assert.equal(s.pokeDirty, false);
});

test("409 keeps conflicting global fields visible until resolved and accepts identical edits", () => {
  const { s, get, edit, click, reload, paint } = setup();
  edit("计数重置时间", 42);
  click("+ 添加第 1 次反应");
  edit("第 1 次预定消息", "本地");
  const latest = { ...defaults, reset_sec: 60, steps: [{ ...step, preset_text: "远端" }] };
  reload({ poke_policy: latest });
  paint("");
  assert.equal(get("计数重置时间").valueAsNumber, 42);
  assert.equal(get("第 1 次预定消息").value, "本地");
  get(/冲突.*计数重置时间.*反应档位.*核对.*保存/);
  assert.deepEqual(s.state.poke_policy, latest);
  edit("计数重置时间", 60);
  assert.doesNotMatch(get(/冲突.*反应档位/).textContent, /计数重置时间/);
  reload({ poke_policy: { ...latest, steps: [{ ...step, preset_text: "本地" }] } });
  assert.equal(s.pokeDirty, false);
  edit("计数重置时间", 12);
  reload({ poke_policy: latest });
  get("全局被戳设置尚未保存");
  click("放弃");
  assert.equal(get("第 1 次预定消息").value, "远端");
});

test("global apply and undo use the post-autosave snapshot, rejecting same-field remote conflicts", async () => {
  const { s, edit, click, reload, dialog, footer, writes } = setup({
    x: { poke_policy: { ...defaults, reset_sec: 20 } }, removed: { poke_policy: defaults },
  });
  let finish;
  s.groupSaving = new Promise(resolve => { finish = resolve; });
  edit("计数重置时间", 42);
  click("保存全局被戳设置");
  const saving = click("应用到全部群聊", dialog);
  assert.deepEqual(writes, []);
  // Non-conflicting remote change on steps + new/updated room overrides: applies cleanly and undo restores post-autosave snapshot.
  const latest = { ...defaults, steps: [{ ...step, preset_text: "同步后的文案" }] };
  reload({ poke_policy: latest, group_policies: {
    x: { model_id: "m", poke_policy: { ...defaults, reset_sec: 45 } },
    y: { poke_policy: { ...defaults, enabled: true } },
    removed: { model_id: "keep" },
  } });
  const before = structuredClone(s.saved);
  finish(true);
  await saving;
  assert.deepEqual(s.saved.group_policies, { x: { model_id: "m" }, removed: { model_id: "keep" } });
  assert.deepEqual(s.saved.poke_policy, { ...latest, reset_sec: 42 });
  assert.deepEqual(s.state, s.saved);
  assert.equal(s.pokeDirty, false);
  await click("回退", footer);
  assert.deepEqual(s.saved, before);
  assert.deepEqual(s.state, before);
  assert.deepEqual(writes, ["global", "global"]);

  // Same-field remote conflict during groupSaving MUST abort instead of silently overwriting remote value!
  let finish2;
  s.groupSaving = new Promise(resolve => { finish2 = resolve; });
  edit("计数重置时间", 55);
  click("保存全局被戳设置");
  const saving2 = click("应用到全部群聊", dialog);
  reload({ poke_policy: { ...s.saved.poke_policy, reset_sec: 99 } });
  finish2(true);
  await assert.rejects(saving2, /其他页面已修改同一全局被戳设置/);
  assert.equal(s.saved.poke_policy.reset_sec, 99);
  assert.equal(s.pokeDirty, true);
});

test("room overrides count once and are removed by reset or matching the global policy", () => {
  const { state, writes, get, click, edit, paint } = setup({ x: { model_id: "m" } });
  paint("x");
  edit("启用被戳反应", true);
  edit("计数重置时间", 10);
  assert.deepEqual(state.group_policies.x.poke_policy, { ...defaults, enabled: true, reset_sec: 10 });
  assert.equal(ruleOverrideCount(state.group_policies.x), 1);
  paint("y");
  assert.equal(get("启用被戳反应").checked, false);
  edit("启用被戳反应", true);
  edit("启用被戳反应", false);
  assert.ok(!Object.hasOwn(state.group_policies, "y"));
  paint("x");
  assert.equal(get("计数重置时间").valueAsNumber, 10);
  click("恢复全局值");
  assert.deepEqual(state.group_policies, { x: { model_id: "m" } });
  assert.equal(ruleOverrideCount(state.group_policies.x), 0);
  assert.deepEqual(state.poke_policy, defaults);
  assert.deepEqual(writes, Array(5).fill("group"));
});

test("adding, moving and deleting steps keeps all three actions together", () => {
  const { state, get, click, edit, paint } = setup();
  paint("x");
  edit("启用被戳反应", true);
  click("+ 添加第 1 次反应");
  edit("第 1 次戳回去", true);
  edit("第 1 次请求模型", true);
  edit("第 1 次预定消息", "第 {count} 次");
  click("+ 添加第 2 次反应");
  assert.equal(get("上移第 1 次反应").disabled, true);
  assert.equal(get("下移第 2 次反应").disabled, true);
  const first = { poke_back: true, call_model: true, preset_text: "第 {count} 次" };
  const steps = () => state.group_policies.x.poke_policy.steps;
  assert.deepEqual(steps(), [first, step]);
  click("下移第 1 次反应");
  assert.deepEqual(steps(), [step, first]);
  click("上移第 2 次反应");
  assert.deepEqual(steps(), [first, step]);
  click("删除第 1 次反应");
  assert.deepEqual(steps(), [step]);
  assert.deepEqual(state.poke_policy, defaults);
});

test("room typing previews silence and reset duration without saving or losing the next click", () => {
  const { get, click, paint, writes, state } = setup();
  paint("x");
  click("+ 添加第 1 次反应");
  const input = get("第 1 次预定消息");
  const add = get("+ 添加第 2 次反应");
  assert.equal(get("此档位保持静默").hidden, false);
  for (const text of ["你", "你好", " 你好 {user} "]) {
    input.value = text;
    input.oninput();
  }
  assert.equal(get("此档位保持静默").hidden, true);
  assert.equal(writes.length, 1);
  input.onchange();
  assert.equal(get("+ 添加第 2 次反应"), add);
  add.onclick();
  assert.deepEqual(state.group_policies.x.poke_policy.steps, [{ ...step, preset_text: "你好 {user}" }, step]);
  const seconds = get("计数重置时间");
  get("5 分钟无新戳一戳后清零");
  seconds.value = "0";
  seconds.oninput();
  get("不自动重置");
  assert.equal(writes.length, 3);
  seconds.onchange();
  assert.equal(state.group_policies.x.poke_policy.reset_sec, 0);
});

test("room presets allow 200 Unicode code points and show an error at 201 without saving", () => {
  const { get, edit, paint, writes, state } = setup({ x: { poke_policy: { steps: [step] } } });
  paint("x");
  const preset = get("第 1 次预定消息");
  assert.ok(preset.maxLength == null || preset.maxLength === -1);
  const text = "🙂".repeat(200);
  edit("第 1 次预定消息", text + "🙂");
  assert.equal(get(/预定消息.*200.*201.*码点/).hidden, false);
  assert.deepEqual(writes, []);
  edit("第 1 次预定消息", text);
  assert.deepEqual(writes, ["group"]);
  assert.equal(state.group_policies.x.poke_policy.steps[0].preset_text, text);
});

test("409 preserves only the active room preset, including whitespace and focus, until change", () => {
  const { s, get, paint, reload, writes } = setup({ x: { poke_policy: { steps: [step] } } });
  paint("x");
  const input = get("第 1 次预定消息");
  input.focus();
  input.value = " 正在输入 ";
  input.oninput();
  const latest = { ...defaults, reset_sec: 45, steps: [
    { ...step, poke_back: true, preset_text: "更新" }, { ...step, preset_text: "新增" },
  ] };
  reload({ group_policies: { x: { poke_policy: latest } } }, "x");
  paint("x");
  assert.equal(get("第 1 次预定消息"), input);
  assert.equal(document.activeElement, input);
  assert.equal(input.value, " 正在输入 ");
  assert.equal(get("第 2 次预定消息").value, "新增");
  assert.equal(get("第 1 次戳回去").checked, true);
  assert.deepEqual(s.state.group_policies.x.poke_policy, latest);
  assert.deepEqual(writes, []);
  input.onchange();
  assert.deepEqual(writes, ["group"]);
  assert.deepEqual(s.state.group_policies.x.poke_policy, { ...latest,
    steps: [{ ...latest.steps[0], preset_text: "正在输入" }, latest.steps[1]] });
});

test("focused unchanged presets follow remote edits and typing never leaks to another room", () => {
  const { get, paint, reload } = setup({ x: { poke_policy: { steps: [step] } } });
  paint("x");
  const input = get("第 1 次预定消息");
  input.focus();
  reload({ group_policies: {
    x: { poke_policy: pokePolicy({ steps: [{ preset_text: "更新" }] }) },
    y: { poke_policy: pokePolicy({ steps: [{ preset_text: "其他群" }] }) },
  } }, "x");
  assert.equal(input.value, "更新");
  input.value = "未提交";
  input.oninput();
  paint("y");
  assert.equal(get("第 1 次预定消息").value, "其他群");
});

test("removing the focused step remotely preserves just its draft text in the next available slot", () => {
  const { s, get, paint, reload, writes } = setup({
    x: { poke_policy: { steps: [step, step, { ...step, call_model: true, poke_back: true }] } },
  });
  paint("x");
  const input = get("第 3 次预定消息");
  input.focus();
  input.value = "还没写完";
  input.oninput();
  reload({ group_policies: {} }, "x");
  assert.equal(get("第 1 次预定消息"), input);
  assert.equal(document.activeElement, input);
  assert.equal(input.value, "还没写完");
  assert.equal(get("上移第 1 次反应").disabled, true);
  assert.equal(get("下移第 1 次反应").disabled, true);
  assert.deepEqual(writes, []);
  assert.deepEqual(s.state.group_policies, {});
  input.onchange();
  assert.deepEqual(s.state.group_policies.x.poke_policy.steps, [{ ...step, preset_text: "还没写完" }]);
});

test("the 20-step limit, Webhook requirements and saved reply mode are reflected in the card", () => {
  const { s, get, paint, click } = setup({ x: { poke_policy: { steps: Array(20).fill(step) } } });
  s.bot = { platform: "onebot_v11" };
  s.state.reply_mode = "ai";
  paint("x");
  assert.equal(get("已达到 20 档上限").disabled, true);
  assert.equal(get(/Webhook.*poke/).hidden, true);
  get("挑原话");
  s.bot.platform = "generic_webhook";
  s.saved.reply_mode = "ai";
  paint("x");
  assert.equal(get(/Webhook.*poke/).hidden, false);
  get("AI 直回");
  click("删除第 20 次反应");
  assert.equal(get("+ 添加第 20 次反应").disabled, false);
});

test("invalid global or room inputs block writes until corrected", () => {
  const { get, edit, click, state, writes, paint } = setup();
  edit("启用被戳反应", true);
  click("+ 添加第 1 次反应");
  edit("第 1 次预定消息", "字".repeat(201));
  assert.equal(get("保存全局被戳设置").disabled, true);
  edit("第 1 次预定消息", "合法");
  assert.equal(get("保存全局被戳设置").disabled, false);
  paint("x");
  edit("启用被戳反应", true);
  for (const value of ["", -1, 604801, 1.5]) edit("计数重置时间", value);
  assert.deepEqual(writes, ["group"]);
  assert.equal(state.group_policies.x.poke_policy.reset_sec, 300);
  edit("计数重置时间", 0);
  assert.equal(state.group_policies.x.poke_policy.reset_sec, 0);
  assert.deepEqual(writes, ["group", "group"]);
});

test("409 merges different room keys but rejects concurrent edits to the same poke policy or its global fallback", async () => {
  for (const target of ["model", "room", "global"]) {
    const saved = {
      enabled_groups: ["x"], reply_policy: {}, poke_policy: defaults, group_policies: { x: { model_id: "m" } },
    };
    const s = { saved, state: structuredClone(saved), rev: 1 };
    const local = { ...defaults, enabled: true }, remote = { ...defaults, reset_sec: 60 };
    s.state.group_policies.x.poke_policy = local;
    const latest = structuredClone(saved);
    if (target === "model") latest.group_policies.x.model_id = "new";
    if (target === "room") latest.group_policies.x.poke_policy = remote;
    if (target === "global") latest.poke_policy = remote;
    const writes = [];
    const result = saveGroupChanges(s, async (draft, rev) => {
      writes.push(rev);
      if (rev === 1) throw Object.assign(Error("conflict"), { status: 409 });
      assert.deepEqual(draft.group_policies.x, { model_id: "new", poke_policy: local });
      return { rev: 3, groups: {} };
    }, merge => syncSettings(s, { rev: 2, state: latest, groups: {} }, merge));
    if (target === "model") {
      await result;
      assert.deepEqual(writes, [1, 2]);
    } else {
      await assert.rejects(result, /已同步/);
      assert.deepEqual(writes, [1]);
      assert.deepEqual(s.state, latest);
    }
  }
});
