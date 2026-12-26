import assert from "node:assert/strict";
import { test } from "node:test";
import { describeEvent, groupReceipts, historyCutoff, recentPageSize, isOutcome, refreshedEvents, relatedDecision } from "../relic/web/static/js/monitor-events.js";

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
  assert.deepEqual(groupReceipts([sameTime, received]), [[sameTime, received]]);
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

test("adjacent ordinary receipts fold newest first, across pages and new arrivals", () => {
  const incoming = id => ({ ...received, id, sender_name: "成员 " + id });
  const page = [incoming(9), incoming(8)];
  const history = [incoming(7), { ...packet, id: 6 }, incoming(5)];
  const ids = rows => groupReceipts(rows).map(run => run.map(row => row.id));
  assert.deepEqual(ids(page), [[9, 8]]);
  assert.deepEqual(ids(page.concat(history)), [[9, 8, 7], [6], [5]]);
  assert.deepEqual(ids([incoming(10), ...page]), [[10, 9, 8]]);
  assert.deepEqual(ids([]), []);
});

test("filter gaps, other rooms, roles, group mentions and decisions break a run", () => {
  const newer = { ...received, id: 8 }, older = { ...received, id: 6 };
  assert.equal(groupReceipts([newer, older]).length, 1);
  assert.equal(groupReceipts([newer, older], true).length, 2);
  assert.equal(groupReceipts([newer, { ...older, id: 7 }], true).length, 1);
  for (const boundary of [
    { kind: "sent" }, { kind: "batch" }, { kind: "skip" }, { kind: "platform" },
    { chat_key: "different" }, { chat_key: "" }, { bot_id: "another" }, { detail: { direct: true } },
  ]) {
    const middle = { ...received, id: 7, ...boundary };
    assert.deepEqual(groupReceipts([newer, middle, older]), [[newer], [middle], [older]]);
  }
  const direct = { ...newer, chat_key: "private:friend", detail: { direct: true } };
  assert.equal(groupReceipts([direct, { ...direct, id: 7 }]).length, 1);
});

test("refresh retains the loaded depth only on overlapping pages and excludes lookahead", () => {
  const page = (...ids) => ids.map(id => ({ ...received, id }));
  const first = page(7, 6, 5, 4);
  assert.deepEqual(refreshedEvents(first, null, 3), page(7, 6, 5));
  const loaded = page(7, 6, 5, 4, 3, 2);
  const refreshed = refreshedEvents(page(9, 8, 7, 6), loaded, 3);
  assert.deepEqual(refreshed, page(9, 8, 7, 6, 5, 4));
  assert.deepEqual(refreshedEvents(page(12, 11, 10, 9), loaded, 3), page(12, 11, 10));
  assert.deepEqual(refreshedEvents([], loaded, 3), []);
});

test("initial history includes three hours, preserves lookahead and survives live inserts", () => {
  const cutoff = historyCutoff(20000 * 1000);
  assert.equal(cutoff, 9200);
  const events = [20000, 17600, 12400, 9200, 9199].map((created_at, i) => ({ id: 5 - i, created_at }));
  assert.equal(recentPageSize(events, cutoff, 4), 4);
  assert.equal(recentPageSize(events.slice(2), cutoff, 4), 2);
  assert.equal(recentPageSize(events.slice(4), cutoff, 4), 0);
  assert.deepEqual(refreshedEvents(events.slice(0, 3), events.slice(1, 4), 2, cutoff), events.slice(0, 4));
});
