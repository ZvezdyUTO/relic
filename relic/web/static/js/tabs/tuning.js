import { $, button, icon, node, toggle } from "../dom.js";
import { createPokeCard, describePokeChange, pokeChanges } from "./poke.js";
import { ruleDefaults } from "./settings-draft.js";

const INTERVAL = "proactive_interval";
const POKE = "poke_policy";
export const MAX_INTERVAL = 604800;
const COOLDOWN = "text_cooldown_sec";
const RECENT = "text_avoid_recent_count";
export const MAX_COOLDOWN = 30 * 86400;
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
  ["book", "原话复用", "同一会话内生效 · 不影响表情包", [
    [COOLDOWN, "原话冷却时间", "0 秒关闭冷却和条数限制，最长 30 天"],
    [RECENT, "原话避重条数", "避开最近发过的原话，填 0 只看时间"],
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
labels.set(POKE, "被戳反应");
export const ruleOverrideCount = overrides => Object.keys(overrides || {}).filter(key => labels.has(key)).length;
const unit = key => key === "hourly_chat_bubbles" || key === RECENT ? "条" : "轮";
const percent = value => Number((value * 100).toFixed(2));
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const base = (state, key) => ruleDefaults(state, key)[key];

function duration(seconds) {
  if (!seconds) return "关闭";
  const parts = [];
  for (const [size, label] of [[86400, "天"], [3600, "小时"], [60, "分钟"], [1, "秒"]]) {
    if (seconds >= size) parts.push(Math.floor(seconds / size) + " " + label);
    seconds %= size;
  }
  return parts.join(" ");
}

function display(key, value) {
  if (key === COOLDOWN) return duration(value);
  if (key === RECENT) return value + " 条";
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
function globalEdit(state, key, value) {
  const previous = base(state, key);
  const nextValue = key === POKE ? { ...previous, ...value } : value;
  const removed = Object.entries(state.group_policies)
    .filter(([, overrides]) => Object.hasOwn(overrides, key))
    .map(([id, overrides]) => [id, overrides[key]]);
  return (target, undo = false) => {
    ruleDefaults(target, key)[key] = structuredClone(undo ? previous : nextValue);
    for (const [id, original] of removed) {
      const next = { ...group(target, id) };
      if (undo) next[key] = structuredClone(original);
      else delete next[key];
      putGroup(target, id, next);
    }
  };
}

export function initTuning(s, { changed, savePolicy, supportsPoke = !!s.state.poke_policy }) {
  const root = $("tuning");
  const cards = node("div", null, "tc-grid");
  const footer = node("div", null, "tc-footer");
  const locate = button("定位当前群", null, "bare");
  locate.id = "locateRoom";
  locate.hidden = true;
  const feedback = node("span", "", "tc-status");
  feedback.setAttribute("role", "status");
  const revert = button("回退", undoChange, "thin");
  const dialog = node("dialog", null, "tc-dialog");
  dialog.setAttribute("aria-labelledby", "tc-question");
  feedback.hidden = revert.hidden = true;
  footer.append(locate, feedback, revert);
  s.controller.signal.addEventListener("abort", () => dialog.close(), { once: true });

  let room = "", undo = null;
  const refresh = [];
  const intervals = new Map();
  const global = key => base(s.state, key);
  const own = () => group(s.state, room);
  const effective = key => room ? own()[key] ?? global(key) : global(key);

  function resetUndo() {
    undo = null;
    revert.hidden = true;
  }

  function paint(id, message = "", invalid = false) {
    if (id !== room && undo?.room) resetUndo();
    room = id;
    for (const update of refresh) update();
    revert.hidden = !undo || undo.room !== room;
    refreshStatus(message, invalid);
  }

  function refreshStatus(message = "", invalid = false) {
    if (s.safetyStale) {
      message = "正在同步最新保险状态…";
      invalid = true;
    }
    feedback.classList.toggle("tc-error", invalid);
    feedback.textContent = message;
    feedback.hidden = !message;
  }

  function changeGroup(next, message) {
    undo = { room, previous: own() };
    putGroup(s.state, room, next);
    changed();
    paint(room, message);
  }

  async function undoChange() {
    if (!undo || undo.room !== room) return;
    const last = undo;
    if (room) {
      putGroup(s.state, room, last.previous);
      changed();
    } else if (!await savePolicy(state => last.apply(state, true)) || s.controller.signal.aborted) return;
    resetUndo();
    paint(room);
  }

  function confirmGlobal(changes, label) {
    const heading = node("h2", "是否确认修改全局设置？");
    heading.id = "tc-question";
    const diffs = changes.map(([key, value]) => {
      const diff = node("div", null, "tc-diff");
      diff.append(node("strong", labels.get(key)));
      if (key === POKE) diff.append(node("b", describePokeChange(global(key), value)));
      else diff.append(node("span", display(key, global(key))), node("span", "→"), node("b", display(key, value)));
      return diff;
    });
    const poke = changes.some(([key]) => key === POKE);
    const confirmedBases = changes.map(([key]) => structuredClone(global(key)));
    if (poke) {
      // 等待单群保存时仍可能同步远端设置，只提交用户确认过的字段。
      changes = changes.map(([key, value]) => [key, key === POKE ? pokeChanges(global(key), value) : value]);
      const count = Object.values(s.state.group_policies).filter(group => Object.hasOwn(group, POKE)).length;
      diffs.push(node("p", count
        ? `将更新全局被戳反应，清除 ${count} 个群的独立被戳设置，让它们重新跟随全局。其他群聊规则保持不变。`
        : "将更新所有群聊的默认被戳反应。其他群聊规则保持不变。"));
    }
    const actions = node("div", null, "actions");
    const cancel = button(poke ? "继续编辑" : "回退", () => dialog.close());
    cancel.autofocus = true;
    const confirm = button("应用到全部群聊", async () => {
      dialog.close();
      // persist 先编辑等待单群保存后的副本，成功后才回写页面，两次共用第一份快照。
      let edits;
      const apply = (target, undo) => {
        if (!edits) {
          for (let i = 0; i < changes.length; i++) {
            const [key, value] = changes[i];
            const prev = confirmedBases[i];
            const current = base(target, key);
            if (key === POKE) {
              const conflicted = Object.keys(value).some(
                field => !same(current[field], prev[field]) && !same(current[field], value[field])
              );
              if (conflicted) throw Error("其他页面已修改同一全局被戳设置，请核对最新内容后再重新确认保存。");
            } else if (!same(current, prev) && !same(current, value)) {
              throw Error("其他页面已修改该全局设置，请核对最新内容后再重新确认保存。");
            }
          }
          edits = changes.map(([key, value]) => globalEdit(target, key, value));
        }
        edits.forEach(edit => edit(target, undo));
      };
      if (!await savePolicy(apply) || s.controller.signal.aborted) return;
      undo = { room: "", apply };
      paint(room, label + "已同步到全部群聊");
    }, "primary");
    actions.append(cancel, confirm);
    dialog.replaceChildren(heading, ...diffs, actions);
    dialog.showModal();
  }

  function editPolicy(changes, label, reset = false) {
    if (!reset && changes.every(([key, value]) => same(effective(key), value))) return paint(room);
    if (!room) {
      paint(room);
      return confirmGlobal(changes, label);
    }
    const next = { ...own() };
    for (const [key, value] of changes) {
      if (reset || same(global(key), value) || (key === NOTICE && !value)) delete next[key];
      else next[key] = value;
    }
    const custom = changes.some(([key]) => Object.hasOwn(next, key));
    changeGroup(next, label + (custom ? "已单独设置" : "已恢复全局值"));
  }

  function edit(key, value, reset = false) {
    editPolicy([[key, value]], labels.get(key), reset);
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
    } else if (key === COOLDOWN) {
      number(0, MAX_COOLDOWN, 1, "秒");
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
    if (rows.some(([key]) => key === COOLDOWN)) {
      const info = node("div", null, "tc-reuse");
      const summary = node("small");
      const preset = button("小语料 · 10 分钟 / 0 条", () => {
        editPolicy([[COOLDOWN, 600], [RECENT, 0]], "原话复用规则");
      }, "thin");
      refresh.push(() => {
        card.hidden = s.saved?.reply_mode === "ai";
        const seconds = effective(COOLDOWN), count = effective(RECENT);
        summary.textContent = seconds === 0 ? "已关闭原话冷却，最近条数不生效。"
          : "同一句话至少间隔 " + duration(seconds) + (count ? "，还要避开最近 " + count + " 条。" : "就能再次使用。");
        preset.disabled = seconds === 600 && count === 0;
      });
      info.append(summary, preset);
      card.append(info);
    }
    cards.append(card);
  }
  root.replaceChildren(cards);
  if (supportsPoke) {
    const poke = createPokeCard(s, {
      duration, edit: (value, reset) => edit(POKE, value, reset),
    });
    refresh.push(() => poke.paint(room, effective(POKE), !!room && Object.hasOwn(own(), POKE)));
    root.append(poke.card);
  }
  root.append(footer, dialog);
  return { paint, resetUndo, refreshStatus };
}
