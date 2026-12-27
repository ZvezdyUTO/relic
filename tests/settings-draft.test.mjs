import assert from "node:assert/strict";
import { test } from "node:test";
import { copyPage, dirtyPages, saveGroupChanges, syncSettings } from "../relic/web/static/js/tabs/settings-draft.js";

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

test("group autosave coalesces edits across rooms without publishing other drafts", async () => {
  const s = { rev: 7, state: structuredClone(saved), saved: structuredClone(saved) };
  s.state.bot_peers.hourly_limit = NaN;
  s.state.private_chat.enabled = true;
  s.state.persona = "pending";
  s.state.group_policies.x.direct_reply_prob = 0.5;
  const writes = [];
  let release;
  const first = new Promise(resolve => { release = resolve; });
  const done = saveGroupChanges(s, async (draft, rev) => {
    writes.push({ draft, rev });
    if (rev === 7) await first;
    return { rev: rev + 1, groups: { x: "A", y: "B" } };
  });
  s.state.group_policies.x.direct_reply_prob = 0.8;
  s.state.enabled_groups.push("y");
  s.state.group_policies.y = { model_backend: "openai", model_id: "demo" };
  assert.equal(writes.length, 1);
  release();
  await done;
  assert.deepEqual(writes.map(w => w.rev), [7, 8]);
  assert.deepEqual(writes[0].draft.group_policies, { x: { direct_reply_prob: 0.5 } });
  assert.deepEqual(writes[0].draft.enabled_groups, ["x"]);
  assert.deepEqual(s.saved, { ...saved, enabled_groups: ["x", "y"], group_policies: s.state.group_policies });
  assert.deepEqual(dirtyPages(s.saved, s.state), new Set(["crossRules", "memory", "privateRules"]));
  assert.equal(s.rev, 9);
  assert.deepEqual(s.groups, { x: "A", y: "B" });
});

test("reverting a switch during an outstanding write restores the original server value", async () => {
  const s = { rev: 1, state: structuredClone(saved), saved: structuredClone(saved) };
  const writes = [];
  const write = async (draft, rev) => {
    writes.push(draft.enabled_groups);
    return { rev: rev + 1, groups: {} };
  };
  s.state.enabled_groups = [];
  const done = saveGroupChanges(s, write);
  s.state.enabled_groups = ["x"];
  await done;
  await saveGroupChanges(s, write);
  assert.deepEqual(writes, [[], ["x"]]);
  assert.deepEqual(s.saved, saved);
});

test("a conflict rolls back only unconfirmed group edits and never retries authorization", async () => {
  const s = { rev: 5, state: structuredClone(saved), saved: structuredClone(saved) };
  s.state.persona = "unsaved";
  s.state.group_policies.x = { hourly_direct_exempt: true };
  const done = saveGroupChanges(s, async (_, rev) => {
    if (rev === 5) return { rev: 6, groups: { x: "A" } };
    throw Error("conflict");
  });
  s.state.enabled_groups.push("y");
  await assert.rejects(done, /conflict/);
  assert.equal(s.rev, 6);
  assert.deepEqual(s.state.enabled_groups, ["x"]);
  assert.equal(s.state.group_policies.x.hourly_direct_exempt, true);
  assert.equal(s.state.persona, "unsaved");
  assert.equal(s.saved.persona, "a");
  await saveGroupChanges(s, () => assert.fail("unexpected retry"));
});

const conflict = () => Object.assign(Error("conflict"), { status: 409 });
const session = () => ({ rev: 5, state: structuredClone(saved), saved: structuredClone(saved) });
const snapshot = (state, rev = 6) => ({ rev, groups: { x: "A" }, state });

test("a stale group save merges unrelated model edits and keeps concurrent edits and drafts local", async () => {
  const s = session(), latest = structuredClone(saved);
  latest.group_policies.x.model_id = "new";
  latest.persona = "server";
  s.state.persona = "draft";
  s.state.group_policies.x.direct_reply_prob = 0.4;
  const writes = [];
  await saveGroupChanges(s, async (draft, rev) => {
    writes.push(rev);
    if (rev === 5) throw conflict();
    assert.equal(draft.persona, "server");
    assert.deepEqual(draft.group_policies.x, { model_id: "new", direct_reply_prob: 0.8 });
    return { rev: 7, groups: { x: "A" } };
  }, merge => {
    s.state.group_policies.x.direct_reply_prob = 0.8;
    return syncSettings(s, snapshot(latest), merge);
  });
  assert.deepEqual(writes, [5, 6]);
  assert.equal(s.rev, 7);
  assert.equal(s.state.persona, "draft");
  assert.deepEqual(s.conflicts, new Set(["memory"]));
  assert.deepEqual(dirtyPages(s.saved, s.state), new Set(["memory"]));
});

test("overlapping edits and authorization changes sync the latest revision without replay", async () => {
  for (const change of [
    (local, remote) => { remote.group_policies.x.direct_reply_prob = 0.3; },
    (local, remote) => { remote.live_reply = true; },
    (local, remote) => { remote.enabled_groups = []; },
    local => { local.enabled_groups.push("y"); },
  ]) {
    const s = session(), latest = structuredClone(saved);
    s.state.group_policies.x.direct_reply_prob = 0.7;
    change(s.state, latest);
    let writes = 0;
    await assert.rejects(saveGroupChanges(s, async () => {
      writes++;
      throw conflict();
    }, merge => syncSettings(s, snapshot(latest), merge)), /已同步/);
    assert.equal(writes, 1);
    assert.deepEqual(s.state, latest);
    s.state.group_policies.x.direct_reply_prob = 0.2;
    await saveGroupChanges(s, async (_, rev) => {
      assert.equal(rev, 6);
      return { rev: 7, groups: {} };
    });
    assert.equal(s.rev, 7);
  }
});

test("a second conflict stops retrying but advances the baseline again", async () => {
  const s = session();
  s.state.group_policies.x.direct_reply_prob = 0.7;
  const writes = [];
  await assert.rejects(saveGroupChanges(s, async (_, rev) => {
    writes.push(rev);
    throw conflict();
  }, merge => syncSettings(s, snapshot(structuredClone(saved), s.rev + 1), merge)), /已同步/);
  assert.deepEqual(writes, [5, 6]);
  assert.equal(s.rev, 7);
  assert.deepEqual(s.state, saved);
});
