import { $, button, icon, node, toggle } from "../dom.js";
import { paintRoomModels } from "./models.js";

const INTERVAL = "proactive_interval";
export const MAX_INTERVAL = 604800;
const PROB = "direct_reply_prob";
const NOTICE = "rate_limit_notice";
const sections = [
  ["talk", "回复行为", "每轮 1–8 条 · 句间 0–60 秒", [
    [PROB, "定向回复概率", "被 @ 或引用时"],
    ["bubble_range", "每轮连发条数", ""],
    ["bubble_delay_range", "句间随机间隔", ""],
    [INTERVAL, "主动插话间隔", "按此间隔打包判断 · 最短 30 秒"],
    ["mention_suppress_enabled", "高频 @ 抑频", "频繁被 @ 时减少主动插话"],
  ]],
  ["clock", "小时限流", "滚动 60 分钟 · 0 表示不限", [
    ["hourly_chat_turns", "回复总轮数", "包含主动插话"],
    ["hourly_proactive_turns", "主动插话轮数", ""],
    ["hourly_chat_bubbles", "消息总条数", "连发逐条计数"],
    ["hourly_direct_exempt", "被 @ 时豁免", "跳过单群和全局小时上限"],
    [NOTICE, "限流提示语", "被 @ 时每分钟最多发一次"],
  ]],
];
const labels = new Map(sections.flatMap(section => section[3]));
const unit = key => key === "hourly_chat_bubbles" ? "条" : "轮";
const percent = value => Number((value * 100).toFixed(2));
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const base = (state, key) => key === INTERVAL ? state[key] : state.reply_policy[key];

function display(key, value) {
  if (key === PROB) return percent(value) + "%";
  if (key === INTERVAL) return value ? value + " 秒" : "关闭";
  if (key === NOTICE) return value || "保持静默";
  if (Array.isArray(value)) return value.join("–") + (key === "bubble_range" ? " 条" : " 秒");
  if (typeof value === "boolean") return value ? "开启" : "关闭";
  return value ? value + " " + unit(key) : "不限";
}

function group(state, id) {
  return Object.hasOwn(state.group_policies, id) ? state.group_policies[id] : {};
}

function putGroup(state, id, overrides) {
  if (!Object.keys(overrides).length) {
    delete state.group_policies[id];
    return;
  }
  // Webhook 会话 ID 也可能与 Object.prototype 的属性同名。
  Object.defineProperty(state.group_policies, id, {
    value: overrides, writable: true, configurable: true, enumerable: true,
  });
}

// 仅记录被覆盖的字段，回退时不触碰白名单、回复开关或其他设置。
function globalEdit(state, key, value, clearAll) {
  const previous = key && base(state, key);
  const removed = [];
  for (const [id, overrides] of Object.entries(state.group_policies)) {
    const fields = Object.entries(overrides).filter(([name]) => clearAll || name === key);
    if (fields.length) removed.push([id, Object.fromEntries(fields)]);
  }
  return (target, undo = false) => {
    if (key) (key === INTERVAL ? target : target.reply_policy)[key] = structuredClone(undo ? previous : value);
    for (const [id, fields] of removed) {
      const next = { ...group(target, id) };
      if (undo) Object.assign(next, structuredClone(fields));
      else for (const name of Object.keys(fields)) delete next[name];
      putGroup(target, id, next);
    }
  };
}

export function initTuning(s, { changed, savePolicy }) {
  const root = $("tuning");
  const cards = node("div", null, "tc-grid");
  const footer = node("div", null, "tc-footer");
  const locate = button("定位当前群", null, "bare");
  locate.id = "locateRoom";
  locate.hidden = true;
  const feedback = node("span", "", "tc-status");
  feedback.setAttribute("role", "status");
  const clear = button("", () => room ? changeGroup({}, "本群已恢复全局设置") : confirmGlobal(), "bare");
  const revert = button("回退", undoChange, "thin");
  const dialog = node("dialog", null, "tc-dialog");
  dialog.setAttribute("aria-labelledby", "tc-question");
  footer.append(locate, feedback, clear, revert);
  const models = node("div", null, "tc-models");
  root.replaceChildren(cards, models, footer, dialog);
  s.controller.signal.addEventListener("abort", () => dialog.close(), { once: true });

  let room = "", undo = null;
  const refresh = [];
  const intervals = new Map();
  const global = key => base(s.state, key);
  const own = () => group(s.state, room);
  const effective = key => room ? own()[key] ?? global(key) : global(key);
  const count = () => s.rooms.size;

  function resetUndo() {
    undo = null;
    revert.hidden = true;
  }

  function paint(id, message = "", invalid = false) {
    if (id !== room && undo?.room) resetUndo();
    room = id;
    for (const update of refresh) update();
    paintRoomModels(s, models, room ? own() : null, ({ backend, model, effort }) => {
      if (id !== room) return;
      const next = { ...own() };
      for (const [key, value] of Object.entries({ model_backend: backend, model_id: model, model_effort: effort })) {
        if (value) next[key] = value;
        else delete next[key];
      }
      if (!backend) return changeGroup(next, "本群已继承全局路由");
      undo = { room, rev: s.rev, previous: own() };
      putGroup(s.state, room, next);
      changed();
      clear.hidden = revert.hidden = false;
      refreshStatus();
    });
    const custom = Object.keys(own()).length;
    clear.hidden = room ? !custom : !Object.keys(s.state.group_policies).length;
    clear.textContent = room ? "恢复本群全部设置" : "统一所有参数";
    revert.hidden = !undo || undo.room !== room || undo.rev !== s.rev;
    refreshStatus(message, invalid);
  }

  function refreshStatus(message = "", invalid = false) {
    feedback.classList.toggle("tc-error", invalid);
    feedback.classList.toggle("tc-done", !!message && !invalid);
    if (message) {
      feedback.textContent = !s.saved.live_reply ? message + " · 保险已开启，全部静默" : message;
    } else if (s.safetyStale) {
      feedback.textContent = "其他页面修改了全局保险，请刷新后继续操作。";
    } else if (!s.saved.live_reply) {
      feedback.replaceChildren(icon("shield"), "保险已开启，所有群和私聊均不回复。群开关和参数在解除后生效。");
    } else if (room) {
      feedback.replaceChildren(node("span", "开启回复", "tc-allow"), node("span", "禁止回复", "tc-block"));
      const custom = Object.keys(own()).length;
      if (custom) feedback.append(node("span", custom + " 项单独设置", "tc-custom"));
    } else {
      feedback.textContent = "确认修改后，全部 " + count() + " 个群将同步该项参数，回复开关保持不变。";
    }
  }

  function changeGroup(next, message) {
    undo = { room, rev: s.rev, previous: own() };
    putGroup(s.state, room, next);
    changed();
    paint(room, message);
  }

  async function undoChange() {
    if (!undo || undo.room !== room || undo.rev !== s.rev) return;
    const last = undo;
    if (room) {
      putGroup(s.state, room, last.previous);
      changed();
    } else if (!await savePolicy(state => last.apply(state, true)) || s.controller.signal.aborted) return;
    resetUndo();
    paint(room, "已回退上次修改");
  }

  function confirmGlobal(key, value) {
    const overrides = Object.values(s.state.group_policies);
    const affected = overrides.filter(ov => !key || Object.hasOwn(ov, key)).length;
    const heading = node("h2", key ? "是否确认修改全局设置？" : "是否确认统一所有参数？");
    heading.id = "tc-question";
    dialog.replaceChildren(heading);
    if (key) {
      const diff = node("div", null, "tc-diff");
      diff.append(node("strong", labels.get(key)), node("span", display(key, global(key))),
        node("span", "→"), node("b", display(key, value)));
      dialog.append(diff);
    }
    const detail = node("p");
    const all = node("input");
    all.type = "checkbox";
    const describe = () => {
      const total = all.checked || !key;
      detail.textContent = "全部 " + count() + " 个群将" + (total ? "使用全局参数" : "采用此值") + "。"
        + (total || affected ? "将覆盖 " + (total ? overrides.length : affected) + " 个群的单独设置。" : "")
        + (total && overrides.some(ov => ov.model_backend || ov.model_id || ov.model_effort) ? "也会清除各群的模型覆盖。" : "")
        + "各群的回复开关保持不变。";
    };
    describe();
    dialog.append(detail);
    if (key && overrides.some(ov => Object.keys(ov).some(name => name !== key))) {
      const option = node("label", null, "check");
      option.append(all, "同时用全局值覆盖其他单独设置");
      all.onchange = describe;
      dialog.append(option);
    }
    const actions = node("div", null, "actions");
    const cancel = button("回退", () => dialog.close());
    cancel.autofocus = true;
    const confirm = button("确认并应用到全部群聊", async () => {
      const apply = globalEdit(s.state, key, value, !key || all.checked);
      dialog.close();
      if (!await savePolicy(state => apply(state)) || s.controller.signal.aborted) return;
      undo = { room: "", rev: s.rev, apply };
      paint(room, (labels.get(key) || "全部参数") + "已同步到全部群聊");
    }, "primary");
    actions.append(cancel, confirm);
    dialog.append(actions);
    dialog.showModal();
  }

  function edit(key, value, reset = false) {
    if (!reset && same(effective(key), value)) return paint(room);
    if (!room) {
      paint(room);
      return confirmGlobal(key, value);
    }
    const next = { ...own() };
    const inherit = reset || same(global(key), value) || (key === NOTICE && !value);
    if (inherit) delete next[key];
    else next[key] = value;
    changeGroup(next, labels.get(key) + (inherit ? "已恢复全局值" : "已单独设置"));
  }

  function control(key, field) {
    const label = labels.get(key);
    const read = () => effective(key);
    const inputs = [];
    function number(min, max, step, suffix, side) {
      const box = node("label", null, "tc-box");
      const input = node("input");
      input.setAttribute("aria-label", (side === 0 ? "最小" : side === 1 ? "最大" : "") + label);
      Object.assign(input, { type: "number", min, max, step });
      input.onchange = () => {
        if (!input.validity.valid || input.value === "") {
          return paint(room, label + "需在 " + min + "–" + max + " 之间，已恢复原值", true);
        }
        const n = input.valueAsNumber;
        if (side === undefined) return edit(key, key === PROB ? Math.round(n * 100) / 10000 : n);
        const range = [...read()];
        range[side] = n;
        if (range[0] > range[1]) return paint(room, "最小值不能高于最大值，已恢复原值", true);
        edit(key, range);
      };
      inputs.push(input);
      box.append(input);
      if (suffix) box.append(node("span", suffix));
      field.append(box);
      refresh.push(() => {
        const x = read();
        const next = key === PROB ? percent(x) : side === undefined ? x : x[side];
        if (input.valueAsNumber !== next) input.value = next;
      });
      return box;
    }
    if (key === NOTICE) {
      const text = node("input");
      Object.assign(text, { type: "text", maxLength: 200, placeholder: "保持静默" });
      text.setAttribute("aria-label", label);
      text.onchange = () => edit(key, text.value.trim());
      inputs.push(text);
      field.append(text);
      refresh.push(() => { text.value = read(); });
    } else if (key === PROB) {
      const slider = node("input");
      Object.assign(slider, { type: "range", min: 0, max: 100, step: 1 });
      slider.setAttribute("aria-label", "调节定向回复概率");
      field.append(slider);
      number(0, 100, 0.01, "%");
      slider.oninput = () => { inputs[0].value = slider.value; };
      slider.onchange = () => edit(key, slider.valueAsNumber / 100);
      inputs[0].oninput = () => { slider.value = inputs[0].value; };
      refresh.push(() => { slider.value = percent(read()); });
    } else if (key === "bubble_range" || key === "bubble_delay_range") {
      const delay = key === "bubble_delay_range";
      field.classList.add("tc-pair");
      number(delay ? 0 : 1, delay ? 60 : 8, delay ? 0.01 : 1, "", 0);
      field.append(node("span", "–"));
      number(delay ? 0 : 1, delay ? 60 : 8, delay ? 0.01 : 1, "", 1);
      field.append(node("span", delay ? "秒" : "条"));
    } else if (key === INTERVAL || key === "hourly_direct_exempt" || key === "mention_suppress_enabled") {
      const active = toggle(label, false, checked => {
        if (key !== INTERVAL) return edit(key, checked);
        if (!checked) intervals.set(room, read());
        edit(key, checked ? intervals.get(room) || global(key) || 30 : 0);
      });
      if (key === INTERVAL) {
        const box = number(30, MAX_INTERVAL, 1, "秒");
        const off = node("span", "已关闭");
        field.append(off);
        refresh.push(() => { box.hidden = inputs[0].disabled = !read(); off.hidden = !!read(); });
      }
      field.append(active);
      refresh.push(() => { active.checked = !!read(); });
    } else {
      const max = key === "hourly_chat_bubbles" ? 3000 : 1000;
      const step = n => {
        const b = button(n < 0 ? "−" : "+", () => edit(key, read() + n));
        b.setAttribute("aria-label", (n < 0 ? "减少" : "增加") + label);
        refresh.push(() => { b.disabled = n < 0 ? read() === 0 : read() === max; });
        return b;
      };
      field.classList.add("tc-step");
      field.append(step(-1));
      number(0, max, 1, unit(key));
      field.append(step(1));
    }
    for (const input of inputs) input.onkeydown = event => {
      if (event.key === "Enter" && !event.isComposing) {
        event.preventDefault();
        input.blur();
      }
    };
  }

  for (const [glyph, title, note, rows] of sections) {
    const card = node("section", null, "tc-card");
    const heading = node("div", null, "tc-head");
    const name = node("h2", title);
    name.prepend(icon(glyph));
    heading.append(name, node("small", note));
    card.append(heading);
    for (const [key, label, tip] of rows) {
      const row = node("div", null, "tc-row");
      row.dataset.parameter = key;
      const text = node("div", null, "tc-text");
      const hint = node("small", tip);
      const reset = button("", () => edit(key, global(key), true), "bare tc-reset");
      const field = node("div", null, "tc-control");
      field.setAttribute("role", "group");
      field.setAttribute("aria-label", label);
      text.append(node("span", label, "tc-label"), hint, reset);
      control(key, field);
      refresh.push(() => {
        const custom = room && Object.hasOwn(own(), key);
        reset.hidden = !custom;
        hint.hidden = custom || !tip;
        if (key === INTERVAL) hint.textContent = effective(key) ? tip : "仅回应 @ 和引用";
        if (custom) {
          const fallback = display(key, global(key));
          reset.replaceChildren(icon("sync"), node("span", "全局 " + fallback));
          reset.title = "恢复全局值 · " + fallback;
          reset.setAttribute("aria-label", "将" + label + "恢复为全局值 " + fallback);
        }
      });
      row.append(text, field);
      card.append(row);
    }
    cards.append(card);
  }
  return { paint, resetUndo, refreshStatus };
}
