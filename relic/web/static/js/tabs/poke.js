import { button, icon, node, toggle } from "../dom.js";

const MAX_STEPS = 20;
const MAX_SECONDS = 604800;
const MAX_TEXT = 200;
const scopes = { per_user: "按群友独立计数", per_room: "按整个群聊计数" };
const overflowModes = { clamp: "沿用最后一档", loop: "从第 1 档循环", silent: "保持静默" };
const fieldNames = {
  enabled: "启用被戳反应", scope: "计数方式", reset_sec: "计数重置时间",
  overflow_mode: "超过最大档位时", steps: "反应档位",
};
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const object = value => value !== null && typeof value === "object" && !Array.isArray(value);

function pokeStep(step) {
  return {
    preset_text: typeof step?.preset_text === "string" ? step.preset_text.trim() : "",
    call_model: step?.call_model ?? false,
    poke_back: step?.poke_back ?? false,
  };
}

export function pokePolicy(raw) {
  return {
    enabled: raw?.enabled ?? false,
    scope: raw?.scope ?? "per_user",
    reset_sec: raw?.reset_sec ?? 300,
    overflow_mode: raw?.overflow_mode ?? "clamp",
    steps: Array.isArray(raw?.steps) ? raw.steps.map(pokeStep) : [],
  };
}

// 档位按顺序执行，增删、移动和文案修改作为一个字段合并。
export function pokeChanges(base, value) {
  return Object.fromEntries(Object.entries(value).filter(([key, field]) => !same(field, base[key])));
}

export function pokePolicyError(value) {
  if (value == null) return "";
  if (!object(value)) return "被戳反应配置格式有误";
  const defaults = pokePolicy();
  if (Object.keys(value).some(key => !Object.hasOwn(defaults, key))) return "被戳反应配置包含未知字段";
  const { enabled, scope, reset_sec, overflow_mode, steps } = { ...defaults, ...value };
  if (typeof enabled !== "boolean") return "被戳反应开关须为布尔值";
  if (typeof scope !== "string" || !Object.hasOwn(scopes, scope)) return "被戳计数范围须为 per_user 或 per_room";
  if (!Number.isInteger(reset_sec) || reset_sec < 0 || reset_sec > MAX_SECONDS) {
    return `被戳计数重置时间需为 0–${MAX_SECONDS} 秒的整数`;
  }
  if (typeof overflow_mode !== "string" || !Object.hasOwn(overflowModes, overflow_mode)) {
    return "超过最大档位行为须为 clamp、loop 或 silent";
  }
  if (!Array.isArray(steps) || steps.length > MAX_STEPS) return `被戳反应档位最多 ${MAX_STEPS} 条`;
  const empty = pokeStep();
  for (const step of steps) {
    if (!object(step) || Object.keys(step).some(key => !Object.hasOwn(empty, key))) return "被戳反应档位格式有误";
    const { preset_text, call_model, poke_back } = { ...empty, ...step };
    if (typeof preset_text !== "string") return "被戳预定消息必须是文本";
    const text = preset_text.trim();
    const length = [...text].length;
    if (length > MAX_TEXT) return `被戳预定消息最多 ${MAX_TEXT} 字，当前 ${length} 字（按 Unicode 码点计数）`;
    if (/[\x00-\x08\x0b-\x1f\x7f]/.test(text)) return "被戳预定消息不得包含控制字符";
    if (typeof call_model !== "boolean") return "被戳请求模型开关须为布尔值";
    if (typeof poke_back !== "boolean") return "被戳戳回去开关须为布尔值";
  }
  return "";
}

export function describePokeChange(before, after) {
  const changes = [];
  if (before.enabled !== after.enabled) changes.push(after.enabled ? "启用" : "停用");
  if (before.scope !== after.scope) changes.push(scopes[after.scope]);
  if (before.reset_sec !== after.reset_sec) {
    changes.push(after.reset_sec ? `${after.reset_sec} 秒后重置` : "不自动重置");
  }
  if (before.overflow_mode !== after.overflow_mode) changes.push("超档时" + overflowModes[after.overflow_mode]);
  if (before.steps.length !== after.steps.length) changes.push(`${before.steps.length} 档 → ${after.steps.length} 档`);
  else if (!same(before.steps, after.steps)) changes.push("更新档位反应");
  return changes.join(" · ");
}

export function createPokeCard(s, { edit, duration }) {
  let room = "", effective = pokePolicy(), value = pokePolicy(), draft = null;
  s.pokeDirty = false;
  const card = node("section", null, "tc-card tc-poke");
  card.dataset.parameter = "poke_policy";
  const head = node("div", null, "tc-head");
  const title = node("h2", "被戳反应");
  title.prepend(icon("pulse"));
  const intro = node("div", null, "tc-text");
  intro.append(title, node("small", "按群独立计数，连续被戳按队列依次执行"));
  const source = node("div", null, "tc-text poke-source");
  const badge = node("span", null, "poke-badge");
  const reset = button("恢复全局值", () => edit(effective, true), "bare tc-reset");
  reset.prepend(icon("sync"));
  source.append(badge, reset);
  head.append(intro, source);
  const settings = node("div", null, "poke-settings");
  const enabled = toggle(fieldNames.enabled, false, checked => { value.enabled = checked; update(); });
  const scope = select("scope", scopes);
  const overflow = select("overflow_mode", overflowModes);
  const delay = node("label", null, "tc-box");
  const seconds = node("input");
  Object.assign(seconds, { type: "number", min: 0, max: MAX_SECONDS, step: 1, required: true });
  bindInput(seconds, fieldNames.reset_sec, () => { value.reset_sec = seconds.value === "" ? NaN : seconds.valueAsNumber; });
  delay.append(seconds, node("span", "秒"));
  const timing = node("small");
  settings.append(row(fieldNames.enabled, enabled), row(fieldNames.scope, scope),
    row(fieldNames.reset_sec, delay, timing), row(fieldNames.overflow_mode, overflow));

  const guide = node("div", null, "poke-guide");
  const webhook = node("small", 'Webhook 角色需由网关推送 event_type: "poke" 并支持 poke 回调动作。');
  guide.append(node("h3", fieldNames.steps), node("small", "每档可同时戳回去、发预定消息和请求模型。"),
    node("small", "预定消息可用 {count} 表示次数、{user} 表示群友昵称、{bot} 表示角色名。"), webhook);
  const empty = node("div", null, "poke-empty");
  const example = button("填入 3 档示例", () => {
    value.steps = [
      pokeStep({ poke_back: true, preset_text: "干嘛戳我呀" }),
      pokeStep({ poke_back: true, preset_text: "第 {count} 次了别戳啦！" }),
      pokeStep({ poke_back: true, call_model: true }),
    ];
    update();
  }, "thin");
  empty.append(node("small", "还没有档位，被戳时会保持静默。"), example);
  const steps = node("div", null, "poke-steps");
  const add = button("", () => {
    if (value.steps.length >= MAX_STEPS) return;
    value.steps.push(pokeStep());
    update();
  }, "thin poke-add");
  const error = node("small", null, "poke-error");
  error.setAttribute("role", "alert");
  const actions = node("div", null, "poke-actions");
  const notice = node("small");
  notice.setAttribute("role", "status");
  const discard = button("放弃", () => { draft = null; paint("", effective, false); }, "bare");
  const save = button("保存全局被戳设置", () => {
    if (draft && !room && !pokePolicyError(draft.value)) edit(pokePolicy(draft.value));
  }, "primary");
  actions.append(notice, discard, save);
  card.append(head, settings, guide, empty, steps, add, error, actions);

  function row(label, control, hint) {
    const item = node("div", null, "tc-row");
    const text = node("div", null, "tc-text");
    text.append(node("span", label, "tc-label"));
    if (hint) text.append(hint);
    const field = node("div", null, "tc-control");
    field.append(control);
    item.append(text, field);
    return item;
  }

  function select(key, options) {
    const el = node("select");
    el.setAttribute("aria-label", fieldNames[key]);
    for (const [id, text] of Object.entries(options)) el.append(Object.assign(node("option", text), { value: id }));
    el.onchange = () => { value[key] = el.value; update(); };
    return el;
  }

  function bindInput(input, label, read) {
    input.setAttribute("aria-label", label);
    input.oninput = () => { read(); update(false); };
    input.onchange = () => { read(); update(); };
    input.onkeydown = event => {
      if (event.key === "Enter" && !event.isComposing) {
        event.preventDefault();
        input.blur();
      }
    };
  }

  function stepRow() {
    let index;
    const item = node("div", null, "poke-step");
    const number = node("span", null, "poke-badge");
    const tools = node("div", null, "poke-tools");
    function action(glyph, offset) {
      const btn = button(glyph, () => {
        const [step] = value.steps.splice(index, 1);
        if (offset) value.steps.splice(index + offset, 0, step);
        update();
      }, offset ? "bare" : "danger");
      if (!offset) btn.append(icon("trash"));
      tools.append(btn);
      return btn;
    }
    const up = action("↑", -1), down = action("↓", 1), remove = action(null, 0);
    const choices = node("div", null, "poke-choices");
    function check(label, key) {
      const wrap = node("label", null, "check");
      const input = node("input");
      input.type = "checkbox";
      input.onchange = () => { value.steps[index][key] = input.checked; update(); };
      wrap.append(input, node("span", label));
      choices.append(wrap);
      return input;
    }
    const back = check("戳回去", "poke_back");
    const model = check("请求模型", "call_model");
    const mode = node("small");
    const silent = node("small", "此档位保持静默", "poke-silent");
    choices.append(mode, silent);
    const preset = node("input");
    Object.assign(preset, { type: "text", placeholder: "留空则不发预定消息，可用 {count} / {user}" });
    bindInput(preset, "预定消息", () => { value.steps[index].preset_text = preset.value; });
    item.append(number, tools, choices, preset);
    steps.append(item);
    function render(step, i) {
      if (index !== i) {
        index = i;
        const nth = `第 ${index + 1} 次`;
        number.textContent = nth;
        for (const [btn, label] of [[up, "上移"], [down, "下移"], [remove, "删除"]]) {
          btn.title = label + nth + "反应";
          btn.setAttribute("aria-label", btn.title);
        }
        back.setAttribute("aria-label", nth + "戳回去");
        model.setAttribute("aria-label", nth + "请求模型");
        preset.setAttribute("aria-label", nth + "预定消息");
      }
      up.disabled = index === 0;
      down.disabled = index === value.steps.length - 1;
      back.checked = step.poke_back;
      model.checked = step.call_model;
      mode.textContent = s.saved?.reply_mode === "ai" ? "AI 直回" : "挑原话";
      silent.hidden = !!(step.poke_back || step.call_model || step.preset_text.trim());
      if (preset.value !== step.preset_text) preset.value = step.preset_text;
    }
    return { item, preset, render };
  }

  const rows = [];
  function refresh() {
    const count = value.steps.length;
    if (!room) badge.textContent = value.enabled ? `已启用 · ${count} 档` : "未启用";
    enabled.checked = value.enabled;
    scope.value = value.scope;
    overflow.value = value.overflow_mode;
    const sec = value.reset_sec;
    if (Number.isFinite(sec) && seconds.valueAsNumber !== sec) seconds.value = sec;
    if (!Number.isFinite(sec) && seconds.value !== "") seconds.value = "";
    timing.textContent = !Number.isInteger(sec) || sec < 0 || sec > MAX_SECONDS ? "请输入 0–604800 秒的整数"
      : sec ? duration(sec) + "无新戳一戳后清零" : "不自动重置";
    webhook.hidden = s.bot?.platform !== "generic_webhook";
    empty.hidden = count > 0;
    // 增减档位时也保留已有节点，避免中断输入法或丢失 change 后的点击。
    while (rows.length > count) steps.removeChild(rows.pop().item);
    while (rows.length < count) rows.push(stepRow());
    rows.forEach((row, i) => row.render(value.steps[i], i));
    add.disabled = count >= MAX_STEPS;
    add.textContent = add.disabled ? `已达到 ${MAX_STEPS} 档上限` : `+ 添加第 ${count + 1} 次反应`;
    error.textContent = pokePolicyError(value);
    error.hidden = !error.textContent;
    actions.hidden = !draft;
    discard.hidden = save.hidden = !!room || !draft;
    save.disabled = !!error.textContent;
    notice.textContent = room ? "全局被戳设置有未保存的修改，切回全局可继续编辑。"
      : draft?.conflicts.length
        ? `以下设置有冲突：${draft.conflicts.map(key => fieldNames[key]).join("、")}。已保留本地草稿，请核对远端最新修改后再保存。`
        : "全局被戳设置尚未保存";
    if (s.pokeDirty !== !!draft) {
      s.pokeDirty = !!draft;
      s.updateDraft?.();
    }
  }

  function update(commit = true) {
    const next = pokePolicy(value);
    if (!room) {
      const base = draft?.base ?? pokePolicy(s.state.poke_policy);
      const conflicts = draft?.conflicts.filter(key => !same(next[key], base[key])) ?? [];
      draft = same(next, base) ? null : { base, value: next, conflicts };
    }
    refresh();
    if (room && commit && !error.textContent) edit(next);
  }

  function rebaseDraft() {
    if (!draft) return;
    const remote = pokePolicy(s.state.poke_policy);
    const local = pokeChanges(draft.base, draft.value);
    const merged = { ...remote, ...local };
    const conflicts = Object.keys(local).filter(key => !same(local[key], remote[key])
      && (draft.conflicts.includes(key) || !same(draft.base[key], remote[key])));
    draft = same(merged, remote) ? null : { base: remote, value: merged, conflicts };
  }

  function paint(id, policy, custom) {
    const editing = id && id === room ? rows.findIndex(({ preset }, i) =>
      preset === document.activeElement && preset.value !== effective.steps[i]?.preset_text) : -1;
    const editingSeconds = id && id === room && seconds === document.activeElement
      && seconds.value !== String(effective.reset_sec);
    const typedSeconds = editingSeconds ? seconds.value : "";
    room = id;
    effective = pokePolicy(policy);
    rebaseDraft();
    value = pokePolicy(!room && draft ? draft.value : effective);
    if (editing >= 0) {
      const text = rows[editing].preset.value;
      if (editing < value.steps.length) value.steps[editing].preset_text = text;
      else {
        // 远端删掉了正在输入的档位，只保留这条草稿，不恢复已删除的其他档位或动作。
        const count = value.steps.length;
        for (const row of rows.splice(count, editing - count)) steps.removeChild(row.item);
        value.steps.push({ ...pokeStep(), preset_text: text });
      }
    }
    if (editingSeconds) {
      value.reset_sec = typedSeconds === "" ? Number.NaN : Number(typedSeconds);
    }
    if (room) badge.textContent = custom ? "本群独立" : "跟随全局";
    reset.hidden = !room || !custom;
    refresh();
    if (editingSeconds) seconds.value = typedSeconds;
  }

  return { card, paint };
}
