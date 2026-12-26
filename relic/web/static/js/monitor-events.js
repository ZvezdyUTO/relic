import { reasonLabel, selectionFailure } from "./policy.js";

const labels = {
  received: "收到消息", mention: "被提及", batch: "打包判断", sent: "已发送", observe: "观察试跑",
  silent: "静默", collect: "自动收录", platform: "平台状态", skip: "跳过", config: "配置", error: "异常",
};
export const isOutcome = e => e.trace_id && e.kind !== "received" && e.kind !== "batch";

// A receipt can share a trace ID with its batch, but remains its own inspectable event.
export function relatedDecision(event, events, workers) {
  if (event?.kind !== "received") return;
  const sameTurn = item => event.trace_id && item.trace_id === event.trace_id;
  const member = (item, batch) => item.chat_key === event.chat_key && (sameTurn(item) ||
    (event.message_id && Array.isArray(batch?.message_ids) && batch.message_ids.includes(event.message_id)));
  const recorded = events.find(e => e.kind === "batch" && member(e, e.detail));
  if (recorded) return recorded;
  const running = workers.find(w => member(w, w.batch));
  if (running) return { trace_id: running.trace_id, detail: running.batch };
  const outcome = events.find(e => isOutcome(e) && sameTurn(e) && e.chat_key === event.chat_key);
  if (outcome) return { trace_id: outcome.trace_id };
}

const mention = ev => ev.kind === "received" && ev.detail?.direct && !ev.chat_key?.startsWith("private:");

// Pages follow the API's descending id cursor. Under server-side filters a gap may
// hide a reply, another conversation, or a decision, so don't bridge that gap.
export function groupReceipts(events, filtered = false) {
  const groups = [];
  let prev;
  for (const event of events) {
    const foldable = event.kind === "received" && event.chat_key && !mention(event);
    if (foldable && prev && event.chat_key === prev.chat_key && event.bot_id === prev.bot_id &&
        (!filtered || prev.id - event.id === 1)) {
      groups.at(-1).push(event);
    } else groups.push([event]);
    prev = foldable ? event : null;
  }
  return groups;
}

// Several folded pages can fit at scrollTop 0. Keep the loaded depth when the
// refresh overlaps the previous head, without joining disjoint snapshots.
export function historyCutoff(now = Date.now()) {
  return now / 1000 - 3 * 60 * 60;
}

// Keep the first older event as lookahead for the manual pagination button.
export function recentPageSize(rows, cutoff, limit) {
  const end = rows.findIndex(e => e.created_at < cutoff);
  return end < 0 ? Math.min(rows.length, limit) : Math.min(end, limit);
}

export function refreshedEvents(rows, previous, pageSize, cutoff = historyCutoff()) {
  if (previous?.length > pageSize && rows.length > pageSize) {
    const overlap = rows.findIndex(e => e.id === previous[0].id);
    if (overlap > 0) {
      let keep = previous.length - overlap;
      while (keep < previous.length && previous[keep].created_at >= cutoff) keep++;
      return rows.slice(0, overlap).concat(previous.slice(0, keep));
    }
  }
  return rows.slice(0, pageSize);
}

export function describeEvent(ev) {
  const d = ev.detail || {};
  if (ev.kind === "batch") {
    const count = d.count ?? d.messages?.length;
    const label = (d.skipped ? "打包后跳过" : labels.batch) + (count == null ? "" : ` · ${count} 条`);
    const trigger = d.trigger === "direct" ? "@ / 引用触发" : d.trigger === "proactive" ? "定时触发" : "";
    const duration = d.window_sec > 0 ? `累计 ${d.window_sec} 秒` : "";
    const context = d.context_batch_count != null && d.context_batch_count !== count
      ? `本包 ${d.context_batch_count} 条进入上下文` : "";
    const summary = [trigger, duration, d.skipped ? reasonLabel(d.reason) : context].filter(Boolean).join(" · ");
    return { kind: "batch", label, summary };
  }
  const failure = ev.kind === "silent" && selectionFailure(d);
  const kind = failure ? "error" : mention(ev) ? "mention" : ev.kind;
  const position = ev.kind === "received" && d.disposition === "batched_proactive" && d.batch_count > 0;
  const label = failure ? "选句失败" : d.partial ? "部分发送"
    : position ? `收到消息 · 入队第 ${d.batch_count} 条` : labels[kind] || kind;
  const summary = ev.kind === "sent" && d.bubbles?.length ? d.bubbles.join(" / ")
    : failure || ev.summary || reasonLabel(d.reason);
  return { kind, label, summary };
}
