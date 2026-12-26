import { current, request, run, tokenKey } from "../api.js";
import { $, badge, button, dot, feedback, formData, node, onSubmit, toast, toggle } from "../dom.js";

const stages = [
  ["primary", "主力", "优先从全量语料中挑选原话。"],
  ["fast", "快速", "缩短等待时间，快速重试选句。"],
  ["backup", "备用", "主力与快速模型均不可用时，尝试备用模型。"],
  ["relay", "中继", "按配置顺序尝试中继模型，候选仍需通过原话核对。"],
  ["local_match", "本地匹配", "直连请求没有可用模型候选时，从角色语料中匹配原话。"],
  ["random", "随机原句", "仅用于直连请求。本地匹配失败时，从非空语料库中抽取原句。"],
];
const slots = [...stages.slice(0, 4), ["proactive_gate", "插话门控"], ["vision", "识图"]];
const templates = [
  ["Antigravity (agy)", "agy", "agy", "acp --sandbox"],
  ["Claude Code ACP", "claude", "npx", "-y @agentclientprotocol/claude-agent-acp"],
  ["Codex ACP", "codex", "npx", "-y @agentclientprotocol/codex-acp"],
  ["Gemini CLI", "gemini", "gemini", "--experimental-acp"],
  ["自定义 ACP", "", "", ""],
];
const apiEfforts = ["none", "low", "medium", "high"].map(id => ({ id, name: id }));
const duration = sec => sec >= 3600 ? Math.floor(sec / 3600) + "h " + Math.floor(sec % 3600 / 60) + "m"
  : sec >= 60 ? Math.floor(sec / 60) + "m" : Math.max(0, Math.floor(sec)) + "s";
const post = (s, path, body = {}) => request(path, { scope: s, body });
const harness = (s, id) => s.models.runtime.harnesses.find(h => h.id === id);
const entries = s => (s.draftConfig || s.models.config).harnesses;
function catalog(s, id) {
  const item = entries(s).find(h => h.id === id);
  return s.probes?.get(id)?.catalog || (item && isSaved(s, item) && harness(s, id)?.catalog) || {};
}
const titleCase = text => text ? text[0].toUpperCase() + text.slice(1) : "";
const effortName = (cat, model, effort) => {
  const list = Object.hasOwn(cat.efforts_by_model || {}, model) ? cat.efforts_by_model[model] : cat.efforts || [];
  const name = list.find(e => e.id === effort)?.name;
  return name && name !== effort ? name : titleCase(effort);
};
function describe(s, target) {
  const id = target.harness_id || (target.kind === "acp" ? target.backend.slice(4) : "");
  const h = harness(s, id);
  const cat = h?.catalog || {};
  const model = target.model || cat.defaults?.model;
  const effort = target.effort || cat.defaults?.effort;
  return {
    backend: id ? "ACP · " + (h?.name || id) : "API",
    model: cat.models?.find(m => m.id === model)?.name || model || "默认模型",
    effort: effortName(cat, model, effort),
  };
}

function paintChain(s) {
  const { tiers, bot_count } = s.models.runtime;
  $("routeTime").textContent = bot_count + " 个运行角色";
  $("resetQuota").disabled = !tiers.some(t => t.circuit_open);
  const chain = $("tierChain");
  stages.forEach(([id, title, help], index) => {
    const routes = tiers.filter(t => t.tier === id);
    const local = index >= 4;
    const active = local || !!routes.length;
    const tripped = routes.filter(t => t.circuit_open);
    let card = chain.children[index]?.firstElementChild;
    if (!card) {
      const item = node("li");
      card = button("", () => { s.stage = s.stage === id ? null : id; paintChain(s); });
      card.setAttribute("aria-controls", "routeDetail");
      item.append(card);
      chain.append(item);
    }
    card.className = "route-step" + (active ? "" : " skip") + (tripped.length ? " tripped" : "");
    card.setAttribute("aria-pressed", String(s.stage === id));
    const head = node("span", null, "route-id");
    head.append(node("span", String(index + 1).padStart(2, "0")), title);
    const labels = routes.map(t => describe(s, t));
    const source = local ? "LOCAL" : labels.map(t => t.backend).join(" / ") || "未配置";
    const model = local ? title : labels.map(t => t.model).join(" → ") || "自动跳过";
    const status = node("span", null, "route-status");
    const minutes = Math.ceil(Math.max(...tripped.map(t => t.circuit_remaining_sec)) / 60);
    status.append(dot(tripped.length ? "warn" : active ? "good" : ""),
      tripped.length ? "熔断中 " + Math.max(1, minutes) + "m" : active ? "就绪" : "跳过");
    const meta = node("span", null, "route-meta");
    meta.append(node("span", source, "route-kind"));
    if (labels[0]?.effort) meta.append(node("span", labels[0].effort, "tag purple"));
    card.replaceChildren(head, node("strong", model), meta, status);
    card.title = [title, id, model, source, help].join(" · ");
    if (s.stage === id) {
      const lines = [node("span", title + " · " + help)];
      if (!active) lines.push(node("span", "当前未配置，自动跳过。"));
      for (const r of routes) {
        const line = node("div", null, "actions");
        line.append(node("span", [describe(s, r).backend, r.model || "默认模型", r.effort, "额度池 " + r.pool,
          "超时 " + r.timeout + "s", r.circuit_reason].filter(Boolean).join(" · "), "num"));
        if (r.circuit_open) line.append(button("解除此池熔断", () => resetQuota(s, r.pool), "thin"));
        lines.push(line);
      }
      $("routeDetail").replaceChildren(...lines);
    }
  });
  if (!s.stage) $("routeDetail").textContent = "点击层级查看详情。直连请求按顺序降级，主动插话在模型均不可用时保持静默。";
}

function paintWorkers(s) {
  const sessions = s.models.runtime.active_sessions;
  $("workerCount").textContent = sessions.length;
  $("recycleWorkers").disabled = !sessions.length;
  const rows = sessions.map(w => {
    const row = node("tr");
    const info = describe(s, w);
    const who = node("td", w.bot_name || w.bot_id);
    who.append(node("small", w.chat_key || w.session_key, "num"));
    const model = node("td", info.model);
    if (info.effort) model.append(node("small", info.effort));
    const turns = node("td", w.turns + "/" + w.max_turns);
    if (w.resumed) turns.append(node("small", "已接续", "mint"));
    const age = node("td", w.last_latency_ms ? w.last_latency_ms + " ms" : "—");
    if (w.state === "idle") age.append(node("small", "空闲 " + duration(Date.now() / 1000 - w.last_used)));
    const status = node("td");
    const label = { idle: w.alive ? "空闲" : "离线", loading: "准备中", thinking: "深度思考中…",
      generating: w.detail?.replace("正在生成回复", "生成中") || "生成中…", cancelling: "取消中" }[w.state];
    status.append(node("span", label, "tag " + (w.state === "idle" ? "" : w.state === "cancelling" ? "warn" : "good")));
    const actions = node("td");
    const task = (label, operation) => button(label, e => run(s, e.currentTarget, "routeMsg", async () => {
      if (operation === "close" && !confirm("回收此会话？下次推理会重新加载语料。")) return;
      const { ok } = await post(s, "models/sessions/" + operation, { session_key: w.session_key, harness_id: w.harness_id });
      feedback("routeMsg", ok ? (operation === "close" ? "会话已回收。" : "已请求中断。") : "会话状态已变化，请检查最新状态。");
      await refreshHarness(s);
    }), operation === "close" ? "danger" : "thin");
    const cancel = task("中断", "cancel");
    cancel.disabled = !["thinking", "generating"].includes(w.state);
    actions.append(cancel, task("回收", "close"));
    row.append(who, node("td", harness(s, w.harness_id)?.name || w.harness_id), model, turns, age, status, actions);
    return row;
  });
  if (!rows.length) {
    const row = node("tr");
    const empty = node("td", "暂无常驻会话。使用常驻 Harness 推理后，会话将在这里显示。", "empty");
    empty.colSpan = 7;
    row.append(empty);
    rows.push(row);
  }
  $("workerRows").replaceChildren(...rows);
}

function resetQuota(s, pool = "") {
  return run(s, $("resetQuota"), "routeMsg", async () => {
    const { runtime } = await post(s, "models/quota/reset", { pool });
    paintRuntime(s, runtime);
    feedback("routeMsg", pool ? "已解除额度池 " + pool + " 的熔断。" : "已解除全部熔断。", "good");
  });
}

function select(options, value, placeholder) {
  const el = node("select");
  el.add(new Option(placeholder, ""));
  for (const opt of options) el.add(new Option(opt.name || opt.id, opt.id));
  if (value && !options.some(o => o.id === value)) el.add(new Option(value + " · 已存", value));
  el.value = value || "";
  return el;
}

function field(label, control) {
  const wrap = node("label", label, "field");
  wrap.append(control);
  return wrap;
}

function isSaved(s, item) {
  const saved = s.models.config.harnesses.find(h => h.id === item.id);
  return saved?.enabled && saved.command === item.command && saved.args === item.args;
}

async function probe(s, item) {
  const result = await post(s, "harness/test", item);
  if (!result.ok) throw Error("探测失败 · " + result.error);
  return result;
}

async function refreshCatalog(s, item) {
  if (isSaved(s, item)) {
    const { runtime } = await post(s, "models/harnesses/" + encodeURIComponent(item.id) + "/refresh");
    s.models.runtime = runtime;
    s.probes?.delete(item.id);
  } else {
    s.probes.set(item.id, await probe(s, item));
  }
  if (s.view === "api") paintRuntime(s, s.models.runtime);
}

function loadEfforts(s, id, model) {
  s.effortRequests ||= new Map();
  const key = JSON.stringify([id, model]);
  if (!s.effortRequests.has(key)) {
    const path = "models/harnesses/" + encodeURIComponent(id) + "/efforts";
    s.effortRequests.set(key, post(s, path, { model_id: model }).then(({ efforts }) => {
      const cat = catalog(s, id);
      cat.efforts_by_model = { ...cat.efforts_by_model, [model]: efforts };
      return efforts;
    }).finally(() => s.effortRequests.delete(key)));
  }
  return s.effortRequests.get(key);
}

// The same three controls edit a routing slot or a per-room override.
function modelPicker(s, slot, changed, room = false) {
  const wrap = node("div", null, "model-picker");
  const backends = entries(s).map(h => ({ id: "acp:" + h.id, name: "ACP · " + (h.name || h.id) + (h.enabled ? "" : "（停用）") }));
  backends.push({ id: "openai", name: "OpenAI 兼容 API" });
  const backend = select(backends, slot.backend, room ? "继承全局默认" : "不启用");
  const backendField = field("后端", backend);
  backend.onchange = () => {
    Object.assign(slot, { backend: backend.value, model: "", effort: "" });
    changed(slot);
    controls();
  };
  function controls() {
    const api = slot.backend === "openai";
    const id = slot.backend.startsWith("acp:") ? slot.backend.slice(4) : "";
    const item = entries(s).find(h => h.id === id);
    const cat = catalog(s, id);
    const model = api ? node("input") : select((cat.models || []).map(m => ({
      id: m.id, name: m.name && m.name !== m.id ? m.name + " (" + m.id + ")" : m.id,
    })), slot.model, !slot.backend ? "—" : cat.models?.length ? "默认模型" : "请刷新目录以加载模型");
    if (api) {
      Object.assign(model, { value: slot.model, maxLength: 160, placeholder: "默认对话模型" });
      model.setAttribute("list", "apiModels");
      const update = () => { slot.model = model.value.trim(); changed(slot); };
      if (room) {
        model.onchange = update;
        model.onkeydown = event => {
          if (event.key === "Enter" && !event.isComposing) model.blur();
        };
      } else model.oninput = update;
    } else {
      model.disabled = !slot.backend;
      model.onchange = () => {
        slot.model = model.value;
        slot.effort = "";
        changed(slot);
        paintEffort();
      };
    }
    const modelField = field("模型", model);
    const detail = node("div", null, "model-control");
    detail.append(modelField);
    if (item?.enabled && !cat.models?.length) {
      const refresh = button("刷新目录", () => run(s, refresh, null, async () => {
        await refreshCatalog(s, item);
        if (wrap.isConnected) controls();
      }), "thin");
      detail.append(refresh);
    }
    const effortField = node("label", null, "field");
    wrap.replaceChildren(backendField, detail, effortField);
    function paintEffort() {
      const modelId = slot.model || cat.defaults?.model || "";
      const cached = Object.hasOwn(cat.efforts_by_model || {}, modelId) ? cat.efforts_by_model[modelId] : null;
      const choices = api ? apiEfforts : cached || cat.efforts || [];
      const effort = select(choices, slot.effort, "默认");
      effort.disabled = !slot.backend || (!api && !choices.length && !slot.effort);
      effort.onchange = () => { slot.effort = effort.value; changed(slot); };
      effortField.replaceChildren("推理强度", effort);
      if (item?.enabled && modelId && !cached && cat.models?.length && isSaved(s, item)) {
        effort.disabled = true;
        loadEfforts(s, id, modelId).then(list => {
          if (!effort.isConnected) return;
          const next = select(list, slot.effort, "默认");
          next.disabled = !list.length && !slot.effort;
          next.onchange = () => { slot.effort = next.value; changed(slot); };
          effort.replaceWith(next);
        }).catch(err => {
          if (effort.isConnected) { effort.disabled = false; toast(err.message); }
        });
      }
    }
    paintEffort();
  }
  controls();
  return wrap;
}

export async function paintRoomModels(s, root, overrides, changed) {
  const body = node("div");
  root.replaceChildren(body);
  if (!overrides) {
    body.append(node("small", "在左侧「模型与接入」配置全局默认路由。"));
    return;
  }
  const title = node("div", null, "row wrap");
  const reset = button("恢复全局设置", () => changed({ backend: "", model: "", effort: "" }), "bare");
  reset.title = "仅清除本群模型和 Harness 覆盖";
  title.append(node("h3", "本群模型与 Harness"), reset);
  body.className = "card stack room-model";
  body.append(title);
  const slot = { backend: overrides.model_backend || "", model: overrides.model_id || "", effort: overrides.model_effort || "" };
  reset.hidden = !slot.backend && !slot.model && !slot.effort;
  try {
    s.models ||= await request("models/state", { scope: s });
    if (!body.isConnected) return;
    body.append(modelPicker(s, slot, value => {
      reset.hidden = !value.backend;
      changed(value);
    }, true));
  } catch (err) {
    if (body.isConnected) body.append(node("small", err.message, "gold"));
  }
}

function dirty(s) {
  s.harnessDirty = JSON.stringify(s.draftConfig) !== JSON.stringify(s.models.config);
  $("harnessDraft").textContent = s.harnessDirty ? "实例与槽位尚未保存" : "";
  $("discardHarness").hidden = !s.harnessDirty;
  feedback("harnessMsg");
}

function paintSlots(s) {
  const rows = slots.map(([key, title]) => {
    const slot = s.draftConfig.routing[key];
    const row = node("div", null, "slot-row");
    row.dataset.slot = key;
    const name = node("div", null, "slot-name");
    name.append(node("strong", title), node("small", key, "num"));
    const timeout = node("input");
    Object.assign(timeout, { type: "number", min: 5, max: 600, required: true, value: slot.timeout });
    timeout.oninput = () => { slot.timeout = timeout.valueAsNumber; dirty(s); };
    const pool = node("input");
    Object.assign(pool, { maxLength: 80, value: slot.pool, placeholder: "自动" });
    pool.oninput = () => { slot.pool = pool.value.trim(); dirty(s); };
    row.append(name, modelPicker(s, slot, () => dirty(s)), field("超时 (s)", timeout), field("额度池", pool));
    return row;
  });
  $("slotRows").replaceChildren(...rows);
}

function updateDraft(s, index, next) {
  const list = entries(s);
  const old = list[index];
  if (old) {
    if (next) list[index] = next;
    else list.splice(index, 1);
    for (const slot of Object.values(s.draftConfig.routing)) {
      if (slot.backend !== "acp:" + old.id) continue;
      if (next) slot.backend = "acp:" + next.id;
      else Object.assign(slot, { backend: "", model: "", effort: "" });
    }
    s.probes.delete(old.id);
  } else list.push(next);
  dirty(s);
  paintPool(s);
  paintSlots(s);
}

function resultText(result) {
  const info = result.agent_info || {};
  return ["探测成功", info.name, info.version, result.catalog?.models?.length + " 个模型", result.latency_ms + " ms"].filter(Boolean).join(" · ");
}

function editInstance(s, index = -1) {
  const dialog = $("harnessDialog"), form = $("instanceForm");
  const item = entries(s)[index];
  form.reset();
  feedback("instanceMsg");
  $("harnessTitle").textContent = item ? "编辑 Harness" : "添加 Harness";
  function fill(values) {
    for (const [key, value] of Object.entries(values)) {
      const input = form.elements.namedItem(key);
      if (key === "enabled") input.checked = value;
      else if (input) input.value = value;
    }
  }
  if (item) fill(item);
  $("harnessTemplates").replaceChildren(...templates.map(([label, id, command, args]) =>
    button(label, () => fill({ id, name: id ? label : "", command, args }), "chip")));
  const read = () => {
    const data = formData("instanceForm");
    data.enabled = form.elements.enabled.checked;
    data.transport = "stdio";
    for (const key of ["session_max_turns", "session_idle_sec", "max_sessions"]) data[key] = Number(data[key]);
    return data;
  };
  let tested;
  $("probeDraft").onclick = () => run(s, form, "instanceMsg", async () => {
    if (!form.reportValidity()) return;
    const data = read();
    feedback("instanceMsg", "正在探测 ACP 能力…");
    const result = await probe(s, data);
    tested = { data, result };
    feedback("instanceMsg", resultText(result), "good");
  });
  $("cancelHarness").onclick = () => dialog.close();
  dialog.oncancel = e => { if (form.inert) e.preventDefault(); };
  onSubmit("instanceForm", () => {
    const data = read();
    if (data.enabled && !data.command) return feedback("instanceMsg", "启用时需要填写启动命令。", "err");
    if (entries(s).some((h, i) => i !== index && h.id === data.id)) return feedback("instanceMsg", "实例 ID 已存在。", "err");
    updateDraft(s, index, data);
    if (tested && tested.data.command === data.command && tested.data.args === data.args) {
      s.probes.set(data.id, tested.result);
      paintPool(s);
      paintSlots(s);
    }
    dialog.close();
    feedback("poolMsg", "已更新草稿，请在槽位编排下方保存并热生效。");
  });
  dialog.showModal();
}

function paintPool(s) {
  const list = entries(s);
  badge("harnessCount", list.filter(h => h.enabled).length + " / " + list.length + " 启用");
  const rows = list.map((item, i) => {
    const h = item.enabled && isSaved(s, item) ? harness(s, item.id) : null;
    const preview = s.probes.get(item.id) || h;
    const info = preview?.agent_info || {};
    const caps = preview?.capabilities || {};
    const row = node("article", null, "harness-row");
    const identity = node("div", null, "harness-identity");
    const title = node("div", null, "tags");
    const toggleEnabled = toggle("启用 " + item.id, item.enabled, enabled => updateDraft(s, i, { ...item, enabled }));
    title.append(toggleEnabled, node("strong", item.name || item.id), node("code", item.id, "sub"));
    const status = node("small", null, "flex");
    const state = !item.enabled ? "已停用" : !h ? "未保存" : { offline: "离线", starting: "启动中", connected: "在线", degraded: "异常" }[h.status];
    status.append(dot(h?.status === "connected" ? "good" : h?.status === "degraded" ? "warn" : ""),
      [state, info.name, info.version, h?.pid && "PID " + h.pid].filter(Boolean).join(" · "));
    identity.append(title, status);
    const tags = node("div", null, "tags");
    tags.append(node("span", item.session_mode === "persistent" ? "常驻" : "单次", "tag"));
    for (const [cap, label] of [["image", "原生图片"], ["resume", "支持 Resume"], ["close", "支持 Close"]]) {
      if (caps[cap]) tags.append(node("span", label, "tag good"));
    }
    tags.append(node("span", (preview?.catalog?.models?.length || 0) + " 个模型", "tag"));
    for (const [key, label] of [["tool_rejections", "拒绝工具"], ["timeouts", "超时"], ["quota_errors", "配额受限"]]) {
      if (h?.stats?.[key]) tags.append(node("span", label + " " + h.stats[key] + " 次", "tag warn"));
    }
    const actions = node("div", null, "actions");
    const refresh = button(h?.status === "connected" ? "刷新目录" : h ? "连接" : "加载目录", () =>
      run(s, refresh, "poolMsg", async () => {
        feedback("poolMsg", "正在读取 " + item.id + " 的目录…");
        await refreshCatalog(s, item);
        paintSlots(s);
        feedback("poolMsg", item.id + " · 已发现 " + (catalog(s, item.id).models?.length || 0) + " 个模型。", "good");
      }), "thin");
    refresh.disabled = !item.enabled || h?.status === "starting";
    const test = button("探测测试", () => run(s, test, "poolMsg", async () => {
      feedback("poolMsg", "正在探测 " + item.id + "…");
      const result = await probe(s, item);
      s.probes.set(item.id, result);
      paintPool(s);
      paintSlots(s);
      feedback("poolMsg", resultText(result), "good");
    }), "bare");
    actions.append(refresh, test, button("编辑", () => editInstance(s, i), "bare"), button("删除", () => {
      if (confirm("从草稿移除 " + item.id + " 并清空指向它的全局槽位？保存后生效。")) updateDraft(s, i, null);
    }, "danger"));
    row.append(identity, tags, actions);
    if (h?.last_error) row.append(node("small", h.last_error, "gold"));
    return row;
  });
  if (!list.length) rows.push(node("p", "尚未添加实例。可接入支持 ACP 的本地命令，按群复用会话和语料。", "sub"));
  $("harnessList").replaceChildren(...rows);
}

function paintRuntime(s, runtime) {
  s.models.runtime = runtime;
  paintChain(s);
  paintWorkers(s);
  paintPool(s);
  const stamp = JSON.stringify(runtime.harnesses.map(h => [h.id, h.catalog.models, h.catalog.effort_config_id, h.catalog.defaults]));
  if (s.catalogStamp !== stamp) {
    s.catalogStamp = stamp;
    paintSlots(s);
  }
}

function paintState(s, state, force = false) {
  const changed = JSON.stringify(s.models?.config) !== JSON.stringify(state.config);
  s.models = state;
  if (force || !s.draftConfig || (!s.harnessDirty && changed)) {
    s.draftConfig = structuredClone(state.config);
    s.probes.clear();
    s.catalogStamp = null;
    dirty(s);
  }
  badge("sourceBadge", { env: "跟随环境变量", panel: "控制台配置", disabled: "默认路由" }[state.config.source]);
  $("modelEditor").inert = false;
  paintRuntime(s, state.runtime);
}

export async function refreshHarness(s, manual = false) {
  if (!current(s) || s.harnessBusy) return;
  const seq = ++s.modelSeq;
  try {
    const state = await request("models/state", { scope: s });
    if (seq !== s.modelSeq) return;
    paintState(s, state);
    if (manual) feedback("routeMsg", "路由和会话状态已刷新。", "good");
  } catch (err) {
    if (current(s)) feedback("routeMsg", "刷新失败 · " + err.message, "err");
  }
}

function liveEvent(s, ev) {
  if (!s.models) return;
  const runtime = s.models.runtime;
  if (ev.runtime) paintRuntime(s, ev.runtime);
  else if (ev.type === "session" || ev.type === "session_closed") {
    if (!ev.session_key || !s.models.config.harnesses.some(h => h.id === ev.harness_id && h.session_mode === "persistent")) return;
    const rows = runtime.active_sessions;
    const idx = rows.findIndex(w => w.session_key === ev.session_key && w.harness_id === ev.harness_id);
    if (ev.type === "session_closed") {
      if (idx >= 0) rows.splice(idx, 1);
    } else if (idx >= 0) rows[idx] = ev;
    else rows.push(ev);
    paintWorkers(s);
  } else if (ev.type === "harness") {
    const h = harness(s, ev.id);
    if (h) Object.assign(h, ev);
    paintRuntime(s, runtime);
  } else if (["quota", "quota_reset", "config"].includes(ev.type)) {
    refreshHarness(s);
  }
}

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
          $("modelStream").replaceChildren(dot("good"), "SSE 实时监控中");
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

export function initModels(s, onConfig) {
  s.modelSeq = 0;
  s.probes = new Map();
  $("modelEditor").inert = true;
  for (const id of ["tierChain", "workerRows", "harnessList", "slotRows", "routeDetail", "routeTime", "harnessDraft"]) $(id).replaceChildren();
  for (const id of ["routeMsg", "harnessMsg", "poolMsg"]) feedback(id);
  $("modelStream").replaceChildren(dot(), "正在连接…");
  $("refreshHarness").onclick = () => refreshHarness(s, true);
  $("addHarness").onclick = () => editInstance(s);
  $("resetQuota").onclick = () => resetQuota(s);
  $("recycleWorkers").onclick = () => {
    if (!confirm("回收全部常驻会话？各群下次推理会重新加载语料。")) return;
    run(s, $("recycleWorkers"), "routeMsg", async () => {
      const result = await post(s, "harness/reset-sessions");
      feedback("routeMsg", "已回收 " + result.closed + " 个会话。", "good");
      await refreshHarness(s);
    });
  };
  $("discardHarness").onclick = () => paintState(s, s.models, true);
  async function save(reset) {
    if (reset && !confirm("恢复跟随环境变量？当前控制台实例和槽位配置将被移除。")) return;
    s.harnessBusy = true;
    s.modelSeq++;
    await run(s, $("modelEditor"), "harnessMsg", async () => {
      const state = await post(s, "harness", reset ? { reset_to_env: true } : s.draftConfig);
      paintState(s, state, true);
      onConfig(state.api);
      feedback("poolMsg");
      feedback("harnessMsg", reset ? "已恢复跟随环境变量。" : "已保存。在线会话将在下一轮切换模型和推理强度。", "good");
      for (const h of state.runtime.harnesses) {
        if (h.status === "offline") {
          const item = entries(s).find(entry => entry.id === h.id);
          if (item) refreshCatalog(s, item).catch(err => {
            if (current(s)) feedback("poolMsg", h.name + " · " + err.message, "err");
          });
        }
      }
    });
    s.harnessBusy = false;
  }
  onSubmit("harnessForm", () => save(false));
  $("resetHarness").onclick = () => save(true);
  refreshHarness(s).then(() => { if (current(s)) startModelStream(s); });
}
