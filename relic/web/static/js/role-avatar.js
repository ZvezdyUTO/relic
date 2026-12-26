import { request } from "./api.js";
import { icon, node, qqRe } from "./dom.js";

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

async function refresh(item) {
  if (!item.visible || document.hidden || item.loading || Date.now() < item.next) return;
  item.loading = true;
  item.lastAttempt = Date.now();
  try {
    const src = await request(item.path, { image: true, promptAuth: false });
    if (item.frame.firstElementChild?.src !== src) {
      const img = node("img");
      img.alt = "";
      img.draggable = false;
      img.src = src;
      await img.decode();
      item.frame.replaceChildren(img);
    }
    item.next = Date.now() + refreshAfter;
  } catch {
    // Keep the last successful portrait through temporary QQ or network outages.
    item.next = Date.now() + retryAfter;
  } finally {
    item.loading = false;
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

export function roleAvatar(bot) {
  const id = bot.bot_id;
  const online = bot.online ?? bot.connected;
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
  const { frame } = item;
  if (online && frame.dataset.online === "false") item.next = item.lastAttempt + retryAfter;
  frame.dataset.online = String(online);
  frame.setAttribute("role", "img");
  frame.setAttribute("aria-label", online ? "在线" : "离线");
  return frame;
}
