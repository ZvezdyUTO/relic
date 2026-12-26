import assert from "node:assert/strict";
import { test } from "node:test";
import {
  backendList, backendOf, defaults, local, modelName, roomOverride, withDefaults,
} from "../relic/web/static/js/tabs/harness-routing.js";

function example() {
  const harnesses = [{ id: "a", name: "A", enabled: true }, { id: "b", name: "B", enabled: true },
    { id: "c", name: "C", enabled: false }];
  const routing = {
    primary: { backend: "acp:a", model: "reply-a", effort: "high", timeout: 77, pool: "pool-a" },
    proactive_gate: { backend: "acp:a", model: "gate-a", effort: "low", timeout: 15, pool: "" },
    backup: { backend: "openai", model: "fallback", effort: "", timeout: 23, pool: "api" },
  };
  return {
    config: { rev: 12, harnesses, routing,
      defaults: { b: { gate: "gate-b", reply: "reply-b", gate_effort: "", reply_effort: "low" } } },
    runtime: { harnesses: harnesses.map(h => ({ id: h.id, catalog: {
      defaults: { model: "common" }, models: [{ id: "common", name: h.name + " model" }],
    } })) },
  };
}

test("global instance changes remember both models without rewriting fallback settings", () => {
  const state = example();
  const old = structuredClone(state.config);
  const next = withDefaults(state, "acp:b", defaults(state, "acp:b"));
  assert.deepEqual(state.config, old);
  assert.equal(next.rev, 12);
  assert.deepEqual(next.routing.primary, { ...old.routing.primary, backend: "acp:b", model: "reply-b", effort: "low" });
  assert.deepEqual(next.routing.proactive_gate, { ...old.routing.proactive_gate, backend: "acp:b", model: "gate-b", effort: "" });
  assert.deepEqual(next.routing.backup, old.routing.backup);
  assert.deepEqual(next.defaults.a, { gate: "gate-a", reply: "reply-a", gate_effort: "low", reply_effort: "high" });
  const switched = { ...state, config: next };
  assert.deepEqual(withDefaults(switched, "acp:a", defaults(switched, "acp:a")).routing, old.routing);
});

test("a one-model edit pins the current room instance, and reset drops both overrides", () => {
  const state = example();
  const follower = { override: {} };
  const pinned = { override: roomOverride(state, follower, "gate_model_id", "local-gate") };
  assert.deepEqual(pinned.override, { model_backend: "acp:a", gate_model_id: "local-gate" });
  assert.deepEqual(roomOverride(state, pinned, "model_backend", "acp:a"), pinned.override);
  assert.deepEqual(roomOverride(state, pinned, "model_backend", "acp:b"), { model_backend: "acp:b" });
  assert.deepEqual(roomOverride(state, pinned, "model_backend", ""), {});
  state.config = withDefaults(state, "acp:b", defaults(state, "acp:b"));
  assert.equal(backendOf(state, follower), "acp:b");
  assert.equal(backendOf(state, pinned), "acp:a");
  assert.equal(local(pinned), true);
  assert.equal(local(follower), false);
});

test("changing a model clears only its own effort", () => {
  const state = example();
  const room = { override: { model_backend: "acp:b", model_id: "custom", model_effort: "high", gate_model_id: "other", gate_model_effort: "low" } };
  assert.deepEqual(roomOverride(state, room, "gate_model_id", ""), {
    model_backend: "acp:b", model_id: "custom", model_effort: "high",
  });
  assert.deepEqual(roomOverride(state, room, "model_id", ""), { model_backend: "acp:b", gate_model_id: "other", gate_model_effort: "low" });
  assert.equal(room.override.model_effort, "high");
});

test("model names resolve within the selected instance, including automatic and saved selections", () => {
  const state = example();
  assert.deepEqual(backendList(state).map(h => h.id), ["acp:a", "acp:b"]);
  assert.equal(modelName(state, "acp:a", ""), "A model");
  assert.equal(modelName(state, "acp:b", "common"), "B model");
  assert.equal(modelName(state, "acp:b", "retired"), "retired");
  assert.equal(modelName(state, "acp:absent", ""), "默认模型");
});
