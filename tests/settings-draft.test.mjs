import assert from "node:assert/strict";
import { test } from "node:test";
import { copyPage, dirtyPages } from "../relic/web/static/js/tabs/settings-draft.js";

const saved = {
  live_reply: false, persona: "a", enabled_groups: ["x"], group_policies: { x: { direct_reply_prob: 1 } },
  private_chat: { enabled: false, whitelist: [] }, auto_collect: { enabled: false, targets: [] },
  reply_policy: { hourly_global_turns: 60, direct_reply_prob: 1, mention_suppress_threshold: 3, mention_suppress_strength: 0.5, mention_suppress_window_min: 60 },
  quiet_hours: [9, 23], bot_peers: { hourly_limit: 3 }, dry_run_in_observe: false,
  stickers: [], stickers_enabled: false,
};

test("saving a page only transfers the selected fields, even with an invalid pending draft", () => {
  const draft = structuredClone(saved);
  draft.persona = "b";
  draft.auto_collect.targets.push("y");
  draft.private_chat.enabled = true;
  draft.bot_peers.hourly_limit = NaN;
  draft.group_policies.x.model_id = "local";
  draft.stickers_enabled = true;
  const pages = ["memory", "corpus", "rules", "privateRules", "crossRules", "stickers"];
  assert.deepEqual(dirtyPages(saved, draft), new Set(pages));
  for (const page of pages) {
    const result = structuredClone(saved);
    copyPage(result, draft, page);
    assert.deepEqual(dirtyPages(saved, result), new Set([page]));
    assert.equal(result.live_reply, false);
    if (page !== "crossRules") assert.equal(result.bot_peers.hourly_limit, 3);
  }
});

test("discarding and saving keep updated global values, independent lists and model overrides", () => {
  const draft = structuredClone(saved), latest = structuredClone(saved);
  draft.reply_policy.hourly_global_turns = 0;
  draft.group_policies.x.model_id = "other";
  draft.enabled_groups.push("z");
  latest.reply_policy.direct_reply_prob = 0.72;
  copyPage(latest, draft, "crossRules");
  assert.deepEqual(latest.reply_policy, { ...saved.reply_policy, hourly_global_turns: 0, direct_reply_prob: 0.72 });
  assert.deepEqual(latest.group_policies, saved.group_policies);
  copyPage(draft, latest, "rules");
  assert.deepEqual(dirtyPages(latest, draft), new Set());
  draft.enabled_groups.push("new");
  assert.deepEqual(latest.enabled_groups, ["x"]);
});
