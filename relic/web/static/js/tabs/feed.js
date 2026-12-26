import { botApi, current } from "../api.js";
import { $, button, date, icon, node, timeShort } from "../dom.js";
import { reasonLabel, selectionFailure } from "../policy.js";
import { renderProgress, tickProgress } from "./progress.js";

const labels = {
  received: "收到消息", mention: "被提及", batch: "打包发送", sent: "已发送", observe: "观察试跑",
  silent: "静默", collect: "自动收录", platform: "平台状态", skip: "跳过", config: "配置", error: "异常",
};
const icons = {
  received: "trackReceived", sent: "sendIcon", working: "trackLoader", observe: "target", error: "shield",
  config: "sliders", collect: "book", skip: "clock", platform: "cable",
  silent: "trackMoon", mention: "trackMention", batch: "trackBatch",
};
const stages = {
  queued: "排队中", preparing: "准备语料", vision: "识图中", selecting: "推理中",
  verifying: "核对原话", sending: "发送中",
};
const isOutcome = e => e.trace_id && e.kind !== "received" && e.kind !== "batch";

function row(kind, room, label, summary, stamp, during) {
  const el = node("button", null, "track-row");
  el.type = "button";
  el.dataset.kind = kind;
  const mark = node("span", null, "track-icon");
  mark.append(icon(icons[kind] || "talk"));
  const copy = node("span", null, "track-copy");
  const top = node("span", null, "track-top");
  top.append(node("strong", room || "系统事件", "track-room"), node("span", label, "track-kind"));
  if (during) top.append(node("span", "推理期间", "track-during"));
  top.append(node("time", stamp));
  copy.append(top, node("span", summary, "track-summary"));
  el.append(mark, copy);
  return el;
}

function eventRow(s, ev) {
  const d = ev.detail || {};
  const failure = ev.kind === "silent" && selectionFailure(d);
  const mention = ev.kind === "received" && d.direct && !ev.chat_key?.startsWith("private:");
  const kind = failure ? "error" : mention ? "mention" : ev.kind;
  const label = failure ? "选句失败" : d.partial ? "部分发送" : labels[kind] || kind;
  const summary = ev.kind === "sent" && d.bubbles?.length ? d.bubbles.join(" / ")
    : failure || ev.summary || reasonLabel(d.reason);
  const el = row(kind, ev.chat_name || ev.chat_key, label, summary, timeShort(ev.created_at), d.during_trace_ids?.length);
  el.dataset.eventId = ev.id;
  el.onclick = () => choose(s, { event: ev });
  return el;
}

function matches(worker) {
  const chat = $("monitorChat").value;
  const q = $("eventSearch").value.trim().toLowerCase();
  return !$("eventKind").value && (!chat || worker.chat_key === chat) && (!q ||
    [worker.chat_name, worker.chat_key, worker.trigger_speaker, worker.trigger_text, worker.preview]
      .some(v => v?.toLowerCase().includes(q)));
}

function markSelection(s) {
  for (const el of document.querySelectorAll("#monitor .track-row")) {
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

function show(s, { worker, event, traceId = event?.trace_id }) {
  const panel = $("monitorDetail");
  const prev = s.selection;
  const same = worker && worker.trace_id === prev?.worker?.trace_id && event === prev.event;
  if (same && prev.worker === worker) return;
  const selection = s.selection = { worker, event, traceId };
  if (!same) panel.scrollTop = 0;
  const onRelated = id => {
    const related = s.events?.find(e => e.trace_id === id && isOutcome(e));
    choose(s, { traceId: id, event: related });
  };
  const paint = trace => panel.replaceChildren(renderProgress({ session: s, worker, event, trace, onRelated }));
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
      // An incoming message may be suppressed before a decision trace is created.
      if (event) paint();
      else panel.replaceChildren();
      if (event?.kind !== "received") {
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
  const id = sel?.worker?.trace_id || sel?.traceId;
  const live = id && s.runtime?.active_workers?.find(w => w.trace_id === id);
  const batch = sel?.event?.kind === "batch" ? sel.event : undefined;
  if (live) return show(s, { worker: live, event: batch });
  const outcome = id && events.find(e => e.trace_id === id && isOutcome(e));
  if (sel?.worker) {
    // stage_clear precedes persistence. Keep the pane until a fresh snapshot arrives.
    if (!refreshed && !outcome) return;
    return show(s, { traceId: id, event: batch || outcome || events.find(e => e.trace_id === id) });
  }
  // An interrupted turn may have a trace and only the originating message.
  if (sel?.traceId && outcome && (!sel.event || sel.event.kind === "received")) sel.event = outcome;
  if (s.inspecting && sel) return;
  if (workers.length) return show(s, { worker: workers[0] });
  if (sel?.traceId && sel.event?.kind === "received" && events.some(e => e.id === sel.event.id)) return;
  if (events.length) {
    const event = events.find(isOutcome) || events[0];
    if (sel?.event?.id === event.id) return;
    return show(s, { event, traceId: isOutcome(event) ? event.trace_id : null });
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
  $("monitorDetail").replaceChildren();
  s.eventPage = null;
  $("eventRows").replaceChildren();
  $("eventList").scrollTop = 0;
  $("latestEvents").hidden = $("moreEvents").hidden = true;
  renderWorkers(s);
}

export function appendEvents(s, events) {
  s.events.push(...events);
  $("eventRows").append(...events.map(ev => {
    const el = eventRow(s, ev);
    el.setAttribute("aria-pressed", String(ev.id === s.selection?.event?.id));
    return el;
  }));
}

export function paintEvents(s, events) {
  s.events = events;
  const box = $("eventRows");
  const old = new Map([...box.children].map(el => [el.dataset.eventId, el]));
  let cursor = box.firstElementChild;
  for (const ev of events) {
    const key = String(ev.id);
    const el = old.get(key) || eventRow(s, ev);
    old.delete(key);
    if (el === cursor) cursor = cursor.nextElementSibling;
    else box.insertBefore(el, cursor);
  }
  for (const stale of old.values()) stale.remove();
  if (!events.length) box.replaceChildren(node("div", "暂无匹配事件", "empty"));
  reconcile(s, true);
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
  const label = !room.direct ? "定时打包" : room.chat_key?.startsWith("private:") ? "私聊待发" : "被 @ 待发";
  info.append(node("span", label, "track-kind"),
    node("span", `已攒 ${room.pending_count ?? 1} 条`));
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
  $("pendingRooms").replaceChildren(...pending.map(pendingRoom));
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
    el.querySelector(".track-kind").textContent = output ? "接收输出" : stages[w.stage] || w.stage;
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
