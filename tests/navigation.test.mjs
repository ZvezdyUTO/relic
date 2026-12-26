import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import {
  lastRoom, lastTab, lastView, onlineFirst, roleOnline, rememberApi, rememberRoom, rememberTab,
} from "../relic/web/static/js/navigation.js";

function storage() {
  const data = new Map();
  return {
    getItem: key => data.get(key) ?? null,
    setItem: (key, value) => data.set(key, String(value)),
  };
}

const bots = [{ bot_id: "alpha" }, { bot_id: "api" }];
const tabs = ["monitor", "rules", "privateRules", "crossRules", "memory", "corpus", "stickers", "sandbox"];
beforeEach(() => {
  globalThis.window = { sessionStorage: storage(), localStorage: storage() };
});

test("role, workspace and room survive reload independently for each role", () => {
  rememberTab("alpha", "rules");
  rememberRoom("alpha", "12345");
  rememberTab("api", "memory");
  rememberRoom("api", "");
  assert.deepEqual(lastView(bots), { view: "role", id: "api" });
  assert.equal(lastTab("api", tabs), "memory");
  assert.equal(lastRoom("api"), "");
  assert.equal(lastTab("alpha", tabs), "rules");
  assert.equal(lastRoom("alpha"), "12345");
  rememberApi();
  assert.deepEqual(lastView(bots), { view: "api" });
});

test("existing tabs keep their locations, new tabs can restore the last browser location", () => {
  rememberTab("alpha", "rules");
  rememberRoom("alpha", "12345");
  const first = window.sessionStorage;
  window.sessionStorage = storage();
  assert.equal(lastTab("alpha", tabs), "rules");
  assert.equal(lastRoom("alpha"), "12345");
  rememberRoom("alpha", "");
  rememberApi();
  window.sessionStorage = first;
  assert.deepEqual(lastView(bots), { view: "role", id: "alpha" });
  assert.equal(lastRoom("alpha"), "12345");
});

test("unknown roles, unknown tabs and disabled browser storage fall back safely", () => {
  rememberTab("gone", "retired");
  assert.equal(lastTab("gone", tabs), "monitor");
  assert.deepEqual(lastView(bots), { view: "role", id: "alpha" });
  assert.deepEqual(lastView([]), { view: "empty" });
  globalThis.window = new Proxy({}, { get() { throw new Error("storage blocked"); } });
  rememberApi();
  rememberRoom("alpha", "12345");
  assert.equal(lastRoom("alpha"), undefined);
  assert.equal(lastTab("alpha", tabs), "monitor");
});

test("all five settings pages restore their own tab after a reload", () => {
  for (const page of ["rules", "privateRules", "crossRules", "memory", "corpus"]) {
    rememberTab("alpha", page);
    assert.equal(lastTab("alpha", tabs), page);
  }
});

test("sidebar follows account presence without changing selection or reordering peers", () => {
  const roles = [
    { bot_id: "offline", online: false, connected: true },
    { bot_id: "first", online: true },
    { bot_id: "paused", connected: false },
    { bot_id: "second", connected: true },
  ];
  rememberTab("offline", "memory");
  const ids = rows => rows.map(row => row.bot_id);
  const ranked = onlineFirst(roles);
  assert.deepEqual(ids(ranked), ["first", "second", "offline", "paused"]);
  assert.deepEqual(lastView(ranked), { view: "role", id: "offline" });
  roles[0].online = true;
  assert.deepEqual(ids(onlineFirst(roles)), ["offline", "first", "second", "paused"]);
  assert.deepEqual(ids(roles), ["offline", "first", "paused", "second"]);
});

test("QQ presence needs an explicit positive heartbeat on an active connection", () => {
  const qq = { platform: "onebot_v11", connected: true, active: 1 };
  for (const online of [undefined, null, false, "true"]) {
    assert.equal(roleOnline({ ...qq, online }), false);
  }
  assert.equal(roleOnline({ ...qq, online: true }), true);
  assert.equal(roleOnline({ ...qq, online: true, connected: false }), false);
  assert.equal(roleOnline({ ...qq, online: true, active: 0 }), false);
  assert.equal(roleOnline({ platform: "generic_webhook", connected: true }), true);
});
