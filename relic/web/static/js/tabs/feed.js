import { botApi, current } from "../api.js";
import { $, button, date, icon, node, timeShort, toast } from "../dom.js";
import { describeEvent, groupReceipts, isOutcome, relatedDecision } from "../monitor-events.js";
import { turnReplyMode } from "../policy.js";
import { renderProgress, tickProgress } from "./progress.js";

const icons = {
  received: "trackReceived", sent: "sendIcon", working: "trackLoader", observe: "target", error: "shield",
  config: "sliders", collect: "book", skip: "clock", platform: "cable",
  silent: "trackMoon", mention: "trackMention", batch: "trackBatch",
};
const stages = {
  queued: "排队中", preparing: "准备语料", vision: "识图中", selecting: "推理中",
  verifying: "核对原话", sending: "发送中",
};
function row(kind, room, label, summary, stamp, tag = "button") {
  const el = node(tag, null, "track-row");
  if (tag === "button") el.type = "button";
  el.dataset.kind = kind;
  const mark = node("span", null, "track-icon");
  mark.append(icon(icons[kind] || "talk"));
  const copy = node("span", null, "track-copy");
  const top = node("span", null, "track-top");
  top.append(node("strong", room || "系统事件", "track-room"), node("span", label, "track-kind"));
  top.append(node("time", stamp));
  copy.append(top, node("span", summary, "track-summary"));
  el.append(mark, copy);
  return el;
}

function eventRow(s, ev) {
  const { kind, label, summary } = describeEvent(ev);
  const el = row(kind, ev.chat_name || ev.chat_key, label, summary, timeShort(ev.created_at));
  el.dataset.eventId = ev.id;
  if (kind === "batch") {
    if (ev.trace_id) el.dataset.batchId = ev.trace_id;
    if (ev.detail?.skipped) el.classList.add("batch-skipped");
  }
  el.onclick = () => choose(s, { event: ev });
  return el;
}

function messageItem(s, ev) {
  const item = button(null, () => choose(s, { event: ev }), "message-item");
  const name = ev.sender_name || ev.sender_id || "";
  const summary = ev.summary || "";
  const text = name && summary.startsWith(name + ": ") ? summary.slice(name.length + 2) : summary;
  item.dataset.eventId = ev.id;
  item.title = [describeEvent(ev).label, summary]
    .filter(Boolean).join(" · ");
  item.append(node("span", name, "message-sender"), node("span", text, "message-copy"),
    node("time", timeShort(ev.created_at)));
  item.setAttribute("aria-pressed", String(s.selection?.event?.id === ev.id));
  return item;
}

function messageGroup(s, messages, open) {
  const first = messages[0], room = first.chat_name || first.chat_key;
  const group = node("section", null, "message-group");
  const time = timeShort(first.created_at);
  const head = row("received", room, "收到消息", first.summary, time, "div");
  head.classList.add("message-head");
  const latest = button(null, () => choose(s, { event: first }), "message-latest");
  latest.setAttribute("aria-label", room + "，查看最新消息，" + time + "，" + first.summary);
  latest.setAttribute("aria-controls", "monitorDetail");
  head.prepend(latest);
  const toggle = button(null, null, "message-toggle");
  const preview = head.querySelector(".track-summary");
  const stamp = head.querySelector("time");
  const list = node("div", null, "message-list");
  const count = messages.length + " 条";
  const caret = node("span", null, "message-chevron");
  caret.setAttribute("aria-hidden", "true");
  toggle.append(caret);
  stamp.before(node("span", count, "message-count"), toggle);
  group.dataset.first = first.id;
  group.dataset.last = messages.at(-1).id;
  list.id = "messages-" + first.id;
  toggle.setAttribute("aria-controls", list.id);
  function expand(value) {
    group.classList.toggle("is-open", value);
    toggle.setAttribute("aria-expanded", String(value));
    toggle.title = (value ? "收起" : "展开") + " " + count + "消息";
    toggle.setAttribute("aria-label", room + "，" + toggle.title);
    stamp.textContent = value ? "最新在前" : time;
    preview.hidden = value;
    list.hidden = !value;
    if (value && !list.childElementCount) list.append(...messages.map(ev => messageItem(s, ev)));
  }
  toggle.onclick = () => expand(list.hidden);
  group.append(head, list);
  expand(open);
  return group;
}

function matches(worker) {
  const chat = $("monitorChat").value;
  const q = $("eventSearch").value.trim().toLowerCase();
  const kind = $("eventKind").value;
  const batch = worker.batch || (worker.pending_count && !worker.chat_key?.startsWith("private:"));
  return (!kind || (kind === "batch" && batch)) && (!chat || worker.chat_key === chat) && (!q ||
    [worker.chat_name, worker.chat_key, worker.trigger_speaker, worker.trigger_text, worker.preview]
      .some(v => v?.toLowerCase().includes(q)));
}

function markSelection(s) {
  const active = new Set(s.visibleWorkers?.map(w => w.trace_id));
  const selectedGroup = s.messageGroups?.get(s.selection?.event?.id);
  const previous = $("eventRows").querySelector(".has-selection");
  if (previous !== selectedGroup) {
    previous?.classList.remove("has-selection");
    selectedGroup?.classList.add("has-selection");
  }
  for (const el of document.querySelectorAll("#eventRows [data-event-id], #liveWorkers .track-row")) {
    // While a batch is running, its live card already represents this decision.
    if (el.dataset.batchId) el.hidden = active.has(el.dataset.batchId);
    const selected = el.dataset.traceId ? el.dataset.traceId === s.selection?.worker?.trace_id
      : el.dataset.eventId === String(s.selection?.event?.id);
    if (el.getAttribute("aria-pressed") !== String(selected)) el.setAttribute("aria-pressed", String(selected));
  }
}

function choose(s, target) {
  s.inspecting = true;
  show(s, target);
  markSelection(s);
  if (matchMedia("(max-width: 760px)").matches) $("monitorDetail").scrollIntoView({ block: "start" });
}

function relation(s, event) {
  return relatedDecision(event, s.events || [], s.runtime?.active_workers || []);
}

function openMessage(s, chat, messageId) {
  const event = messageId && chat && s.events?.find(e =>
    e.kind === "received" && e.chat_key === chat && e.message_id === messageId);
  if (!event) return toast("当前列表中没有这条消息，请检查筛选条件或加载更早的事件");
  const group = s.messageGroups?.get(event.id);
  if (group && !group.classList.contains("is-open")) group.querySelector(".message-toggle").click();
  choose(s, { event });
  const list = $("eventList");
  const row = list.querySelector('[data-event-id="' + event.id + '"]');
  if (row) {
    const bounds = list.getBoundingClientRect(), item = row.getBoundingClientRect();
    if (item.top < bounds.top) list.scrollTop += item.top - bounds.top;
    else if (item.bottom > bounds.bottom) list.scrollTop += item.bottom - bounds.bottom;
  }
}

function show(s, { worker, event, traceId = event?.trace_id }) {
  if (event?.kind === "received") traceId = null;
  const panel = $("monitorDetail");
  const prev = s.selection;
  const same = worker && worker.trace_id === prev?.worker?.trace_id && event?.id === prev.event?.id;
  // A heartbeat repeats the same stage with a new elapsed time. Keep the graph and its focus.
  if (same && (prev.worker === worker || (worker.updated_at != null && worker.updated_at === prev.worker.updated_at))) {
    prev.worker = worker;
    return;
  }
  const relatedBatch = relation(s, event);
  const selection = s.selection = { worker, event, traceId, relatedBatch };
  if (!same) panel.scrollTop = 0;
  const onRelated = id => {
    if (id?.kind === "batch") return choose(s, { event: id });
    if (!id && relatedBatch?.id) return choose(s, { event: relatedBatch });
    const related = s.events?.find(e => e.trace_id === id && e.kind === "batch")
      || s.events?.find(e => e.trace_id === id && isOutcome(e));
    choose(s, { traceId: id, event: related });
  };
  const paint = trace => panel.replaceChildren(renderProgress({
    session: s, worker, event, trace, relatedBatch, onRelated,
    onMessage: messageId => openMessage(s, trace?.chat_key || worker?.chat_key || event?.chat_key, messageId),
  }));
  if (worker || !traceId) return paint();
  const running = s.runtime?.active_workers?.find(w => w.trace_id === traceId);
  if (running) return show(s, { worker: running, event: event?.kind === "batch" ? event : undefined });
  const load = async () => {
    panel.replaceChildren(node("div", "正在读取推理记录…", "empty"));
    try {
      const { trace } = await botApi(s, "/traces/" + encodeURIComponent(traceId));
      if (current(s) && selection === s.selection) paint(trace);
    } catch (err) {
      if (!current(s) || selection !== s.selection) return;
      // The event snapshot remains useful if the full trace has expired.
      if (event) paint();
      else panel.replaceChildren();
      if (!event?.detail?.skipped) {
        const error = node("div", null, "empty");
        error.append(node("p", err.message), button("重试", load, "thin"));
        panel.append(error);
      }
    }
  };
  load();
}

function reconcile(s, refreshed = false) {
  const workers = s.visibleWorkers || [];
  const events = s.events || [];
  const sel = s.selection;
  if (sel?.event?.kind === "received" && (s.inspecting || events[0]?.id === sel.event.id)) {
    const related = relation(s, sel.event);
    const previous = sel.relatedBatch;
    if (related && (related.trace_id !== previous?.trace_id || related.detail?.count !== previous?.detail?.count)) {
      return show(s, { event: sel.event });
    }
    if (s.inspecting) return;
  }
  const id = sel?.worker?.trace_id || sel?.traceId;
  const live = id && s.runtime?.active_workers?.find(w => w.trace_id === id);
  const batch = sel?.event?.kind === "batch" ? sel.event
    : id && events.find(e => e.trace_id === id && e.kind === "batch");
  if (live) return show(s, { worker: live, event: batch });
  const outcome = id && events.find(e => e.trace_id === id && isOutcome(e));
  if (sel?.worker) {
    // stage_clear precedes persistence. Keep the pane until a fresh snapshot arrives.
    if (!refreshed && !outcome) return;
    return show(s, { traceId: id, event: batch || outcome });
  }
  if (s.inspecting && sel) return;
  if (workers.length) return show(s, { worker: workers[0] });
  if (events.length) {
    const event = events[0];
    if (sel?.event?.id === event.id) return;
    return show(s, { event });
  }
  if (s.events) {
    s.selection = null;
    $("monitorDetail").replaceChildren(node("div", "选择事件查看详情", "empty"));
  }
}

export function resetSelection(s) {
  s.inspecting = false;
  s.selection = null;
  s.events = null;
  s.messageGroups = null;
  $("monitorDetail").replaceChildren();
  s.eventPage = null;
  $("eventRows").replaceChildren();
  $("eventList").scrollTop = 0;
  $("latestEvents").hidden = $("moreEvents").hidden = true;
  renderWorkers(s);
}

export function appendEvents(s, events) {
  // A run can span the pagination boundary.
  paintEvents(s, s.events.concat(events), true);
}

export function paintEvents(s, events, append = false) {
  s.events = events;
  const box = $("eventRows");
  const old = new Map([...box.children].map(el => [el.dataset.eventId || el.dataset.first, el]));
  const previous = s.messageGroups;
  s.messageGroups = new Map();
  const searching = !!$("eventSearch").value.trim();
  const filtered = searching || !!$("monitorChat").value || !!$("eventKind").value;
  const rows = [];
  for (const run of groupReceipts(events, filtered)) {
    const key = String(run[0].id);
    let el = old.get(key);
    if (run.length === 1) {
      if (!el?.dataset.eventId) el = eventRow(s, run[0]);
    } else {
      const last = run.at(-1).id;
      if (el?.dataset.last !== String(last)) {
        // SSE prepends to a group, pagination extends the other end.
        const prior = previous?.get(run[0].id) || previous?.get(last);
        el = messageGroup(s, run, prior?.classList.contains("is-open") ?? searching);
      }
      for (const ev of run) s.messageGroups.set(ev.id, el);
    }
    if (el === old.get(key)) old.delete(key);
    rows.push(el);
  }
  // Remove superseded groups first so inserting a new head never detaches the unchanged tail.
  for (const stale of old.values()) stale.remove();
  let cursor = box.firstElementChild;
  for (const el of rows) {
    if (el === cursor) cursor = cursor.nextElementSibling;
    else box.insertBefore(el, cursor);
  }
  if (!events.length) box.append(node("div", "暂无匹配事件", "empty"));
  reconcile(s, !append);
  markSelection(s);
}

function pendingRoom(room) {
  const card = node("div", null, "pending-room" + (room.direct ? " direct" : ""));
  const mark = node("span", null, "track-icon");
  mark.append(icon(room.direct ? "trackMention" : "trackBatch"));
  const body = node("div", null, "track-copy");
  const top = node("div", null, "track-top");
  const time = node("time");
  time.dataset.triggerAt = room.trigger_at ?? Date.now() / 1000 + room.remaining_sec;
  time.title = "预计触发时间 " + date(time.dataset.triggerAt);
  top.append(node("strong", room.chat_name || room.chat_key, "track-room"), time);
  const info = node("div", null, "pending-info");
  const label = !room.direct ? "定时打包" : room.chat_key?.startsWith("private:") ? "私聊" : "@ / 引用触发";
  info.append(node("span", label, "track-kind"),
    node("span", `待判断 ${room.pending_count ?? 1} 条`));
  body.append(top, info);
  if (room.preview) body.append(node("div", "最新 · " + room.preview, "track-summary"));
  card.append(mark, body);
  return card;
}

function countdown(seconds) {
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds / 3600) % 24;
  const minutes = Math.floor(seconds / 60) % 60;
  return [days && `${days} 天`, hours && `${hours} 小时`, minutes && `${minutes} 分`, `${seconds % 60} 秒`]
    .filter(Boolean).join(" ");
}

function tick(s) {
  const now = Date.now() / 1000;
  for (const el of $("liveWorkers").children) {
    el.querySelector("time").textContent = Math.max(0, now - Number(el.dataset.start)).toFixed(1) + " s";
  }
  for (const time of $("pendingRooms").querySelectorAll("time")) {
    const remaining = Math.max(0, Math.ceil(Number(time.dataset.triggerAt) - now));
    const text = "剩余 " + countdown(remaining);
    if (time.textContent !== text) time.textContent = text;
  }
  if (s.selection?.worker) tickProgress($("monitorDetail"), s.selection.worker);
}

export function renderWorkers(s, snapshot = false) {
  const workers = s.visibleWorkers = (s.runtime?.active_workers || []).filter(matches);
  const pending = (s.runtime?.pending_rooms || []).filter(matches);
  $("liveStageCard").hidden = !workers.length && !pending.length;
  $("streamStatus").textContent = `执行 ${workers.length} · 等待 ${pending.length}`;
  // Countdown changes are painted by tick(), independently of stage and heartbeat snapshots.
  const pendingKey = JSON.stringify(pending.map(room => [
    room.chat_key, room.chat_name, room.direct, room.trigger_at ?? room.remaining_sec, room.pending_count, room.preview,
  ]));
  if (s.pendingKey !== pendingKey) {
    $("pendingRooms").replaceChildren(...pending.map(pendingRoom));
    s.pendingKey = pendingKey;
  }
  const box = $("liveWorkers");
  const old = new Map([...box.children].map(el => [el.dataset.traceId, el]));
  for (const w of workers) {
    const output = w.progress?.at(-1)?.event === "output";
    const text = output ? "已接收 " + w.progress.at(-1).chars + " 字" : w.detail || w.trigger_text;
    const summary = [w.model, text].filter(Boolean).join(" · ");
    let el = old.get(w.trace_id);
    if (!el) {
      el = row("working", w.chat_name || w.chat_key, "", "", "");
      el.dataset.traceId = w.trace_id;
      el.onclick = () => choose(s, { worker: s.visibleWorkers.find(item => item.trace_id === w.trace_id) });
      box.append(el);
    }
    old.delete(w.trace_id);
    el.dataset.start = w.started_at;
    el.querySelector(".track-room").textContent = w.chat_name || w.chat_key;
    const ai = (turnReplyMode(w) || s.saved?.reply_mode) === "ai";
    const aiStage = ai && { preparing: "准备回复", selecting: "生成中", verifying: "检查发送条件" }[w.stage];
    const stage = output ? "接收输出" : w.progress?.at(-1)?.event === "tool" ? "调用工具中" : aiStage || stages[w.stage] || w.stage;
    el.querySelector(".track-kind").textContent = w.batch?.count ? `打包 ${w.batch.count} 条 · ${stage}` : stage;
    el.querySelector(".track-summary").textContent = summary;
  }
  for (const stale of old.values()) stale.remove();
  reconcile(s, snapshot);
  markSelection(s);
  tick(s);
  clearInterval(s.liveTickTimer);
  const running = workers.length || s.selection?.worker;
  if ((running || pending.length) && s.tab === "monitor" && !document.hidden) {
    s.liveTickTimer = setInterval(() => tick(s), running ? 200 : 1000);
  }
}
