import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { confirmAction } from "../relic/web/static/js/controls.js";

let dialog;
function element() {
  return {
    children: [],
    append(...nodes) { this.children.push(...nodes); },
    setAttribute() {},
    showModal() { this.open = true; },
    close(value) {
      if (!this.open) return;
      this.open = false;
      this.returnValue = value;
      queueMicrotask(() => this.onclose());
    },
    remove() { dialog = null; },
  };
}
beforeEach(() => {
  dialog = null;
  globalThis.document = {
    createElement: element, createElementNS: element,
    body: { append(node) { dialog = node; } },
  };
});

test("only the explicit action accepts, and simultaneous prompts cannot both accept", async () => {
  const first = confirmAction("切换模型？", { confirmLabel: "确认切换" });
  const [, , actions] = dialog.children;
  assert.equal(actions.children[0].autofocus, true);
  assert.equal(actions.children[1].textContent, "确认切换");
  assert.equal(await confirmAction("清空记录？"), false);
  actions.children[1].onclick();
  assert.equal(await first, true);
  assert.equal(dialog, null);

  const second = confirmAction("清空记录？");
  dialog.close();
  assert.equal(await second, false);
  assert.equal(dialog, null);
});

test("changing sessions cancels open prompts, including a pending close event", async () => {
  const controller = new AbortController();
  const result = confirmAction("重启？", { signal: controller.signal });
  dialog.children.at(-1).children[1].onclick();
  controller.abort();
  assert.equal(await result, false);
  assert.equal(await confirmAction("重启？", { signal: controller.signal }), false);
  assert.equal(dialog, null);

  const next = new AbortController();
  const pending = confirmAction("删除？", { signal: next.signal });
  next.abort();
  assert.equal(await pending, false);
  assert.equal(dialog, null);
});
