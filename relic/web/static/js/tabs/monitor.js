import { paintPolicyStatus } from "../policy.js";
import { botApi, current, run, tokenKey } from "../api.js";
import { $, format, node, toast } from "../dom.js";
import { paintEvents, renderWorkers, resetSelection } from "./feed.js";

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

  paintChatFilter(s);
  const cards = [
    ["收到消息", format(day.received || 0)],
    ["被 @ / 引用", format(day.direct || 0)],
    ["实际发出回复", format(day.sent || 0)],
    ["观察试跑", format(day.dry_run)],
    ["静默", format(day.silent)],
    ["自动收录原话", format(day.auto_collect || 0)],
    ["决策记录 / 异常", `${format(day.traces)} / ${format(day.error)}`],
    ["平均 / P95 耗时", lat.samples ? `${lat.avg_ms} / ${lat.p95_ms} ms` : "—"],
  ];

  $("metricsGrid").replaceChildren(...cards.map(([label, val]) => {
    const item = node("div", null, "stat");
    item.append(node("small", label), node("b", val));
    return item;
  }));

  renderWorkers(s, !!runtime);
}

export async function loadEvents(s) {
  if (!current(s)) return;
  const ticket = (s.eventLoadSeq = (s.eventLoadSeq || 0) + 1);
  const kind = $("eventKind").value;
  const q = $("eventSearch").value.trim();
  const qs = new URLSearchParams({ limit: "150" });
  if ($("monitorChat").value) qs.set("chat_key", $("monitorChat").value);
  if (kind) qs.set("kind", kind);
  if (q) qs.set("q", q);
  const data = await botApi(s, "/events?" + qs.toString());
  if (!current(s) || ticket !== s.eventLoadSeq) return;
  paintEvents(s, data.events || []);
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
  if (!current(s) || s.tab !== "monitor" || !$("autoStream")?.checked || document.hidden || s.streamAbort) return;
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
      if (current(s) && s.tab === "monitor" && $("autoStream")?.checked && !document.hidden) {
        const waitMs = s.streamRetryMs || 1500;
        s.streamRetryMs = Math.min(30000, Math.round(waitMs * 1.8));
        $("eventStreamHint").hidden = false;
        $("eventStreamHint").textContent = `连接断开，${Math.round(waitMs / 100) / 10}s 后重连…`;
        s.streamRetryTimer = setTimeout(() => startMonitorStream(s), waitMs);
      }
    }
  }
}

export function initMonitor(s) {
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
  $("autoStream").onchange = () => {
    if ($("autoStream").checked) {
      refreshMonitorAll(s);
      startMonitorStream(s);
    } else {
      stopMonitorStream(s);
      $("eventStreamHint").hidden = false;
      $("eventStreamHint").textContent = "实时推送已暂停";
    }
  };
  $("clearObs").onclick = () => run(s, $("clearObs"), null, async () => {
    if (!confirm("清空当前角色所有会话的事件和决策记录？筛选范围不影响清空操作，遥测计数将保留。")) return;
    await botApi(s, "/observability/clear", {});
    resetSelection(s);
    toast("追踪记录已清空");
    await refreshMonitorAll(s);
  });
}
