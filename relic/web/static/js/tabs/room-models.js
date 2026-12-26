import { request, run } from "../api.js";
import { button, node, toast } from "../dom.js";
import { confirmSwitch, options } from "./harness-board.js";
import { backendList, catalog, nameOf, primary } from "./harness-routing.js";

const apiEfforts = ["none", "low", "medium", "high"].map(id => ({ id, name: id }));

function select(items, value, placeholder) {
  const el = node("select");
  options(el, items, value, placeholder);
  return el;
}

function field(label, control) {
  const wrap = node("label", label, "field");
  wrap.append(control);
  return wrap;
}

export async function fetchEfforts(s, id, model) {
  s.effortRequests ||= new Map();
  const key = JSON.stringify([id, model]);
  if (!s.effortRequests.has(key)) {
    const path = "models/harnesses/" + encodeURIComponent(id) + "/efforts";
    const load = request(path, { scope: s, body: { model_id: model } }).then(({ efforts }) => {
      const cat = catalog(s.models, "acp:" + id);
      cat.efforts_by_model = { ...cat.efforts_by_model, [model]: efforts };
      return efforts;
    }).finally(() => s.effortRequests.delete(key));
    s.effortRequests.set(key, load);
  }
  return s.effortRequests.get(key);
}

function modelPicker(s, slot, changed, room) {
  const wrap = node("div", null, "model-picker");
  const backends = backendList(s.models);
  backends.push({ id: "openai", name: "OpenAI 兼容 API" });
  const global = primary(s.models);
  const label = () => (slot.backend ? "恢复默认" : "跟随默认") + " · " + nameOf(s.models, global);
  const backend = select(backends, slot.backend, label());
  const backendField = field("后端", backend);
  backend.onchange = async () => {
    const next = backend.value;
    backend.value = slot.backend;
    if (!await confirmSwitch(s, slot.backend || global, next || global, [room], { reset: !next }) || !wrap.isConnected) return;
    Object.assign(slot, { backend: next, model: "", effort: "", gate: "" });
    backend.value = next;
    backend.options[0].text = label();
    changed(slot);
    controls();
  };
  function controls() {
    const api = slot.backend === "openai";
    const id = slot.backend.startsWith("acp:") ? slot.backend.slice(4) : "";
    const item = s.models.config.harnesses.find(h => h.id === id);
    const cat = catalog(s.models, slot.backend);
    const model = api ? node("input") : select((cat.models || []).map(m => ({
      id: m.id, name: m.name && m.name !== m.id ? m.name + " (" + m.id + ")" : m.id,
    })), slot.model, !slot.backend ? "—" : cat.models?.length ? "默认模型" : "请刷新目录以加载模型");
    if (api) {
      Object.assign(model, { value: slot.model, maxLength: 160, placeholder: "默认对话模型" });
      model.setAttribute("list", "apiModels");
      const update = () => { slot.model = model.value.trim(); changed(slot); };
      model.onchange = update;
      model.onkeydown = event => {
        if (event.key === "Enter" && !event.isComposing) model.blur();
      };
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
        const path = "models/harnesses/" + encodeURIComponent(id) + "/refresh";
        const { runtime } = await request(path, { scope: s, body: {} });
        s.models.runtime = runtime;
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
      if (item?.enabled && modelId && !cached && cat.models?.length) {
        effort.disabled = true;
        fetchEfforts(s, id, modelId).then(list => {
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

export async function paintRoomModels(s, root, overrides, changed, chatKey) {
  const body = node("div");
  root.replaceChildren(body);
  if (!overrides) {
    body.append(node("small", "在左侧「模型与接入」配置全局默认路由。"));
    return;
  }
  body.className = "card stack room-model";
  body.append(node("h3", "本群模型与 Harness"));
  const slot = { backend: overrides.model_backend || "", model: overrides.model_id || "",
    effort: overrides.model_effort || "", gate: overrides.gate_model_id || "" };
  try {
    s.models ||= await request("models/state", { scope: s });
    if (!body.isConnected) return;
    const room = s.models.rooms.find(r => r.bot_id === s.id && r.chat_key === chatKey)
      || { bot_name: s.bot.name, chat_key: chatKey || "当前群聊" };
    body.append(modelPicker(s, slot, changed, room));
  } catch (err) {
    if (body.isConnected) body.append(node("small", err.message, "gold"));
  }
}
