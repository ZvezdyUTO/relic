import assert from "node:assert/strict";
import { test } from "node:test";
import { describeEvent, isOutcome, relatedDecision } from "../relic/web/static/js/monitor-events.js";

const received = { kind: "received", chat_key: "group", message_id: "a", trace_id: "first",
  summary: "甲: 早上好", detail: { disposition: "batched_proactive", batch_count: 1 } };
const packet = { kind: "batch", chat_key: "group", trace_id: "last",
  detail: { count: 55, context_batch_count: 30, trigger: "proactive", messages: Array(20).fill("预览"),
    message_ids: ["a", "b"] } };

test("queue position, batch size, context and outgoing bubbles are independent", () => {
  assert.match(describeEvent(received).label, /入队第 1 条/);
  const card = describeEvent(packet);
  assert.equal(card.label, "打包判断 · 55 条");
  assert.match(card.summary, /定时触发.*30 条进入上下文/);
  assert.equal(isOutcome(packet), false);
  assert.equal(isOutcome(received), false);
  const sent = { kind: "sent", trace_id: "last", detail: { bubbles: ["早"] } };
  assert.ok(isOutcome(sent));
  assert.equal(describeEvent(sent).label, "已发送");
});

test("use same-chat membership or the trigger trace, never temporal overlap", () => {
  const other = { ...packet, chat_key: "different" };
  const output = { kind: "silent", chat_key: "group", trace_id: "last" };
  const sameTime = { ...received, message_id: "c", detail: { during_trace_ids: ["last"] } };
  assert.equal(relatedDecision(sameTime, [output, packet], []), undefined);
  assert.equal(relatedDecision(received, [other, output, packet], []), packet);
  assert.equal(relatedDecision({ ...received, trace_id: "last" }, [other], []), undefined);
  const legacy = { ...packet, detail: { count: 3, trigger: "direct" } };
  assert.equal(relatedDecision({ ...received, trace_id: "last" }, [legacy], []), legacy);
  assert.match(describeEvent(legacy).summary, /引用触发/);
  assert.equal(relatedDecision(received, [], [{ ...packet, batch: packet.detail }]).detail, packet.detail);
});

test("skipped packets without a trace can be opened and do not look like a model decision", () => {
  const skipped = { ...packet, trace_id: "", id: 9,
    detail: { ...packet.detail, skipped: true, reason: "hourly_chat_turns", context_batch_count: 0 } };
  assert.equal(relatedDecision(received, [skipped], []), skipped);
  assert.equal(describeEvent(skipped).label, "打包后跳过 · 55 条");
  assert.match(describeEvent(skipped).summary, /已达上限/);
  assert.doesNotMatch(describeEvent(skipped).summary, /进入上下文/);
});
