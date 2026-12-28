import assert from "node:assert/strict";
import { test } from "node:test";
import { decisionNodes } from "../relic/web/static/js/decision-nodes.js";
import { describe } from "../relic/web/static/js/graph.js";
import { reasonLabel } from "../relic/web/static/js/policy.js";

const nodes = trace => decisionNodes(trace).flat();
const keys = trace => nodes(trace).map(n => n.id);
const batch = {
  trigger: "proactive", count: 30, messages: ["早", "晚"], window_sec: 120,
  context_count: 14, context_batch_count: 8, buffered_count: 30,
};

test("batch membership, preview length, and context overlap stay separate", () => {
  const trace = { stages: { batch, context: { window_count: 14 }, policy: { bubble_range: [2, 5] } } };
  assert.deepEqual(decisionNodes(trace).map(row => row.map(n => n.id)), [["queue", "trigger"], ["batch"], ["policy"]]);
  const packet = nodes(trace)[2];
  assert.equal(packet.data.count, 30);
  assert.match(packet.summary, /晚/);
  assert.match(packet.extra, /本包 8 .*其他 6 .*14 条上下文/);
  assert.deepEqual(packet.stats.map(([, value]) => value), ["30", "8", "14"]);
  assert.deepEqual(batch.messages, ["早", "晚"]);
  const missing = nodes({ stages: { batch: { ...batch, context_batch_count: null } } })[2];
  assert.match(missing.note, /本包命中数未知/);
  assert.doesNotMatch(missing.extra, /其他/);
  const skipped = nodes({ outcome: "skipped", stages: { batch: { ...batch, skipped: true, reason: "hourly_chat_turns" } } });
  assert.equal(skipped.length, 3);
  assert.match(skipped.at(-1).note, /已达上限/);
  assert.deepEqual(skipped.at(-1).stats, []);
});

test("avoidance and local fallback preserve evidence and per-stage timings", () => {
  const progress = [
    { stage: "preparing", at_ms: 0 }, { stage: "selecting", event: "request", at_ms: 84, tier: "primary" },
    { stage: "selecting", event: "response", at_ms: 1100, chars: 13 },
    { stage: "selecting", event: "local", at_ms: 1100 }, { stage: "verifying", at_ms: 1110 },
    { stage: "sending", at_ms: 1115 }, { stage: "sending", event: "sent", at_ms: 1215 },
    { stage: "sending", event: "sent", at_ms: 4220 }, { stage: "sending", event: "done", at_ms: 4225 },
  ];
  const trace = { outcome: "sent", elapsed_ms: 4225, stages: {
    progress, catalog: { included_count: 300, elapsed_ms: 80 },
    select: {
      action: "reply", via: "local", tier: "local_match", draft_bubbles: ["甲", "乙"], model: "model-a",
      attempts: [{ tier: "primary", status: "all_avoided", elapsed_ms: 1016 }, { tier: "local_match", status: "ok" }],
      verification: { matched_by_id: 1, candidate_count: 1 },
      avoidance: { strategy: "all_avoided", filtered_count: 1, rescued_count: 0, surviving_ranks: [] },
      candidates: [{ rank: 1, weight: 6, status: "filtered", items: [{ text: "原话" }] }],
    },
    delivery: { sent_bubbles: ["甲", "乙"], planned_bubbles: ["甲", "乙"] },
  } };
  assert.deepEqual(keys(trace), ["context", "catalog", "select", "verify", "local", "delivery"]);
  const all = nodes(trace);
  assert.deepEqual(all.flatMap(n => n.points || []), progress);
  assert.equal(all[1].badge, "80 ms");
  assert.equal(all[2].badge, "1.02 s");
  assert.deepEqual(all[3].stats.map(([, v]) => v), ["1", "1", "0"]);
  assert.equal(all[3].candidates[0].reply, "原话");
  assert.match(all[4].summary, /甲 \/ 乙/);
  assert.equal(all[4].sections[0].fields.核对原话, "5 ms");
  assert.equal(all[5].badge, "3.11 s");
  assert.match(all[5].summary, /间隔 3.01 s/);
});

test("a rejected proactive gate is not a model selection or an attempted send", () => {
  const trace = { outcome: "silent", stages: {
    batch, select: { via: "model", tier: "proactive_gate", attempts: [{ tier: "proactive_gate", status: "reject", model: "gate" }] },
    delivery: { outcome: "silent", reason: "model_silent", sent_bubbles: [] },
    progress: [{ stage: "selecting", event: "stage" }, { stage: "selecting", tier: "proactive_gate", event: "request" }],
  } };
  assert.deepEqual(keys(trace), ["queue", "trigger", "batch", "gate", "delivery"]);
  const layers = nodes(trace);
  assert.match(layers.at(-1).summary, /未通过/);
  assert.equal(layers.at(-2).points.length, 2);
});

test("explicit silence, failed selection, partial delivery and dry runs are distinct", () => {
  const trace = { outcome: "silent", stages: { select: { tier: "primary", verification: { explicit_silent: true } },
    delivery: { reason: "model_silent", sent_bubbles: [] } } };
  assert.deepEqual(keys(trace), ["context", "select", "delivery"]);
  assert.match(nodes(trace)[1].summary, /静默/);
  trace.stages.select = { via: "unavailable", tier: "silent", error: "model_unavailable" };
  assert.match(nodes(trace).at(-1).title, /选句失败/);
  const partial = { outcome: "sent", stages: { delivery: { partial_delivery: true, planned_bubbles: ["1", "2"], sent_bubbles: ["1"] } } };
  assert.match(nodes(partial).at(-1).summary, /部分发送 1 \/ 2/);
  const trial = { outcome: "dry_run", final_bubbles: ["1"], stages: { delivery: { planned_bubbles: ["1"], sent_bubbles: [] } } };
  assert.equal(nodes(trial).at(-1).badge, "0 条");
  assert.doesNotMatch(nodes(trial).at(-1).summary, /已发送/);
});

test("historical retrieval branches retain scores, errors and selected replies", () => {
  const trace = { stages: {
    plan: { reply_intent: "聊天" },
    recall: { routes: { vec: 1, text: 0 }, route_errors: { text: "unavailable" },
      top_candidates: [{ cid: 42, route: "vec", score: 0, reply: "ok" }] },
    select: { selected_ids: [42], tool: "reply" },
  } };
  const branches = decisionNodes(trace).find(row => row.length === 2);
  assert.deepEqual(branches.map(n => n.id), ["route-vec", "route-text"]);
  assert.equal(branches[1].error, "unavailable");
  assert.equal(branches[0].candidates[0].chosen, true);
  assert.match(branches[0].candidates[0].label, /0$/);
});

test("workers show only the observed path, including local-only selection", () => {
  const worker = { outcome: "working", progress: [] };
  for (const [stage, id] of [["queued", "context"], ["preparing", "catalog"], ["selecting", "select"],
    ["verifying", "verify"], ["sending", "delivery"]]) {
    worker.progress.push({ stage, event: "stage" });
    const steps = nodes(worker);
    assert.deepEqual(steps.filter(n => n.active).map(n => n.id), [id]);
  }
  const local = { stages: { select: { via: "local", tier: "random_original", draft_bubbles: ["好"] } } };
  assert.deepEqual(keys(local), ["context", "local"]);
  assert.equal(nodes(local).at(-1).title, "随机原话");
});

test("prefix rescue preserves the original ranked candidate and the chosen shorter output", () => {
  const trace = { stages: { select: {
    tier: "backup", via: "model", action: "reply", chosen_rank: 2,
    items: [{ type: "text", text: "保留" }],
    avoidance: { strategy: "prefix_rescue", rescued_count: 1, surviving_ranks: [2], filtered_count: 2, chosen_rank: 2 },
    candidates: [{ rank: 2, weight: 3, status: "prefix_rescued", items: [{ text: "保留" }, { text: "过滤" }] }],
  } } };
  const verify = nodes(trace).find(n => n.id === "verify");
  assert.equal(verify.candidates[0].chosen, true);
  assert.equal(verify.candidates[0].reply, "保留\n过滤");
  assert.deepEqual(verify.sections.at(-1).fields.选中内容, ["保留"]);
  assert.match(verify.note, /保留未重复的前缀/);
});

test("a live gate and the following model request own separate execution samples", () => {
  const progress = [{ event: "request", stage: "selecting", tier: "proactive_gate", model: "judge" }];
  const trace = { outcome: "working", stage: "selecting", stages: { progress } };
  assert.equal(nodes(trace).at(-1).id, "gate");
  progress.push({ event: "response", stage: "selecting", detail: "插话门控通过" },
    { event: "request", stage: "selecting", tier: "primary", model: "choose" });
  const all = nodes(trace);
  assert.equal(all.at(-2).points.length, 2);
  assert.equal(all.at(-1).id, "select");
  assert.deepEqual(all.at(-1).points, [progress.at(-1)]);
});

test("direct AI keeps generated replies, tools and sticker evidence together in both graphs", () => {
  const progress = [
    { stage: "preparing", event: "stage" },
    { stage: "selecting", event: "request", model: "test-model", tier: "primary" },
    { stage: "selecting", event: "tool" },
    { stage: "selecting", event: "response", chars: 7 },
    { stage: "verifying", event: "stage" },
  ];
  const trace = { outcome: "dry_run", stages: {
    progress, catalog: { mode: "ai", included_count: 0, sticker_count: 3, avoid_sticker_count: 1 },
    select: {
      source: "ai_direct", model: "test-model", tier: "primary", draft_bubbles: ["早", "午安"], sticker_id: "s2",
      verification: { mode: "ai_direct", allow_tools: true, bubble_count: 2, sticker_count: 1, avoided_sticker_dropped: true },
      attempts: [{ tier: "primary", model: "test-model", status: "ok", count: 3 }],
    },
    delivery: { planned_bubbles: ["早", "午安"], sent_bubbles: [] },
  } };
  assert.deepEqual(keys(trace), ["context", "select", "delivery"]);
  const [, generation, delivery] = nodes(trace);
  assert.deepEqual(describe(trace).flat().map(n => n.title), ["消息上下文", "AI 生成回复", "投递结果"]);
  assert.equal(generation.title, "AI 生成回复");
  assert.match(generation.summary, /test-model.*第 1 层.*2 条气泡/);
  assert.deepEqual(generation.points, progress);
  const fields = generation.sections[0].fields;
  assert.equal(fields.允许调用工具, "是");
  assert.equal(fields.避重表情包, 1);
  assert.equal(fields.表情包, "s2");
  delete trace.stages.select.sticker_id;
  assert.equal(nodes(trace)[1].sections[0].fields.表情包数量, 1);
  assert.equal(fields.跳过重复表情包, "是");
  assert.equal(fields.输出字数, 7);
  assert.doesNotMatch(generation.sections[1].fields.尝试记录.join(" "), /原话|候选/);
  assert.equal(delivery.preview, true);
  assert.equal(reasonLabel("tool"), "调用工具");
});

test("a prepared AI turn needs evidence of selection before showing generation", () => {
  const stages = { catalog: { mode: "ai" }, select: {}, progress: [{ stage: "preparing", event: "stage" }],
    delivery: { reason: "preempted_after_prepare" } };
  assert.deepEqual(keys({ outcome: "preempted", stages }), ["context", "delivery"]);
  assert.deepEqual(keys({ stages: { catalog: stages.catalog } }), ["context"]);
  const worker = { outcome: "working", reply_mode: "ai", stage: "selecting" };
  assert.equal(nodes(worker).at(-1).title, "AI 生成回复");
  assert.equal(nodes({ ...worker, stage: "verifying" }).at(-1).title, "检查发送条件");
  stages.progress.push({ stage: "selecting", event: "request", tier: "primary" });
  assert.deepEqual(keys({ outcome: "preempted", stages }), ["context", "select", "delivery"]);
  assert.equal(reasonLabel("tool_turn_interrupted"), "工具调用后中断（未自动重放）");
  assert.equal(reasonLabel("thinking_leak_rejected"), "模型思考标签未闭合，已拦截");
});

test("direct AI traces can be identified from each recorded marker, including silence and failure", () => {
  assert.equal(nodes({ stages: { catalog: { mode: "ai" }, select: { tier: "primary" } } }).at(-1).title, "AI 生成回复");
  for (const marker of [{ source: "ai_direct" }, { verification: { mode: "ai_direct" } }, { tool: "ai_direct:backup" }]) {
    const trace = { stages: { select: { ...marker, draft_bubbles: ["好"] } } };
    assert.equal(nodes(trace).at(-1).title, "AI 生成回复");
  }
  const trace = { outcome: "silent", stages: { catalog: { mode: "ai" },
    select: { tier: "primary", verification: { explicit_silent: true, allow_tools: false } },
    delivery: { reason: "model_silent" },
  } };
  assert.equal(nodes(trace)[1].sections[0].fields.允许调用工具, "否");
  assert.match(nodes(trace)[1].summary, /静默/);
  trace.stages.select = { via: "unavailable", tier: "silent", error: "model_unavailable" };
  assert.match(nodes(trace).at(-1).title, /生成失败/);
  trace.stages.select = { tier: "proactive_gate", attempts: [{ tier: "proactive_gate", status: "reject" }] };
  assert.deepEqual(keys(trace), ["context", "gate", "delivery"]);
  assert.equal(describe(trace)[1][0].title, "主动插话判断");
});

test("live direct AI tracks tool calls and sending checks without a corpus or verification node", () => {
  const progress = [{ stage: "preparing", event: "stage" }];
  const worker = { outcome: "working", reply_mode: "ai", catalog_count: 0, progress };
  assert.equal(nodes(worker).at(-1).title, "准备回复");
  progress.push({ stage: "selecting", event: "request", tier: "proactive_gate", model: "judge" });
  assert.equal(nodes(worker).at(-1).id, "gate");
  progress.push({ stage: "selecting", event: "request", tier: "backup", model: "model-b" },
    { stage: "selecting", event: "tool" });
  assert.deepEqual(keys(worker), ["context", "gate", "select"]);
  assert.match(nodes(worker).at(-1).summary, /model-b.*第 3 层/);
  progress.push({ stage: "verifying", event: "stage" });
  assert.equal(nodes(worker).at(-1).title, "AI 生成回复");
  assert.deepEqual(nodes(worker).flatMap(n => n.points || []), progress);
  progress.push({ stage: "sending", event: "stage" });
  assert.deepEqual(keys(worker), ["context", "gate", "select", "delivery"]);
});
