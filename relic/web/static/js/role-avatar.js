import { request } from "./api.js";
import { roleOnline } from "./navigation.js";
import { $, icon, node, qqRe } from "./dom.js";

const portraits = new Map();
const refreshAfter = 5 * 60_000;
const retryAfter = 30_000;

const visibility = new IntersectionObserver(entries => {
  for (const { target, isIntersecting } of entries) {
    const item = portraits.get(target.dataset.role);
    if (item?.frame !== target) continue;
    item.visible = isIntersecting;
    if (isIntersecting) refresh(item);
  }
});

function personaFor(item) {
  const face = $("personaAvatar");
  return face.dataset.path === item.path ? face : null;
}

async function refresh(item, force = false) {
  if (!item.path || (!item.visible && !personaFor(item))) return;
  // A scan can trigger a fresh request before the pre-login response arrives.
  if (force) {
    item.next = 0;
    item.loading = null;
  }
  if (document.hidden || item.loading || Date.now() < item.next) return;
  const ticket = Symbol();
  item.loading = ticket;
  item.lastAttempt = Date.now();
  try {
    const src = await request(item.path, { image: true, promptAuth: false });
    if (item.loading !== ticket) return;
    if (item.frame.firstElementChild?.src !== src) {
      const img = node("img");
      img.alt = "";
      img.draggable = false;
      img.src = src;
      await img.decode();
      if (item.loading !== ticket || portraits.get(item.frame.dataset.role) !== item) return;
      item.frame.replaceChildren(img);
      const face = personaFor(item);
      if (face) face.src = src;
    }
    item.next = Date.now() + refreshAfter;
  } catch {
    // Keep the last successful portrait through temporary QQ or network outages.
    if (item.loading === ticket) item.next = Date.now() + retryAfter;
  } finally {
    if (item.loading === ticket) item.loading = null;
  }
}

export function refreshRoleAvatars(bots) {
  const ids = new Set(bots.map(bot => bot.bot_id));
  for (const [id, item] of portraits) {
    if (!ids.has(id)) {
      visibility.unobserve(item.frame);
      portraits.delete(id);
    } else refresh(item);
  }
}

function portrait(bot) {
  const id = bot.bot_id;
  const path = bot.platform === "onebot_v11" && qqRe.test(bot.self_id)
    ? "bots/" + encodeURIComponent(id) + "/platform/avatar/" + bot.self_id : "";
  let item = portraits.get(id);
  if (item?.path !== path) {
    if (item) visibility.unobserve(item.frame);
    const frame = node("span", null, "role-avatar");
    frame.append(icon("chip"));
    frame.dataset.role = id;
    item = { frame, path, next: 0, lastAttempt: 0 };
    portraits.set(id, item);
    if (path) visibility.observe(frame);
  }
  return item;
}

export function syncPersonaAvatar(bot, force = false) {
  const item = portrait(bot);
  const face = $("personaAvatar");
  face.dataset.path = item.path;
  const src = item.frame.firstElementChild?.src;
  if (!src) face.removeAttribute("src");
  else if (face.src !== src) face.src = src;
  refresh(item, force);
}

export function roleAvatar(bot) {
  const item = portrait(bot);
  const { frame } = item;
  const online = roleOnline(bot);
  if (frame.dataset.online === String(online)) return frame;
  if (online && frame.dataset.online === "false") item.next = item.lastAttempt + retryAfter;
  frame.dataset.online = String(online);
  frame.setAttribute("role", "img");
  frame.setAttribute("aria-label", online ? "在线" : "离线");
  return frame;
}
