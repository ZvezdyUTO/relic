// 同一份设置共用 rev，但每次保存和放弃都只作用于当前栏目。
const pages = {
  rules: ["enabled_groups", "group_policies"],
  privateRules: ["private_chat"],
  crossRules: ["bot_peers", "quiet_hours", "dry_run_in_observe"],
  memory: ["persona"],
  corpus: ["auto_collect"],
  stickers: ["stickers", "stickers_enabled"],
};

export const crossPolicy = {
  hourlyGlobalTurns: "hourly_global_turns",
  mentionSuppressWindow: "mention_suppress_window_min",
  mentionSuppressThreshold: "mention_suppress_threshold",
  mentionSuppressStrength: "mention_suppress_strength",
};

export function dirtyPages(saved, state) {
  const different = (a, b) => JSON.stringify(a) !== JSON.stringify(b);
  const dirty = new Set();
  for (const [page, fields] of Object.entries(pages)) {
    if (fields.some(key => different(state[key], saved[key]))) dirty.add(page);
  }
  if (Object.values(crossPolicy).some(key => state.reply_policy[key] !== saved.reply_policy[key])) {
    dirty.add("crossRules");
  }
  return dirty;
}

export function copyPage(target, source, page) {
  for (const key of pages[page]) target[key] = structuredClone(source[key]);
  if (page === "crossRules") {
    for (const key of Object.values(crossPolicy)) target.reply_policy[key] = source.reply_policy[key];
  }
}
