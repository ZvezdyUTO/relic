import { current, request, run } from "../api.js";
import { $, feedback, formData, onSubmit } from "../dom.js";
import { confirmAction } from "../controls.js";
import { confirmSwitch, options } from "./harness-board.js";
import { local, primary, withDefaults } from "./harness-routing.js";

const templates = [
  ["Antigravity", "agy", "agy", "acp --sandbox"],
  ["Codex ACP", "codex", "npx", "-y @agentclientprotocol/codex-acp"],
  ["Claude Code", "claude", "npx", "-y @agentclientprotocol/claude-agent-acp"],
  ["Gemini CLI", "gemini", "gemini", "--experimental-acp"],
  ["自定义 ACP", "custom", "", ""],
];
const choices = templates.map(([name, id]) => ({ id, name }));
const limits = ["session_max_turns", "session_idle_sec", "max_sessions"];

function preset(s, template) {
  const [title, slug, command, args] = templates.find(t => t[1] === template);
  const list = s.models.config.harnesses;
  let id = slug, name = title;
  for (let i = 2; list.some(h => h.id === id || h.name === name); i++) {
    id = slug + "-" + i;
    name = title + " " + i;
  }
  return { id, name, command, args, enabled: true, transport: "stdio", session_mode: "persistent",
    session_max_turns: 24, session_idle_sec: 1800, max_sessions: 16 };
}

async function probe(s, item) {
  const result = await request("harness/test", { scope: s, body: item });
  if (!result.ok) throw Error("测试失败 · " + result.error);
  return result;
}

function report(result) {
  return "测试通过 · ACP 握手 " + result.latency_ms + " ms · 发现 " + (result.catalog.models?.length || 0) + " 个模型 · 临时进程已退出";
}

export function initEditor(s, { paint, save, connect, paintDefaults }) {
  const form = $("dt-editor");
  const first = $("dt-first-template"), template = $("dt-template"), instance = $("dt-instance");
  const command = $("dt-first-command"), args = $("dt-first-params");
  const fields = form.elements;
  let original, revision;
  options(first, choices, "agy");
  options(template, choices, "agy");
  const firstInput = () => ({ ...preset(s, first.value), command: command.value.trim(), args: args.value.trim() });
  const invalidate = () => {
    s.setupProbe = null;
    feedback("dt-first-report");
    if (s.models && !s.models.config.harnesses.length) paintDefaults();
  };
  first.onchange = () => {
    const item = preset(s, first.value);
    command.value = item.command;
    args.value = item.args;
    invalidate();
  };
  command.oninput = args.oninput = invalidate;
  async function testSetup(item) {
    feedback("dt-first-report", "正在测试连接…");
    const result = await probe(s, item);
    if (JSON.stringify(item) !== JSON.stringify(firstInput()) || s.models.config.harnesses.length) return false;
    s.setupProbe = { ...result, item };
    paintDefaults();
    feedback("dt-first-report", report(result), "good");
    return true;
  }
  $("dt-first-test").onclick = () => run(s, $("rd-tools"), "dt-first-report", async () => {
    if (command.reportValidity()) await testSetup(firstInput());
  });
  $("dt-join").onclick = () => run(s, $("rd-tools"), "dt-first-report", async () => {
    if (!command.reportValidity() || s.models.config.harnesses.length) return;
    const item = firstInput();
    if (JSON.stringify(s.setupProbe?.item) !== JSON.stringify(item) && !await testSetup(item)) return;
    const state = s.models, backend = "acp:" + item.id;
    const values = {};
    for (const key of ["gate", "reply"]) {
      values[key] = $("dt-" + key + "-m").value;
      values[key + "_effort"] = $("dt-" + key + "-e").value;
    }
    const config = withDefaults(state, backend, values);
    config.harnesses.push(item);
    const followers = state.rooms.filter(r => !local(r));
    const preview = { config, runtime: { harnesses: [{ id: item.id, catalog: s.setupProbe.catalog }] } };
    const from = primary(state) || (state.api.ready ? "openai" : "");
    if (!await confirmSwitch(s, from, backend, followers, { global: true, preview })) return;
    if (state !== s.models || JSON.stringify(item) !== JSON.stringify(firstInput())) return;
    if (await save(config, "dt-first-report")) await connect(item.id);
  });

  function read() {
    const data = formData("dt-editor");
    for (const key of limits) data[key] = Number(data[key]);
    return { ...data, enabled: fields.enabled.checked, id: original?.id || preset(s, template.value).id, transport: "stdio" };
  }
  function changed() {
    const item = read();
    $("dt-limits").hidden = item.session_mode !== "persistent";
    const restart = original && ["command", "args", "session_mode"].some(k => original[k] !== item[k]);
    $("dt-impact").textContent = restart ? "启动命令、参数或会话方式已修改。保存将回收此实例的现有会话。" : "";
    s.harnessDirty = !original || Object.keys(item).some(k => original[k] !== item[k]);
    feedback("dt-report");
  }
  function edit(id) {
    const config = s.models.config;
    revision = config.rev;
    original = config.harnesses.find(h => h.id === id);
    const list = [...config.harnesses];
    if (!original) list.push({ id: "", name: "新实例" });
    options(instance, list, original?.id);
    const item = original || preset(s, template.value);
    for (const [key, value] of Object.entries(item)) {
      if (key === "enabled") fields.enabled.checked = value;
      else if (fields.namedItem(key)) fields.namedItem(key).value = value;
    }
    $("dt-template-row").hidden = !!original;
    $("dt-delete").hidden = !original;
    $("dt-limits").open = false;
    form.hidden = false;
    paint();
    changed();
    fields.namedItem("name").focus({ preventScroll: true });
    form.scrollIntoView({ block: "nearest" });
  }
  function close() {
    s.harnessDirty = false;
    form.hidden = true;
    original = null;
    paint();
  }
  $("dt-new").onclick = () => { template.value = "agy"; edit(""); };
  $("dt-config").onclick = () => {
    const item = s.models.config.harnesses.find(h => "acp:" + h.id === primary(s.models));
    edit((item || s.models.config.harnesses[0]).id);
  };
  $("dt-dismiss").onclick = close;
  template.onchange = () => edit("");
  form.oninput = e => { if (e.target !== instance && e.target !== template) changed(); };
  instance.onchange = async () => {
    const next = instance.value;
    instance.value = original?.id || "";
    if (s.harnessDirty && !await confirmAction("当前进程草稿尚未保存。", {
      title: "放弃草稿并切换实例？", confirmLabel: "放弃草稿", signal: s.controller.signal,
    })) return;
    edit(next);
  };
  function validated() {
    if ([...form.elements].some(el => !el.validity?.valid && el.closest("#dt-limits"))) $("dt-limits").open = true;
    return form.reportValidity();
  }
  form.noValidate = true;
  $("dt-probe").onclick = () => run(s, form, "dt-report", async () => {
    if (!validated()) return;
    feedback("dt-report", "正在测试草稿…");
    const captured = read();
    const result = await probe(s, captured);
    if (JSON.stringify(captured) !== JSON.stringify(read())) return;
    feedback("dt-report", report(result), "good");
  });
  async function persist(remove) {
    if (!current(s) || s.harnessBusy || (!remove && !validated())) return;
    const item = read();
    const config = structuredClone(s.models.config);
    if (config.rev !== revision) return feedback("dt-report", "配置已变更，请取消编辑后重新打开。", "err");
    if (!remove && (!item.name || !item.command || config.harnesses.some(h => h.id !== item.id && h.name === item.name))) {
      return feedback("dt-report", "请填写唯一的名称和有效的启动命令。", "err");
    }
    const target = "acp:" + item.id;
    const used = Object.values(config.routing).some(slot => slot.backend === target)
      || s.models.rooms.some(r => r.override.model_backend === target);
    if (used && (remove || !item.enabled)) return feedback("dt-report", "此实例仍被路由或群聊使用，请先调整对应绑定。", "err");
    if (remove) {
      if (!await confirmAction("将移除“" + original.name + "”并回收它的会话。", {
        title: "删除 Harness 实例", confirmLabel: "删除", signal: s.controller.signal,
      })) return;
      config.harnesses = config.harnesses.filter(h => h.id !== original.id);
      if (config.defaults) delete config.defaults[original.id];
    } else if (original) {
      Object.assign(config.harnesses.find(h => h.id === item.id), item);
    } else {
      config.harnesses.push(item);
      config.defaults ||= {};
      config.defaults[item.id] = { gate: "", reply: "", gate_effort: "", reply_effort: "" };
    }
    if (!await save(config, "dt-report")) return;
    close();
    feedback("dt-result", remove ? "实例已删除。" : "已保存 " + item.name + " 的进程配置。", "good");
    if (!remove && item.enabled) await connect(item.id);
  }
  onSubmit("dt-editor", () => persist(false));
  $("dt-delete").onclick = () => persist(true);
  $("dt-test").onclick = () => run(s, $("dt-main"), "dt-result", async () => {
    const item = s.models.config.harnesses.find(h => "acp:" + h.id === primary(s.models));
    feedback("dt-result", "正在测试连接…");
    const result = await probe(s, item);
    paint();
    feedback("dt-result", report(result), "good");
  });
  s.initSetup = first.onchange;
}
