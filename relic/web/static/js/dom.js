export const $ = (id) => document.getElementById(id);
export const qqRe = /^[1-9][0-9]{4,14}$/;
export const genericRoomRe = /^[a-zA-Z0-9_:@#-][a-zA-Z0-9_:@#.-]{0,63}$/;
export const genericUserRe = /^[a-zA-Z0-9_:@.-]{1,64}$/;
export const format = (value) => Number(value || 0).toLocaleString("zh-CN");
export const date = (seconds) => new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
export const timeShort = (seconds) => new Date(seconds * 1000).toLocaleTimeString("zh-CN", { hour12: false });
export const first = (text) => [...(text || "")][0] || "R";

let toastTimer;

export function node(tag, text, cls) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}

export function icon(id) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "i");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "#" + id);
  svg.append(use);
  return svg;
}

export function button(label, fn, cls) {
  const el = node("button", label, cls);
  el.type = "button";
  el.onclick = fn;
  return el;
}

export function toggle(label, checked, fn) {
  const el = node("input", null, "toggle");
  el.type = "checkbox";
  el.setAttribute("aria-label", label);
  el.checked = checked;
  el.onchange = () => fn(el.checked);
  return el;
}

export function dot(tone) {
  return node("i", null, "dot " + (tone || ""));
}

export function badge(id, text, tone = "") {
  const el = $(id);
  if (!el) return;
  el.textContent = text;
  el.className = "tag " + tone;
}

export function feedback(id, message = "", tone = "") {
  const el = $(id);
  if (!el) return;
  el.textContent = message;
  el.className = "notice " + tone;
}

export function toast(message) {
  clearTimeout(toastTimer);
  $("toast").textContent = message;
  toastTimer = setTimeout(() => { $("toast").textContent = ""; }, 3600);
}

export function onSubmit(id, handler) {
  $(id).onsubmit = (e) => { e.preventDefault(); handler(); };
}

export function formData(id) {
  const values = {};
  for (const [name, value] of new FormData($(id))) values[name] = String(value).trim();
  return values;
}

export function dataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(Error("读取文件失败"));
    reader.readAsDataURL(blob);
  });
}

export const MAX_STICKERS = 800;

export function validRoomId(id, platform) {
  if (!id || String(id).toLowerCase().startsWith("private:")) return false;
  return platform === "onebot_v11" ? qqRe.test(id) : genericRoomRe.test(id);
}

export function validUserId(id, platform) {
  return platform === "onebot_v11" ? qqRe.test(id) : genericUserRe.test(id);
}
