import { current, request, run, tokenKey } from "../api.js";
import { $, dot, feedback, toast } from "../dom.js";
import { backendList, backendOf, catalog, defaults, local, nameOf, primary, processOf, slots, withDefaults } from "./harness-routing.js";
import { confirmSwitch, options, renderActivity, renderBoard } from "./harness-board.js";
import { initEditor } from "./harness-editor.js";
import { fetchEfforts } from "./harness-efforts.js";

export function stopModelStream(s) {
  clearTimeout(s?.modelRetry);
  s?.modelAbort?.abort();
  if (s) s.modelAbort = null;
}

export async function startModelStream(s) {
  if (!current(s) || s.view !== "api" || document.hidden || s.modelAbort) return;
  clearTimeout(s.modelRetry);
  const ctrl = s.modelAbort = new AbortController();
  const headers = { Accept: "text/event-stream" };
  const token = sessionStorage.getItem(tokenKey);
  if (token) headers["X-Admin-Token"] = token;
  try {
    const response = await fetch("/api/models/stream", { headers, signal: ctrl.signal, cache: "no-store", redirect: "error" });
    if (!response.ok) throw Error("HTTP " + response.status);
    const reader = response.body.getReader(), decoder = new TextDecoder();
    let buf = "";
    while (!ctrl.signal.aborted && current(s)) {
      const { value, done } = await reader.read();
      if (done || ctrl.signal.aborted) break;
      buf += decoder.decode(value, { stream: true });
      const lines = buf.split("\n");
      buf = lines.pop();
      for (const line of lines) {
        if (!line.startsWith("data:")) continue;
        const ev = JSON.parse(line.slice(5));
        if (ev.type === "snapshot") {
          if (!s.models || s.retryMs) refreshHarness(s);
          s.retryMs = 1500;
          $("modelStream").replaceChildren(dot("good"), "实时监控");
        }
        liveEvent(s, ev);
      }
    }
  } catch {
    // Reconnect with the same authenticated fetch transport as the per-bot monitor.
  } finally {
    if (current(s) && s.modelAbort === ctrl && !document.hidden) {
      s.modelAbort = null;
      $("modelStream").replaceChildren(dot("warn"), "重连中");
      s.modelRetry = setTimeout(() => startModelStream(s), s.retryMs || 1500);
      s.retryMs = Math.min(30000, (s.retryMs || 1500) * 1.8);
    }
  }
}

function paintProcess(s) {
  const state = s.models, backend = primary(state), process = processOf(state, backend);
  const status = process?.status || "offline";
  const labels = { connected: "已连接", starting: "启动中", degraded: "连接异常", offline: "待启动" };
  $("dt-status").textContent = process ? "● " + (labels[status] || status) : "";
  $("dt-status").className = status === "connected" ? "hb-online" : status === "degraded" ? "hb-error" : "";
  $("dt-start").hidden = !process || status === "starting" || status === "connected";
  $("dt-test").hidden = !process;
  const elapsed = Math.max(0, Math.floor((Date.now() / 1000 - process?.started_at) / 60));
  const since = elapsed >= 60 ? Math.floor(elapsed / 60) + " 小时 " + elapsed % 60 + " 分钟" : elapsed + " 分钟";
  $("dt-info").textContent = process?.pid ? "PID " + process.pid + " · 已运行 " + since
    : process?.last_error || (process ? "首次请求时启动" : "请选择可用的 Harness");
}

function paintDefaults(s) {
  const state = s.models, backend = primary(state);
  const setup = !state.config.harnesses.length;
  const cat = setup ? s.setupProbe?.catalog || {} : catalog(state, backend);
  const values = setup ? {} : defaults(state, backend);
  const version = ++s.choicesVersion;
  for (const key of ["gate", "reply"]) {
    const m = $("dt-" + key + "-m"), e = $("dt-" + key + "-e");
    const model = values[key] || "", effort = values[key + "_effort"] || "";
    const defaultModel = cat.models?.find(item => item.id === cat.defaults?.model);
    const label = defaultModel?.name || defaultModel?.id || cat.defaults?.model;
    options(m, cat.models || [], model, label ? "默认 · " + label : "默认模型");
    m.disabled = (!setup && !backend.startsWith("acp:")) || (!cat.models?.length && !model);
    function paintEffort(value) {
      const target = m.value || cat.defaults?.model;
      function fill(list) {
        options(e, list, value, "默认");
        e.disabled = (!setup && !backend.startsWith("acp:")) || (!list.length && !value);
      }
      const cached = target && Object.hasOwn(cat.efforts_by_model || {}, target);
      fill(cached ? cat.efforts_by_model[target] : cat.efforts || []);
      if (!cached && !setup && target && cat.models?.length && processOf(state, backend)?.status === "connected") {
        e.disabled = true;
        fetchEfforts(s, backend.slice(4), target).then(list => {
          if (current(s) && version === s.choicesVersion) fill(list);
        }).catch(err => {
          if (current(s) && version === s.choicesVersion) { fill(cat.efforts || []); toast(err.message); }
        });
      }
    }
    paintEffort(effort);
    m.onchange = e.onchange = async event => {
      if (setup) {
        if (event.target === m) paintEffort("");
        return;
      }
      if (!backend.startsWith("acp:")) return;
      const changed = event.target === m ? { [key]: m.value, [key + "_effort"]: "" } : { [key + "_effort"]: e.value };
      m.value = model;
      e.value = effort;
      const config = withDefaults(state, backend, { ...values, ...changed });
      const other = key === "gate" ? "reply" : "gate";
      const old = state.config.routing[slots[other]];
      if (old.backend !== backend) config.routing[slots[other]] = old;
      const from = state.config.routing[slots[key]].backend;
      if (from && from !== backend) {
        const followers = state.rooms.filter(r => !local(r));
        if (!await confirmSwitch(s, from, backend, followers, { global: true, preview: { ...state, config } })) return;
      }
      if (s.models === state) s.saveModels(config);
    };
  }
}

function paint(s) {
  const state = s.models, backend = primary(state);
  const setup = !state.config.harnesses.length, editing = !$("dt-editor").hidden;
  const controls = $("rd-tools");
  controls.hidden = false;
  $("dt-setup").hidden = $("dt-launch").hidden = !setup;
  $("dt-main").hidden = $("dt-new").hidden = setup || editing;
  $("dt-models").hidden = editing;
  $("dt-scope").hidden = $("dt-news").hidden = setup;
  const followers = state.rooms.filter(r => !local(r));
  $("dt-scope").textContent = followers.length + " 群跟随";
  $("dt-news").textContent = "选择即生效";
  $("rg-roles").hidden = $("rg-cards").hidden = setup;
  if (setup) {
    if (!s.firstSetup) s.initSetup();
    s.tiles = [];
    $("rg-cards").replaceChildren();
    $("rg-roles").replaceChildren();
    $("hb-counts").textContent = state.rooms.length + " 个群聊等待接入";
  } else {
    renderBoard(s, (room, override) => changeRoom(s, room, override));
    const active = $("dt-active");
    const list = backendList(state);
    if (!list.some(h => h.id === backend)) list.unshift({ id: backend, name: nameOf(state, backend) });
    options(active, list, backend);
    active.onchange = async () => {
      const next = active.value;
      active.value = backend;
      if (next === backend || !await confirmSwitch(s, backend, next, followers, { global: true })) return;
      if (!current(s) || state !== s.models) return;
      if (await s.saveModels(withDefaults(state, next, defaults(state, next))) && !catalog(s.models, next).models?.length) {
        await s.connectHarness(next.slice(4));
      }
    };
    paintProcess(s);
  }
  s.firstSetup = setup;
  if (!setup || !s.setupProbe) paintDefaults(s);
}

async function changeRoom(s, room, override) {
  const state = s.models;
  const from = backendOf(state, room), to = override.model_backend || primary(state);
  if (!await confirmSwitch(s, from, to, [room], { reset: !override.model_backend })) return;
  if (!current(s) || state !== s.models || s.harnessBusy) return;
  const body = { bot_id: room.bot_id, chat_key: room.chat_key, rev: room.rev, config_rev: state.config.rev, override };
  if (await persist(s, "models/room", body, "routeMsg") && to.startsWith("acp:") && !catalog(s.models, to).models?.length) {
    await s.connectHarness(to.slice(4));
  }
}

async function persist(s, path, body, output) {
  if (!current(s) || s.harnessBusy) return false;
  s.modelSeq++;
  s.harnessBusy = true;
  $("shared").inert = true;
  feedback(output);
  try {
    s.models = await request(path, { body, scope: s });
    s.onConfig(s.models.api);
    paint(s);
    $("dt-news").textContent = "已生效";
    return true;
  } catch (error) {
    if (error.status === 409 && current(s)) {
      try {
        s.models = await request("models/state", { scope: s });
        paint(s);
        error.message = "已同步最新模型设置，请核对后重新操作。";
      } catch (syncError) {
        error = syncError;
      }
    }
    if (current(s)) { feedback(output, error.message, "err"); toast(error.message); }
    return false;
  } finally {
    s.harnessBusy = false;
    if (current(s)) $("shared").inert = false;
  }
}

export async function refreshHarness(s, manual = false) {
  if (!current(s) || s.harnessBusy) return;
  const seq = ++s.modelSeq;
  try {
    const state = await request("models/state", { scope: s });
    if (seq !== s.modelSeq) return;
    s.models = state;
    paint(s);
    feedback("routeMsg");
    if (manual) toast("会话和模型状态已刷新");
  } catch (err) {
    if (current(s)) feedback("routeMsg", "刷新失败 · " + err.message, "err");
  }
}

function liveEvent(s, ev) {
  if (!s.models || s.harnessBusy) return;
  const runtime = s.models.runtime;
  const stamp = () => JSON.stringify(s.models.runtime.harnesses.map(h => [h.id, h.catalog?.models, h.catalog?.defaults]));
  const before = stamp();
  if (ev.runtime) s.models.runtime = ev.runtime;
  else if (ev.type === "session" || ev.type === "session_closed") {
    const rows = runtime.active_sessions;
    const idx = rows.findIndex(w => w.session_key === ev.session_key && w.harness_id === ev.harness_id);
    if (ev.type === "session_closed") {
      if (idx >= 0) rows.splice(idx, 1);
    } else if (idx >= 0) rows[idx] = ev;
    else rows.push(ev);
  } else if (ev.type === "harness") {
    const h = processOf(s.models, "acp:" + ev.id);
    if (h) Object.assign(h, ev);
  } else if (ev.type === "config") return refreshHarness(s);
  if (s.firstSetup) return;
  if (before !== stamp()) paint(s);
  else {
    paintProcess(s);
    renderActivity(s);
  }
}

export function initModels(s, onConfig) {
  s.modelSeq = s.choicesVersion = 0;
  s.onConfig = onConfig;
  s.tiles = [];
  $("dt-editor").hidden = $("rd-tools").hidden = true;
  $("shared").inert = false;
  $("hb-api").open = false;
  for (const id of ["rg-roles", "rg-cards", "hb-counts"]) $(id).replaceChildren();
  for (const id of ["routeMsg", "dt-result", "dt-report", "dt-first-report"]) feedback(id);
  $("modelStream").replaceChildren(dot(), "正在连接…");
  $("modelStream").onclick = () => refreshHarness(s, true);
  s.saveModels = (config, output = "dt-result") => persist(s, "harness", { ...config, source: "panel" }, output);
  s.connectHarness = id => run(s, $("dt-main"), "dt-result", async () => {
    feedback("dt-result", "正在连接 Harness…");
    const path = "models/harnesses/" + encodeURIComponent(id) + "/refresh";
    const { runtime, harness } = await request(path, { scope: s, body: {} });
    s.models.runtime = runtime;
    paint(s);
    feedback("dt-result", "已连接 " + (harness.name || id) + " · 发现 " + (harness.catalog.models?.length || 0) + " 个模型。", "good");
  });
  $("dt-start").onclick = () => s.connectHarness(primary(s.models).slice(4));
  initEditor(s, { paint: () => paint(s), paintDefaults: () => paintDefaults(s), save: s.saveModels, connect: s.connectHarness });
  refreshHarness(s).then(() => { if (current(s)) startModelStream(s); });
}
