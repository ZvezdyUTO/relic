import { botApi, current, tokenKey } from "../api.js";
import { $, format, node, timeShort, toast } from "../dom.js";
import { renderTraceCard } from "../trace_view.js";

const stageNames = {
  vision: "识图中",
  planning: "Stage 1 规划中",
  recalling: "Stage 2 五路召回中",
  selecting: "Stage 3 选句审稿中",
  sending: "Stage 4 发送中",
};

const eventBadges = {
  received: ["收到消息", ""],
  sent: ["已发送", "good"],
  observe: ["观察试跑", "purple"],
  silent: ["静默", ""],
  collect: ["自动收录", "good"],
  config: ["配置", "warn"],
  error: ["异常", "err"],
};

function paintMetrics(s, metrics, runtime) {
  if (metrics) s.metrics = metrics;
  if (runtime) s.runtime = runtime;
  const day = s.metrics?.last_24h || {};
  const lat = s.metrics?.latency || {};
  const workers = s.runtime?.active_workers || [];
  const pending = s.runtime?.pending_rooms || [];

  const cards = [
    ["24h 收到消息", format(day.received || 0)],
    ["被 @ / 引用", format(day.direct || 0)],
    ["实际发出回复", format(day.sent || 0)],
    ["观察试跑 / 静默", `${format(day.dry_run || 0)} / ${format(day.silent || 0)}`],
    ["自动收录原话", format(day.auto_collect || 0)],
    ["Critic 删句 / 拦截", `${format(day.critic_revise || 0)} / ${format(day.critic_reject || 0)}`],
    ["平均 / P95 耗时", lat.samples ? `${lat.avg_ms} / ${lat.p95_ms} ms` : "—"],
  ];

  $("metricsGrid").replaceChildren(...cards.map(([label, val]) => {
    const item = node("div", null, "stat");
    item.append(node("small", label), node("b", val));
    return item;
  }));

  const stageCard = $("liveStageCard");
  if (!workers.length && !pending.length) {
    stageCard.hidden = true;
  } else {
    stageCard.hidden = false;
    const pills = [];
    for (const w of workers) {
      pills.push(node("span", `${w.chat_name} · ${stageNames[w.stage] || w.stage} (${w.elapsed_sec}s)`, "tag good"));
    }
    for (const p of pending) {
      pills.push(node("span", `${p.chat_name} · 等待触发 (${p.remaining_sec}s)`, "tag warn"));
    }
    $("liveWorkers").replaceChildren(...pills);
  }
}

export async function loadTraces(s) {
  if (!current(s)) return;
  const ticket = (s.traceLoadSeq = (s.traceLoadSeq || 0) + 1);
  const outcome = $("traceOutcome").value;
  const qs = new URLSearchParams({ limit: "50" });
  if (outcome) qs.set("outcome", outcome);
  const data = await botApi(s, "/traces?" + qs.toString());
  if (!current(s) || ticket !== s.traceLoadSeq) return;
  const openIds = new Set(
    Array.from(document.querySelectorAll("#traceList details[open]")).map((el) => el.dataset.traceId)
  );
  const box = $("traceList");
  box.replaceChildren();
  if (!data.traces?.length) {
    const empty = node("div", null, "empty");
    empty.append(node("strong", "暂无模型决策 Trace"), node("span", "当白名单群触发回复、开启观察试跑或在试聊沙盒测试后，每轮完整决策都会记录在此。"));
    box.append(empty);
    return;
  }
  for (const tr of data.traces) {
    box.append(renderTraceCard(tr, {
      autoOpen: openIds.has(tr.trace_id),
      loadDetail: async (tid) => (await botApi(s, "/traces/" + encodeURIComponent(tid))).trace,
    }));
  }
}

export async function loadEvents(s) {
  if (!current(s)) return;
  const ticket = (s.eventLoadSeq = (s.eventLoadSeq || 0) + 1);
  const kind = $("eventKind").value;
  const q = $("eventSearch").value.trim();
  const qs = new URLSearchParams({ limit: "150" });
  if (kind) qs.set("kind", kind);
  if (q) qs.set("q", q);
  const data = await botApi(s, "/events?" + qs.toString());
  if (!current(s) || ticket !== s.eventLoadSeq) return;
  const box = $("eventList");
  box.replaceChildren();
  if (!data.events?.length) {
    const empty = node("div", null, "empty");
    empty.append(node("strong", "暂无收到消息或事件记录"), node("span", "仅记录已启用白名单会话的消息与系统动作。"));
    box.append(empty);
    return;
  }
  for (const ev of data.events) {
    const row = node("div", null, "event-row");
    const [lbl, tone] = eventBadges[ev.kind] || [ev.kind, ""];
    const body = node("div");
    const prefix = ev.chat_name || ev.chat_key;
    if (prefix) body.append(node("small", `${prefix}${ev.detail?.disposition ? " · " + ev.detail.disposition : ""}`));
    body.append(node("div", ev.summary));
    if (ev.detail && Object.keys(ev.detail).length) {
      const det = node("details");
      det.append(node("summary", "详情"), node("pre", JSON.stringify(ev.detail, null, 2)));
      body.append(det);
    }
    row.append(node("time", timeShort(ev.created_at)), node("span", lbl, "tag " + tone), body);
    box.append(row);
  }
}

export async function refreshMonitorAll(s) {
  if (!current(s)) return;
  const mTicket = (s.metricLoadSeq = (s.metricLoadSeq || 0) + 1);
  s.streamPendingSince = 0;
  try {
    const [m] = await Promise.all([
      botApi(s, "/metrics"),
      loadTraces(s),
      loadEvents(s),
    ]);
    if (current(s) && mTicket === s.metricLoadSeq) paintMetrics(s, m.metrics, m.runtime);
  } catch (e) {
    if (current(s)) $("eventStreamHint").textContent = "刷新监控失败 · " + e.message;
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
        } else if (payload.type === "stage") {
          const mTicket = (s.metricLoadSeq = (s.metricLoadSeq || 0) + 1);
          botApi(s, "/metrics").then((m) => {
            if (current(s) && mTicket === s.metricLoadSeq) paintMetrics(s, m.metrics, m.runtime);
          }).catch(() => {});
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
  $("refreshTraces").onclick = () => refreshMonitorAll(s);
  $("traceOutcome").onchange = () => loadTraces(s);
  $("eventKind").onchange = () => loadEvents(s);
  $("eventSearch").oninput = () => {
    clearTimeout(s.searchTimer);
    s.searchTimer = setTimeout(() => loadEvents(s), 240);
  };
  $("autoStream").onchange = () => {
    if ($("autoStream").checked) startMonitorStream(s);
    else {
      stopMonitorStream(s);
      $("eventStreamHint").textContent = "实时推送已暂停";
    }
  };
  $("clearObs").onclick = async () => {
    if (!confirm("清空当前角色的事件日志与决策 Trace 历史记录？")) return;
    await botApi(s, "/observability/clear", {});
    toast("追踪记录已清空");
    refreshMonitorAll(s);
  };
}
