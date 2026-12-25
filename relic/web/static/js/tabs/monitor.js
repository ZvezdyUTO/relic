import { paintPolicyStatus, reasonLabel, selectionFailure } from "../policy.js";
import { botApi, current, run, tokenKey } from "../api.js";
import { $, button, format, node, timeShort, toast } from "../dom.js";
import { renderGraph } from "../graph.js";

const stageNames = {
  queued: "排队等待中",
  vision: "识图中",
  preparing: "装配全量语料与避重",
  selecting: "全量选句与双重核对中",
  sending: "拟人连发中",
};

const eventBadges = {
  received: ["收到消息", ""],
  sent: ["已发送", "good"],
  observe: ["观察试跑", "purple"],
  silent: ["静默", ""],
  collect: ["自动收录", "good"],
  platform: ["平台状态", ""],
  skip: ["跳过", ""],
  config: ["配置", "warn"],
  error: ["异常", "err"],
};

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
  $("chatMetrics").textContent = !selected ? "最新事件在前 · 点击标有「决策图」的事件查看详情" : counts
    ? `近 24 小时 · 收到 ${format(counts.received)} · 直连 ${format(counts.direct)} · 已发 ${format(counts.sent)} · 试跑 ${format(counts.dry_run)} · 静默 ${format(counts.silent)} · 异常 ${format(counts.error)}`
    : "近 24 小时暂无会话计数";
}

function renderLiveWorkers(s) {
  const workers = s.runtime?.active_workers || [];
  const pending = s.runtime?.pending_rooms || [];
  const stageCard = $("liveStageCard");
  if (!stageCard) return;
  if (!workers.length && !pending.length) {
    stageCard.hidden = true;
    if (s.liveTickTimer) {
      clearInterval(s.liveTickTimer);
      s.liveTickTimer = null;
    }
    return;
  }
  stageCard.hidden = false;
  $("streamStatus").textContent = `执行 ${workers.length} · 等待 ${pending.length}`;
  const nowSec = Date.now() / 1000;
  const pills = [];
  for (const w of workers) {
    const elapsed = w.started_at
      ? Math.max(0, nowSec - w.started_at).toFixed(1)
      : (w.elapsed_sec ?? 0);
    const parts = [
      w.chat_name || w.chat_key,
      stageNames[w.stage] || w.stage,
      w.detail || "",
      w.model ? `[${w.model}]` : "",
      `${elapsed}s`,
    ].filter(Boolean);
    const tone = w.stage === "queued" ? "warn" : "good";
    const label = parts.join(" · ") + (w.trigger_text ? ` — ${w.trigger_text}` : "");
    pills.push(node("span", label, "tag " + tone));
  }
  for (const p of pending) {
    pills.push(node("span", `${p.chat_name} · 等待触发 (${p.remaining_sec}s) ${p.preview || ""}`, "tag warn"));
  }
  $("liveWorkers").replaceChildren(...pills);
  if (!s.liveTickTimer) {
    s.liveTickTimer = setInterval(() => {
      if (!current(s) || s.tab !== "monitor") {
        clearInterval(s.liveTickTimer);
        s.liveTickTimer = null;
        return;
      }
      renderLiveWorkers(s);
    }, 500);
  }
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

  renderLiveWorkers(s);
}

function eventRow(s, ev) {
  const hasGraph = ev.trace_id && ["sent", "silent", "observe", "skip", "error"].includes(ev.kind);
  const expandable = hasGraph || Object.keys(ev.detail || {}).length > 0;
  const row = node(expandable ? "details" : "div", null, "event-row");
  row.dataset.eventId = ev.id;
  const head = node(expandable ? "summary" : "div", null, "event-head");
  const failure = ev.kind === "silent" && selectionFailure(ev.detail);
  const [label, tone] = failure ? ["选句失败", "err"] : eventBadges[ev.kind] || [ev.kind, ""];
  const text = node("div", null, "event-text");
  const room = ev.chat_name || ev.chat_key;
  const sent = ev.kind === "sent";
  const reason = (ev.kind === "skip" || ev.kind === "silent") && ev.detail?.reason;
  const partial = sent && ev.detail?.partial;
  const context = [room, failure || reasonLabel(reason), ev.kind === "skip" && ev.detail?.partial && "已发送部分消息"].filter(Boolean);
  if (context.length) text.append(node("small", context.join(" · ")));
  const lines = sent && ev.detail?.bubbles;
  text.append(node("div", lines?.length ? lines.join(" / ") : ev.summary));
  head.append(node("time", timeShort(ev.created_at)),
    node("span", partial ? "部分发送" : label, "tag " + (partial ? "warn" : tone)), text);
  row.append(head);
  if (hasGraph) {
    row.classList.add("outgoing");
    head.append(node("span", "决策图", "expand-label"));
    const panel = node("div", null, "event-graph");
    row.append(panel);
    async function load() {
      panel.textContent = "正在读取决策图…";
      try {
        const { trace } = await botApi(s, "/traces/" + encodeURIComponent(ev.trace_id));
        if (current(s)) panel.replaceChildren(renderGraph(trace));
      } catch (e) {
        if (current(s)) panel.replaceChildren(node("small", e.message), button("重试", load, "thin"));
      }
    }
    row.ontoggle = () => {
      if (row.open && !panel.hasChildNodes()) load();
    };
  } else if (expandable) {
    row.append(node("pre", JSON.stringify(ev.detail, null, 2)));
  }
  return row;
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
  const box = $("eventList");
  if (!data.events?.length) {
    const empty = node("div", null, "empty");
    empty.append(node("strong", "暂无匹配事件"), node("span", "等待新事件或调整筛选条件。"));
    box.replaceChildren(empty);
    return;
  }
  // Keep existing nodes mounted so live updates preserve focus and expanded diagrams.
  const ids = new Set(data.events.map(ev => String(ev.id)));
  for (const row of [...box.children]) if (!ids.has(row.dataset.eventId)) row.remove();
  let cursor = box.firstElementChild;
  for (const ev of data.events) {
    if (cursor?.dataset.eventId === String(ev.id)) cursor = cursor.nextElementSibling;
    else box.insertBefore(eventRow(s, ev), cursor);
  }
}

function applyMetrics(s, data) {
  paintMetrics(s, data.metrics, data.runtime);
  paintPolicyStatus(s, data.policy_status);
}

function updateMetrics(s) {
  const ticket = s.metricLoadSeq = (s.metricLoadSeq || 0) + 1;
  botApi(s, "/metrics").then(data => {
    if (current(s) && ticket === s.metricLoadSeq) applyMetrics(s, data);
  }).catch(() => {});
}

export async function refreshMonitorAll(s) {
  if (!current(s)) return;
  const mTicket = (s.metricLoadSeq = (s.metricLoadSeq || 0) + 1);
  s.streamPendingSince = 0;
  try {
    const [m] = await Promise.all([
      botApi(s, "/metrics"),
      loadEvents(s),
    ]);
    if (current(s) && mTicket === s.metricLoadSeq) applyMetrics(s, m);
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
  $("eventStreamHint").textContent = "正在连接实时事件流…";

  try {
    const headers = { Accept: "text/event-stream" };
    const tok = sessionStorage.getItem(tokenKey);
    if (tok) headers["X-Admin-Token"] = tok;
    const res = await fetch(`/api/${s.path}/stream`, {
      headers,
      signal: ctrl.signal,
      cache: "no-store",
    });
    if (!res.ok || ctrl.signal.aborted) throw Error("HTTP " + res.status);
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
          paintMetrics(s, payload.metrics, payload.runtime);
          s.streamDisconnectedOnce = false;
          s.streamRetryMs = 1500;
          if (payload.type === "heartbeat") updateMetrics(s);
        } else if (payload.type === "stage") {
          const entry = payload.data;
          if (entry && entry.trace_id) {
            if (!s.runtime) s.runtime = { active_workers: [], pending_rooms: [] };
            const list = Array.isArray(s.runtime.active_workers) ? [...s.runtime.active_workers] : [];
            const idx = list.findIndex((w) => w.trace_id === entry.trace_id);
            if (idx >= 0) list[idx] = { ...list[idx], ...entry };
            else list.push(entry);
            s.runtime = { ...s.runtime, active_workers: list };
            renderLiveWorkers(s);
          } else {
            updateMetrics(s);
          }
        } else if (payload.type === "stage_clear") {
          const tid = payload.data?.trace_id;
          if (tid && s.runtime && Array.isArray(s.runtime.active_workers)) {
            s.runtime = {
              ...s.runtime,
              active_workers: s.runtime.active_workers.filter((w) => w.trace_id !== tid),
            };
            renderLiveWorkers(s);
          }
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
        $("eventStreamHint").textContent = `连接断开，${Math.round(waitMs / 100) / 10}s 后重连…`;
        s.streamRetryTimer = setTimeout(() => startMonitorStream(s), waitMs);
      }
    }
  }
}

export function initMonitor(s) {
  $("refreshMonitor").onclick = () => refreshMonitorAll(s);
  $("monitorChat").onchange = () => {
    paintChatFilter(s);
    refreshMonitorAll(s);
  };
  $("resetFilters").onclick = () => {
    clearTimeout(s.searchTimer);
    for (const id of ["monitorChat", "eventKind", "eventSearch"]) $(id).value = "";
    $("monitorChat").onchange();
  };
  $("eventKind").onchange = () => run(s, null, null, () => loadEvents(s));
  $("eventSearch").oninput = () => {
    clearTimeout(s.searchTimer);
    s.searchTimer = setTimeout(() => $("eventKind").onchange(), 240);
  };
  $("autoStream").onchange = () => {
    if ($("autoStream").checked) startMonitorStream(s);
    else {
      stopMonitorStream(s);
      $("eventStreamHint").textContent = "实时推送已暂停";
    }
  };
  $("clearObs").onclick = () => run(s, $("clearObs"), null, async () => {
    if (!confirm("清空当前角色所有会话的事件和决策记录？筛选范围不影响清空操作，遥测计数将保留。")) return;
    await botApi(s, "/observability/clear", {});
    toast("追踪记录已清空");
    await refreshMonitorAll(s);
  });
}
