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

function changed(saved, state, page) {
  return pages[page].some(key => JSON.stringify(state[key]) !== JSON.stringify(saved[key]));
}

export function dirtyPages(saved, state) {
  const dirty = new Set();
  for (const page of Object.keys(pages)) {
    if (changed(saved, state, page)) dirty.add(page);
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

// 单群编辑期间控件保持可用。只推进已确认的快照，再比较最新值，
// 包括请求发出后又改回原值、切换到另一个群继续编辑的情况。
export async function saveGroupChanges(s, write) {
  try {
    while (changed(s.saved, s.state, "rules")) {
      const draft = structuredClone(s.saved);
      copyPage(draft, s.state, "rules");
      const result = await write(draft, s.rev);
      s.rev = result.rev;
      s.groups = result.groups;
      s.saved = draft;
    }
  } catch (error) {
    // 失败的回复授权不能在下一次修改其他群时被顺带提交。
    copyPage(s.state, s.saved, "rules");
    throw error;
  }
}
