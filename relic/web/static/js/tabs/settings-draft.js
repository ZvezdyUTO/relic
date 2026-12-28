// 同一份设置共用 rev，但每次保存和放弃都只作用于当前栏目。
const pages = {
  rules: ["enabled_groups", "group_policies"],
  privateRules: ["private_chat"],
  crossRules: ["bot_peers", "quiet_hours", "dry_run_in_observe"],
  memory: ["persona", "reply_mode", "allow_harness_tools", "harness_workspace"],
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

export function resetHiddenCorpus(s) {
  if (s.saved.reply_mode !== "ai") return false;
  s.conflicts?.delete("corpus");
  copyPage(s.state, s.saved, "corpus");
  return true;
}

export function ruleDefaults(state, key) {
  return key === "proactive_interval" || key === "poke_policy" ? state : state.reply_policy;
}

// 只合并不同字段的单群参数。白名单与保险需要用户按最新授权范围重新确认。
function mergeGroupPolicies(base, local, remote) {
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  if (!same(local.enabled_groups, base.enabled_groups) || !same(remote.enabled_groups, base.enabled_groups)
      || remote.live_reply !== base.live_reply) return null;
  const merged = new Map(Object.entries(remote.group_policies));
  for (const id of new Set([...Object.keys(base.group_policies), ...Object.keys(local.group_policies)])) {
    const policy = state => Object.hasOwn(state.group_policies, id) ? state.group_policies[id] : {};
    const before = policy(base), after = policy(local), next = { ...policy(remote) };
    for (const key of new Set([...Object.keys(before), ...Object.keys(after)])) {
      if (same(before[key], after[key])) continue;
      const fallback = state => ruleDefaults(state, key)[key];
      if (!same(next[key], before[key]) || !same(fallback(base), fallback(remote))) return null;
      if (Object.hasOwn(after, key)) next[key] = after[key];
      else delete next[key];
    }
    if (Object.keys(next).length) merged.set(id, next);
    else merged.delete(id);
  }
  return Object.fromEntries(merged);
}

export function syncSettings(s, latest, mergeGroups = false) {
  const dirty = dirtyPages(s.saved, s.state);
  const remote = dirtyPages(s.saved, latest.state);
  const policies = mergeGroups && mergeGroupPolicies(s.saved, s.state, latest.state);
  const next = structuredClone(latest.state);
  dirty.delete("rules");
  for (const page of dirty) {
    copyPage(next, s.state, page);
    if (remote.has(page)) (s.conflicts ??= new Set()).add(page);
  }
  if (policies) next.group_policies = structuredClone(policies);
  s.state = next;
  s.saved = latest.state;
  if (resetHiddenCorpus(s) && dirty.delete("corpus")) {
    // 即使收集配置没变，隐藏栏目也要重绘，并停止重试该页的旧保存请求。
    remote.add("corpus");
  }
  s.rev = latest.rev;
  s.groups = latest.groups;
  return { merged: !!policies, remote, dirty };
}

// 单群编辑期间控件保持可用。只推进已确认的快照，再比较最新值，
// 包括请求发出后又改回原值、切换到另一个群继续编辑的情况。
export async function saveGroupChanges(s, write, recover) {
  let retried = false;
  try {
    while (changed(s.saved, s.state, "rules")) {
      const draft = structuredClone(s.saved);
      copyPage(draft, s.state, "rules");
      let result;
      try {
        result = await write(draft, s.rev);
      } catch (error) {
        if (error.status !== 409 || !recover) throw error;
        const { merged } = await recover(!retried);
        if (!merged) throw Error("已同步最新设置，请核对后重新调整。");
        retried = true;
        continue;
      }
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
