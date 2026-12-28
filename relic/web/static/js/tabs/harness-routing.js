export function purposes(room) {
  return {
    gate: "判断是否回复",
    reply: !room ? "选择或生成回复" : room.reply_mode === "ai" ? "生成回复" : "选择回复",
  };
}

export const slots = { gate: "proactive_gate", reply: "primary" };
export const roomKeys = { gate: "gate_model_id", reply: "model_id" };
export const primary = state => state.config.routing.primary.backend;
export const backendOf = (state, room) => room.override.model_backend || primary(state);
export const local = room => !!Object.keys(room.override).length;
const entries = state => state.config.harnesses.filter(h => h.enabled);
export const processOf = (state, backend) => state.runtime.harnesses.find(h => "acp:" + h.id === backend);
export const catalog = (state, backend) => processOf(state, backend)?.catalog || {};
export const groupName = room => room.group_name || room.chat_key;
export const botName = room => room.bot_name || room.bot_id;
export const backendList = state => entries(state).map(h => ({ id: "acp:" + h.id, name: h.name || h.id }));

export function roomOverride(state, room, field, value) {
  const backend = backendOf(state, room);
  if (field === "model_backend") {
    if (!value) return {};
    return { ...(value === backend ? room.override : {}), model_backend: value };
  }
  const next = { ...room.override, model_backend: backend };
  if (value) next[field] = value;
  else delete next[field];
  if (field === "model_id") delete next.model_effort;
  if (field === "gate_model_id") delete next.gate_model_effort;
  return next;
}

export function nameOf(state, backend) {
  if (!backend) return "默认路由";
  if (backend === "openai") return "OpenAI 兼容 API";
  const item = state.config.harnesses.find(h => "acp:" + h.id === backend);
  return item?.name || item?.id || backend;
}

export function defaults(state, backend) {
  const config = state.config;
  const id = backend.slice(4);
  const saved = backend.startsWith("acp:") && Object.hasOwn(config.defaults || {}, id) ? config.defaults[id] : {};
  const result = {};
  for (const [key, tier] of Object.entries(slots)) {
    const route = config.routing[tier];
    const current = route.backend === backend;
    result[key] = current ? route.model : saved[key] || "";
    result[key + "_effort"] = current ? route.effort : saved[key + "_effort"] || "";
  }
  return result;
}

export function modelName(state, backend, model) {
  const cat = catalog(state, backend);
  const id = model || cat.defaults?.model || (backend === "openai" ? state.api?.chat_model : "");
  return cat.models?.find(m => m.id === id)?.name || id || "默认模型";
}

// Keep unrelated fallback slots and their timeout / quota settings intact.
export function withDefaults(state, backend, values) {
  const config = structuredClone(state.config);
  const previous = primary(state);
  config.defaults ||= {};
  if (previous.startsWith("acp:")) config.defaults[previous.slice(4)] = defaults(state, previous);
  config.defaults[backend.slice(4)] = values;
  for (const [key, tier] of Object.entries(slots)) {
    Object.assign(config.routing[tier], { backend, model: values[key], effort: values[key + "_effort"] });
  }
  return config;
}
