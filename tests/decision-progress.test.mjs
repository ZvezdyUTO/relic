import assert from "node:assert/strict";
import { test } from "node:test";
import { renderProgress } from "../relic/web/static/js/tabs/progress.js";
import { renderWorkers } from "../relic/web/static/js/tabs/feed.js";

const all = root => [root, ...root.children.flatMap(all)];
const labels = root => all(root).map(el => el.textContent).filter(Boolean);

function element(tag) {
  return {
    tag, children: [], dataset: {}, value: "", classList: { toggle() {} },
    append(...nodes) { this.children.push(...nodes); },
    prepend(...nodes) { this.children.unshift(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    get childElementCount() { return this.children.length; },
    setAttribute() {},
    querySelector(selector) {
      return all(this).find(el => selector.startsWith(".") ? el.className === selector.slice(1) : el.tag === selector);
    },
    querySelectorAll() { return []; },
  };
}

function setup(t) {
  const { document, requestAnimationFrame } = globalThis;
  t.after(() => Object.assign(globalThis, { document, requestAnimationFrame }));
  globalThis.document = { createElement: element, createElementNS: (_, tag) => element(tag) };
  globalThis.requestAnimationFrame = () => {};
}

test("live feed and graph use the turn mode even after the role switches modes", t => {
  setup(t);
  for (const mode of ["ai", "corpus"]) {
    const opposite = mode === "ai" ? "corpus" : "ai";
    for (const metadata of [{ reply_mode: mode, stages: { catalog: { mode: opposite } } }, { stages: { catalog: { mode } } }]) {
      const elements = {};
      const byId = id => elements[id] ??= element("div");
      Object.assign(document, { getElementById: byId, querySelectorAll: () => [] });
      const worker = { ...metadata, trace_id: "live", stage: "selecting", progress: [] };
      const s = { saved: { reply_mode: mode }, runtime: { active_workers: [worker] } };
      renderWorkers(s);
      s.saved.reply_mode = opposite;
      s.runtime.active_workers = [{ ...worker, updated_at: 2 }];
      renderWorkers(s, true);
      const view = labels(byId("monitorDetail"));
      assert.equal(byId("liveWorkers").querySelector(".track-kind").textContent, mode === "ai" ? "生成中" : "推理中");
      assert.equal(view.includes("AI 生成回复"), mode === "ai");
      assert.equal(view.includes("模型选句"), mode === "corpus");
    }
  }
});

test("tool progress stays within the original model request and its first-output clock", t => {
  setup(t);
  const session = { saved: { reply_mode: "ai" } };
  const progress = [
    { stage: "selecting", event: "request", model: "model-x", tier: "primary", at_ms: 50 },
    { stage: "selecting", event: "tool", model: "model-x", at_ms: 250 },
  ];
  const worker = { trace_id: "live", stage: "selecting", progress };
  const live = labels(renderProgress({ session, worker }));
  assert.ok(live.includes("AI 生成回复"));
  assert.ok(live.includes("调用工具中"));
  assert.ok(live.includes("调用工具"));
  progress.push({ stage: "selecting", event: "output", chars: 2, at_ms: 650 },
    { stage: "selecting", event: "response", chars: 3, at_ms: 750 },
    { stage: "verifying", event: "stage", at_ms: 751 });
  const trace = { outcome: "silent", stages: { progress, select: { source: "ai_direct" } } };
  const recorded = labels(renderProgress({ session, trace }));
  assert.ok(recorded.includes("调用工具"));
  assert.ok(recorded.some(label => label.includes("首段延迟 0.60 s")));
  assert.ok(recorded.includes("检查发送条件"));
  assert.ok(!recorded.includes("核对原话"));
});

test("the corpus shortcut requires both a corpus reply and a current corpus role", t => {
  setup(t);
  for (const role of ["ai", "corpus"]) for (const source of ["ai_direct", "corpus"]) {
    const session = { saved: { reply_mode: role } };
    const trace = { outcome: "dry_run", stages: {
      select: { source, tier: "primary", draft_bubbles: ["你好"] },
      delivery: { planned_bubbles: ["你好"], sent_bubbles: [] },
    } };
    const view = labels(renderProgress({ session, trace }));
    assert.equal(view.includes("AI 生成回复"), source === "ai_direct");
    assert.equal(view.includes("查看语料"), source === "corpus" && role === "corpus");
  }
});
