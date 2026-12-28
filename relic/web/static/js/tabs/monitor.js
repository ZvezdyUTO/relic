import { confirmAction } from "../controls.js";
import { paintPolicyStatus } from "../policy.js";
import { botApi, current, run, tokenKey } from "../api.js";
import { $, format, node, toast } from "../dom.js";
import { historyCutoff, recentPageSize, refreshedEvents } from "../monitor-events.js";
import { appendEvents, paintEvents, renderWorkers, resetSelection } from "./feed.js";

function paintChatFilter(s) {
  const select = $("monitorChat");
  const selected = select.value;
  const stats = s.metrics?.by_chat || {};
  const rooms = new Map(s.rooms);
  for (const key of Object.keys(stats)) if (!rooms.has(key)) rooms.set(key, key);
  if (selected && !rooms.has(selected)) rooms.set(selected, selected);
  const options = [...rooms].sort(([a], [b]) => (stats[b]?.received || 0) - (stats[a]?.received || 0));
  const signature = JSON.stringify(options);
  if (s.chatOptions !== signature) {
    s.chatOptions = signature;
    select.replaceChildren(new Option("全部会话", ""), ...options.map(([id, name]) =>
      new Option(name && name !== id ? name + " · " + id : id, id)));
    select.value = selected;
  }
  const counts = stats[selected];
  $("chatMetrics").hidden = !selected;
  $("chatMetrics").textContent = !selected ? "" : counts
    ? `近 24 小时 · 收到 ${format(counts.received)} · 直连 ${format(counts.direct)} · 已发 ${format(counts.sent)} · 试跑 ${format(counts.dry_run)} · 静默 ${format(counts.silent)} · 异常 ${format(counts.error)}`
    : "近 24 小时暂无会话计数";
}

function paintMetrics(s, metrics, runtime) {
  if (metrics) s.metrics = metrics;
  if (runtime) s.runtime = runtime;
  const day = s.metrics?.last_24h || {};
  const lat = s.metrics?.latency || {};

  for (const [id, count] of [["dayReceived", day.received], ["daySent", day.sent], ["dayErrors", day.error]]) {
    const value = $(id);
    value.title = format(count);
    value.textContent = count >= 10000
      ? count.toLocaleString("zh-CN", { notation: "compact", maximumFractionDigits: 1 }) : value.title;
  }
  $("dayErrors").classList.toggle("has-errors", day.error > 0);

  paintChatFilter(s);
  const cards = [
    ["收到消息", format(day.received || 0)],
    ["被 @ / 引用", format(day.direct || 0)],
    ["实际发出回复", format(day.sent || 0)],
    ["观察试跑", format(day.dry_run)],
    ["静默", format(day.silent)],
    ["自动收录原话", format(day.auto_collect || 0)],
    ["决策记录 / 异常", `${format(day.traces)} / ${format(day.error)}`],
    ["平均 / P95 耗时（ms）", lat.samples ? `${lat.avg_ms} / ${lat.p95_ms}` : "—"],
  ];

  $("metricsGrid").replaceChildren(...cards.map(([label, val]) => {
    const item = node("div", null, "stat");
    item.append(node("small", label), node("b", val));
    return item;
  }));

  renderWorkers(s, !!runtime);
}

const eventPageSize = 20;
const historyPageSize = 200;

function eventQuery() {
  // Read one extra match so a full last page does not need another round trip.
  const qs = new URLSearchParams({ limit: String(eventPageSize + 1) });
  const chat = $("monitorChat").value, kind = $("eventKind").value, q = $("eventSearch").value.trim();
  if (chat) qs.set("chat_key", chat);
  if (kind) qs.set("kind", kind);
  if (q) qs.set("q", q);
  return qs.toString();
}

function eventFooter(label, enabled = false) {
  const more = $("moreEvents");
  more.hidden = !label;
  more.disabled = !enabled;
  more.textContent = label;
}

function displayPage(s, rows, append = false) {
  const previous = !append && s.eventPage?.query === eventQuery() ? s.events : null;
  const events = refreshedEvents(rows, previous, eventPageSize);
  const sameTail = previous?.length && events.at(-1)?.id === previous.at(-1).id;
  const retained = sameTail ? s.eventPage.hasOlder : undefined;
  if (append) appendEvents(s, events);
  else {
    s.eventPage = { query: eventQuery() };
    $("latestEvents").hidden = true;
    $("eventList").scrollTop = 0;
    paintEvents(s, events);
  }
  const more = retained ?? rows.length > eventPageSize;
  if (!append && retained == null && more && s.events.at(-1).created_at >= historyCutoff()) {
    // Paint the newest rows immediately. Fill the rest without making every SSE
    // refresh request three hours of data or changing the user's selection.
    loadOlder(s, true);
    return;
  }
  s.eventPage.hasOlder = more;
  eventFooter(more ? "加载更早的事件" : s.events.length ? "已到最早的事件" : "", more);
}

async function loadOlder(s, automatic = false) {
  const page = s.eventPage;
  if (!page || page.loading || (!automatic && $("moreEvents").disabled) || page.query !== eventQuery()) return;
  page.loading = true;
  eventFooter("正在加载更早的事件…");
  try {
    const query = new URLSearchParams(page.query);
    const limit = automatic ? historyPageSize : eventPageSize;
    const cutoff = historyCutoff();
    query.set("limit", String(limit + 1));
    while (true) {
      const before = s.events.at(-1).id;
      query.set("before_id", String(before));
      const { events } = await botApi(s, "/events?" + query);
      if (!current(s) || page !== s.eventPage || page.query !== eventQuery()) return;
      if (events[0]?.id >= before) {
        eventFooter("当前服务不支持加载更早的事件，请更新后端");
        return;
      }
      if (!automatic) return displayPage(s, events, true);
      const size = recentPageSize(events, cutoff, limit);
      if (size) appendEvents(s, events.slice(0, size));
      if (events.length <= limit || size < limit) {
        const more = page.hasOlder = events.length > size;
        eventFooter(more ? "加载更早的事件" : "已到最早的事件", more);
        return;
      }
    }
  } catch {
    if (current(s) && page === s.eventPage) eventFooter("加载失败，点击重试", true);
  } finally {
    page.loading = false;
    if (current(s) && page === s.eventPage && page.latest && !$("eventList").scrollTop) {
      displayPage(s, page.latest);
    }
  }
}

export async function loadEvents(s) {
  if (!current(s)) return;
  const ticket = s.eventLoadSeq = (s.eventLoadSeq || 0) + 1;
  const query = eventQuery();
  const data = await botApi(s, "/events?" + query);
  if (!current(s) || ticket !== s.eventLoadSeq || query !== eventQuery()) return;
  const rows = data.events;
  if (s.eventPage?.query === query && rows.length && s.events.length) {
    if (rows[0].id === s.events[0].id) return;
    // Do not move the user's reading position or invalidate an older-page request.
    if (s.eventPage.loading || $("eventList").scrollTop > 0) {
      s.eventPage.latest = rows;
      $("latestEvents").hidden = false;
      return;
    }
  }
  displayPage(s, rows);
}

function applyMetrics(s, data, revision) {
  // A live stage may have advanced while the metrics request was in flight.
  paintMetrics(s, data.metrics, revision === s.stageRevision ? data.runtime : null);
  paintPolicyStatus(s, data.policy_status);
}

function updateMetrics(s) {
  const revision = s.stageRevision;
  const ticket = s.metricLoadSeq = (s.metricLoadSeq || 0) + 1;
  botApi(s, "/metrics").then(data => {
    if (current(s) && ticket === s.metricLoadSeq) applyMetrics(s, data, revision);
  }).catch(() => {});
}

export async function refreshMonitorAll(s) {
  if (!current(s)) return;
  const revision = s.stageRevision;
  const mTicket = (s.metricLoadSeq = (s.metricLoadSeq || 0) + 1);
  s.streamPendingSince = 0;
  try {
    const [m] = await Promise.all([
      botApi(s, "/metrics"),
      loadEvents(s),
    ]);
    if (current(s) && mTicket === s.metricLoadSeq) applyMetrics(s, m, revision);
  } catch (e) {
    if (current(s)) toast("刷新监控失败 · " + e.message);
  }
}

function scheduleStreamRefresh(s) {
  const now = Date.now();
  if (!s.streamPendingSince) s.streamPendingSince = now;
  const elapsed = now - s.streamPendingSince;
  if (elapsed >= 1200) {
    clearTimeout(s.streamDebounce);
    s.streamDebounce = null;
    s.streamPendingSince = 0;
    if (current(s) && s.tab === "monitor") refreshMonitorAll(s);
    return;
  }
  clearTimeout(s.streamDebounce);
  s.streamDebounce = setTimeout(() => {
    s.streamDebounce = null;
    s.streamPendingSince = 0;
    if (current(s) && s.tab === "monitor") refreshMonitorAll(s);
  }, Math.min(280, 1200 - elapsed));
}

export function stopMonitorStream(s) {
  clearTimeout(s?.streamRetryTimer);
  clearTimeout(s?.streamDebounce);
  if (s?.liveTickTimer) {
    clearInterval(s.liveTickTimer);
    s.liveTickTimer = null;
  }
  s?.streamAbort?.abort();
  if (s) {
    s.streamAbort = null;
    s.streamPendingSince = 0;
  }
}

export async function startMonitorStream(s) {
  if (!current(s) || s.tab !== "monitor" || document.hidden || s.streamAbort) return;
  clearTimeout(s.streamRetryTimer);
  const ctrl = new AbortController();
  s.streamAbort = ctrl;
  if (!s.streamRetryMs) s.streamRetryMs = 1500;
  $("eventStreamHint").hidden = false;
  $("eventStreamHint").textContent = "正在连接实时事件流…";

  try {
    const headers = { Accept: "text/event-stream" };
    const tok = sessionStorage.getItem(tokenKey);
    if (tok) headers["X-Admin-Token"] = tok;
    const res = await fetch(`/api/${s.path}/stream`, {
      headers,
      signal: ctrl.signal,
      cache: "no-store",
      redirect: "error",
    });
    if (!res.ok || ctrl.signal.aborted) throw Error("HTTP " + res.status);
    $("eventStreamHint").hidden = true;
    $("eventStreamHint").textContent = "SSE 实时追踪已连接";
    const isReconnect = !!s.streamDisconnectedOnce;
    if (isReconnect) refreshMonitorAll(s);

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (!ctrl.signal.aborted && current(s)) {
      const { value, done } = await reader.read();
      if (done || ctrl.signal.aborted) break;
      buf += decoder.decode(value, { stream: true });
      const lines = buf.split("\n");
      buf = lines.pop() || "";
      for (const line of lines) {
        if (!line.startsWith("data:")) continue;
        const payload = JSON.parse(line.slice(5));
        if (!current(s)) return;
        if (payload.type === "snapshot" || payload.type === "heartbeat") {
          s.stageRevision++;
          paintMetrics(s, payload.metrics, payload.runtime);
          s.streamDisconnectedOnce = false;
          s.streamRetryMs = 1500;
          if (payload.type === "heartbeat") updateMetrics(s);
        } else if (payload.type === "platform_status") {
          s.onPlatformStatus?.(payload);
        } else if (payload.type === "pending") {
          s.stageRevision++;
          s.runtime = { ...s.runtime, pending_rooms: payload.pending_rooms || [] };
          renderWorkers(s);
        } else if (payload.type === "stage" || payload.type === "stage_clear") {
          if (!payload.trace_id) continue;
          s.stageRevision++;
          const workers = [...(s.runtime?.active_workers || [])];
          const idx = workers.findIndex(w => w.trace_id === payload.trace_id);
          if (payload.type === "stage_clear") {
            if (idx >= 0) workers.splice(idx, 1);
            scheduleStreamRefresh(s);
          } else if (idx >= 0) {
            workers[idx] = payload;
          } else {
            workers.push(payload);
          }
          s.runtime = { ...s.runtime, active_workers: workers };
          renderWorkers(s);
        } else if (payload.type === "event" || payload.type === "trace") {
          scheduleStreamRefresh(s);
        }
      }
    }
  } catch {
    // Reconnect with bounded exponential backoff
  } finally {
    if (s.streamAbort === ctrl) {
      s.streamAbort = null;
      s.streamDisconnectedOnce = true;
      if (current(s) && s.tab === "monitor" && !document.hidden) {
        const waitMs = s.streamRetryMs || 1500;
        s.streamRetryMs = Math.min(30000, Math.round(waitMs * 1.8));
        $("eventStreamHint").hidden = false;
        $("eventStreamHint").textContent = `连接断开，${Math.round(waitMs / 100) / 10}s 后重连…`;
        s.streamRetryTimer = setTimeout(() => startMonitorStream(s), waitMs);
      }
    }
  }
}

export function initMonitor(s, { onPlatformStatus } = {}) {
  s.onPlatformStatus = onPlatformStatus;
  s.stageRevision = 0;
  const usage = $("policyStatus");
  document.addEventListener("click", e => {
    if (!usage.contains(e.target)) usage.open = false;
  }, { signal: s.controller.signal });
  document.addEventListener("keydown", e => {
    if (e.key === "Escape") usage.open = false;
  }, { signal: s.controller.signal });
  for (const id of ["refreshMonitor", "resetFilters", "clearObs"]) {
    $(id).addEventListener("click", () => $("monitorMore").hidePopover?.());
  }
  const list = $("eventList");
  $("latestEvents").onclick = () => {
    if (s.eventPage?.latest) displayPage(s, s.eventPage.latest);
  };
  $("moreEvents").onclick = () => loadOlder(s);
  list.onscroll = () => {
    if (!current(s) || s.tab !== "monitor") return;
    if (list.scrollTop <= 0 && s.eventPage?.latest) displayPage(s, s.eventPage.latest);
    else if (list.scrollTop > 0 && list.scrollHeight - list.scrollTop - list.clientHeight <= 16) loadOlder(s);
  };
  $("refreshMonitor").onclick = () => refreshMonitorAll(s);
  $("monitorChat").onchange = () => {
    resetSelection(s);
    paintChatFilter(s);
    refreshMonitorAll(s);
  };
  $("resetFilters").onclick = () => {
    clearTimeout(s.searchTimer);
    for (const id of ["monitorChat", "eventKind", "eventSearch"]) $(id).value = "";
    $("monitorChat").onchange();
  };
  $("eventKind").onchange = () => {
    resetSelection(s);
    run(s, null, null, () => loadEvents(s));
  };
  $("eventSearch").oninput = () => {
    clearTimeout(s.searchTimer);
    s.searchTimer = setTimeout(() => $("eventKind").onchange(), 240);
  };
  $("clearObs").onclick = () => run(s, $("clearObs"), null, async () => {
    if (!await confirmAction("清空当前角色所有会话的事件和决策记录？筛选范围不影响清空操作，遥测计数将保留。", {
      title: "清空追踪记录", confirmLabel: "确认清空", signal: s.controller.signal,
    })) return;
    await botApi(s, "/observability/clear", {});
    resetSelection(s);
    toast("追踪记录已清空");
    await refreshMonitorAll(s);
  });
}
