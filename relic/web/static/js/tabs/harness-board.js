import { fetchEfforts } from "./harness-efforts.js";
import { $, node, button, icon } from "../dom.js";
import { confirmAction } from "../controls.js";
import { backendList, backendOf, botName, catalog, defaults, groupName, local, modelName, nameOf, primary, processOf, purposes, roomKeys, roomOverride } from "./harness-routing.js";

export function options(select, items, value, placeholder) {
  const list = items.map(item => new Option(item.name || item.id, item.id));
  if (placeholder != null) list.unshift(new Option(placeholder, ""));
  if (value && !items.some(item => item.id === value)) list.push(new Option(value + " · 已存", value));
  select.replaceChildren(...list);
  select.value = value || "";
}

export function confirmSwitch(s, from, to, rooms, { global = false, reset = false, preview = s.models } = {}) {
  if (from === to || !rooms.length) return true;
  const state = s.models;
  const content = node("div", null, "hb-switch");
  const scope = node("div", null, "hb-affected");
  if (global) content.append(node("strong", "将切换 " + rooms.length + " 个跟随默认的群聊"));
  for (const room of rooms) {
    const line = node("div");
    line.append(node("span", botName(room) + "　/　"), node("strong", groupName(room)));
    scope.append(line);
  }
  const names = node("div", null, "hb-target");
  names.append(node("strong", nameOf(state, from)), " → ", node("mark", nameOf(preview, to)));
  content.append(scope, names);
  const target = defaults(preview, to);
  for (const [key, title] of Object.entries(purposes(global ? null : rooms[0]))) {
    const row = node("div", null, "hb-target-model");
    row.append(node("span", title), node("code", modelName(preview, to, target[key])));
    content.append(row);
  }
  const message = global ? "独立配置的群聊保持不变。" : reset
    ? "将清除此群的 Harness 和两项模型配置，重新跟随全局默认。"
    : "此群将使用新实例的默认模型，原有的模型覆盖会清空。";
  return confirmAction(message, {
    title: global ? "切换全局默认 Harness" : reset ? "恢复默认 Harness" : "切换 Harness",
    confirmLabel: "确认切换", content, signal: s.controller.signal,
  });
}

function choice(title, text, select, cls) {
  const label = node("label", null, cls);
  label.append(title, text, node("span", null, "hb-chevron"), select);
  return label;
}

function roomEffort(s, room, change, backend, values, key, name) {
  const cat = catalog(s.models, backend);
  const custom = room.override[roomKeys[key]];
  const model = custom || values[key] || cat.defaults?.model;
  const prop = key === "gate" ? "gate_model_effort" : "model_effort";
  const saved = room.override[prop] || "";
  const inherited = !custom || custom === values[key] ? values[key + "_effort"] : "";
  const select = node("select");
  const title = purposes(room)[key] + "推理强度";
  select.setAttribute("aria-label", name + " · " + title);
  const text = node("strong", "加载中", "rd-type");
  const field = choice(node("span", "强度", "rd-label"), text, select, "rd-choice rd-effort");
  field.classList.toggle("rd-local", !!saved);
  select.disabled = true;
  select.onchange = () => {
    const override = roomOverride(s.models, room, prop, select.value);
    select.value = saved;
    change(room, override);
  };
  function fill(list) {
    const label = id => list.find(item => item.id === id)?.name || id;
    const fallback = inherited ? "跟随默认 · " + label(inherited) : "模型默认";
    options(select, list, saved, fallback);
    select.disabled = !list.length && !saved;
    text.textContent = saved ? label(saved) : select.disabled ? "不支持" : label(inherited) || "默认";
    field.title = title + " · " + (saved || select.disabled ? text.textContent : fallback);
  }
  const cached = cat.efforts_by_model?.[model];
  if (cached) fill(cached);
  else if (!model) fill(cat.efforts || []);
  else if (cat.models?.length && processOf(s.models, backend)?.status === "connected") {
    fetchEfforts(s, backend.slice(4), model).then(list => {
      if (select.isConnected) fill(list);
    }).catch(err => {
      text.textContent = "不可用";
      field.title = err.message;
    });
  } else text.textContent = saved || "未连接";
  return field;
}

function roomCard(s, room, change) {
  const state = s.models;
  const article = node("article");
  const name = botName(room) + " · " + groupName(room);
  article.setAttribute("aria-label", name);
  const header = node("div", null, "rg-heading");
  const face = node("span", null, "rg-face");
  const avatar = [...document.querySelectorAll("#roles .role-avatar")].find(el => el.dataset.role === room.bot_id);
  face.append(avatar?.querySelector("img")?.cloneNode() || icon("people"));
  const identity = node("div", null, "rg-name");
  const group = node("strong", groupName(room));
  group.title = groupName(room) + " · " + room.chat_key;
  const owner = node("small");
  owner.append(node("span", botName(room)));
  if (room.reply_mode === "ai") owner.append(node("span", "AI 直回", "rg-ai"));
  identity.append(group, owner);
  const status = node("span"), activity = node("div");
  header.append(face, identity, status);
  const provider = node("div", null, "rd-provider");
  const backend = backendOf(state, room), global = primary(state);
  const h = node("select");
  h.setAttribute("aria-label", name + " · Harness");
  const manual = local(room);
  const selected = room.override.model_backend || (manual ? backend : "");
  options(h, backendList(state), selected, (manual ? "恢复默认" : "跟随默认") + " · " + nameOf(state, global));
  h.onchange = () => {
    const next = h.value;
    h.value = selected;
    change(room, roomOverride(state, room, "model_backend", next));
  };
  provider.append(choice(icon("terminal"), node("strong", nameOf(state, backend), "rd-instance"), h, "rd-harness"),
    node("span", manual ? "独立配置" : "跟随默认", "rd-follow" + (manual ? " rd-local" : "")));
  article.append(header, provider);
  const values = defaults(state, backend);
  const models = catalog(state, backend).models || [];
  for (const [key, title] of Object.entries(purposes(room))) {
    const prop = roomKeys[key], custom = room.override[prop];
    const select = node("select");
    select.setAttribute("aria-label", name + " · " + title + "模型");
    const inherited = modelName(state, backend, values[key]);
    options(select, models, custom, (custom ? "恢复" : "跟随") + (manual ? "此实例默认" : "默认") + " · " + inherited);
    const connect = !models.length && processOf(state, backend) ? new Option("连接并加载模型", "@connect") : null;
    if (connect) select.add(connect);
    select.disabled = !backend.startsWith("acp:") || (!models.length && !custom && !connect);
    const display = node("strong", modelName(state, backend, custom || values[key]), "rd-type");
    display.title = display.textContent;
    const field = choice(node("span", title, "rd-label"), display, select, "rd-choice");
    field.classList.toggle("rd-local", !!custom);
    select.onchange = () => {
      if (connect && select.selectedOptions[0] === connect) {
        select.value = custom || "";
        return s.connectHarness(backend.slice(4));
      }
      const override = roomOverride(state, room, prop, select.value);
      select.value = custom || "";
      change(room, override);
    };
    const route = node("div", null, "rd-route");
    route.append(field);
    if (backend.startsWith("acp:")) route.append(roomEffort(s, room, change, backend, values, key, name));
    article.append(route);
  }
  article.append(activity);
  return { article, status, activity, room };
}

const phases = { live: "推理中", idle: "空闲", error: "异常" };
const actions = { loading: "准备中", thinking: "深度思考中", generating: "正在生成回复", cancelling: "正在取消" };

function activityOf(state, room) {
  const backend = backendOf(state, room);
  const process = processOf(state, backend);
  const session = state.runtime.active_sessions.find(w => w.bot_id === room.bot_id && w.chat_key === room.chat_key && "acp:" + w.harness_id === backend);
  if (process?.status === "degraded") return ["error", process.last_error || "连接异常"];
  const tools = room.reply_mode === "ai" && session?.allow_tools === true ? " · 允许调用工具" : "";
  if (session && Object.hasOwn(actions, session.state)) return ["live", (session.detail || actions[session.state]) + tools];
  if (session?.last_used) {
    const minutes = Math.floor(Math.max(0, Date.now() / 1000 - session.last_used) / 60);
    return ["idle", (minutes ? minutes + " 分钟前" : "刚刚") + " · 已用 " + session.turns + " 轮" + tools];
  }
  if (backend.startsWith("acp:") && !process) return ["error", "此实例已停用或不存在"];
  return ["idle", process?.status === "offline" ? "待启动" : process?.status === "starting" ? "正在连接" : "等待请求"];
}

export function renderActivity(s) {
  const counts = { live: 0, idle: 0, error: 0 };
  for (const { article, room, status, activity } of s.tiles) {
    article.hidden = !!s.filterRole && room.bot_id !== s.filterRole;
    if (article.hidden) continue;
    const [phase, text] = activityOf(s.models, room);
    counts[phase]++;
    status.className = "rg-dot rg-" + phase;
    status.textContent = phases[phase];
    activity.className = "rg-activity rg-" + phase;
    activity.replaceChildren(icon({ live: "pulse", idle: "clock", error: "shield" }[phase]), node("span", text));
    activity.title = text;
  }
  const summary = Object.keys(phases).filter(k => counts[k]).map(k => node("span", counts[k] + " " + phases[k], "rg-dot rg-" + k));
  $("hb-counts").replaceChildren(...summary);
}

export function renderBoard(s, change) {
  const rooms = s.models.rooms;
  const roles = new Map();
  for (const room of rooms) {
    if (!roles.has(room.bot_id)) roles.set(room.bot_id, { name: botName(room), count: 0 });
    roles.get(room.bot_id).count++;
  }
  if (!roles.has(s.filterRole)) s.filterRole = "";
  const rail = $("rg-roles"), grid = $("rg-cards");
  const tabs = [["", { name: "全部", count: rooms.length }], ...roles].map(([id, { name, count }]) => {
    const item = button(name, () => {
      s.filterRole = id;
      for (const t of tabs) t.setAttribute("aria-pressed", String(t === item));
      renderActivity(s);
    });
    item.setAttribute("aria-pressed", String(id === s.filterRole));
    item.setAttribute("aria-controls", grid.id);
    item.append(node("span", count));
    return item;
  });
  const scroll = rail.scrollLeft;
  rail.replaceChildren(...tabs);
  rail.scrollLeft = scroll;
  s.tiles = rooms.map(room => roomCard(s, room, change));
  grid.replaceChildren(...s.tiles.map(t => t.article));
  rail.hidden = !rooms.length;
  if (!rooms.length) grid.append(node("p", "暂无已启用的群聊。", "empty"));
  renderActivity(s);
}
