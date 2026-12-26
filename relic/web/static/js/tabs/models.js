import { current, request, run } from "../api.js";
import { $, badge, dot, feedback, formData, node, onSubmit } from "../dom.js";

const presets = {
  stream_json: ["通用流式 JSON", "按行读写 JSON 事件，支持按群复用常驻进程。"],
  claude: ["Claude Code", "使用流式 JSON 输出，支持常驻会话和记忆恢复。"],
  codex: ["Codex CLI", "通过 exec 从标准输入读取提示，仅支持单次调用。"],
  gemini: ["Gemini CLI", "读取 JSON 格式的回复，仅支持单次调用。"],
  generic: ["自定义 CLI", "标准输入传入提示，标准输出返回文本。启动参数可用 {model} 和 {timeout}。"],
};
const stages = [
  ["primary", "主力", "优先调用主力模型。无可用候选时，按顺序尝试后续层级。"],
  ["fast", "快速", "缩短等待时间，快速重试选句。与主力同池时共享额度限制。"],
  ["backup", "备用", "主力与快速模型均不可用时，尝试备用模型。"],
  ["relay", "中继", "按配置顺序尝试兼容 API，所有候选仍需通过原话核对。"],
  ["local_match", "本地匹配", "直连请求没有可用模型候选时，从角色语料中匹配原话。"],
  ["random", "随机原句", "仅用于直连请求。本地匹配失败时，从非空语料库中抽取原句。"],
];
const persistent = (preset) => ["stream_json", "claude"].includes(preset);
const duration = (sec) => sec >= 3600 ? Math.floor(sec / 3600) + "h " + Math.floor(sec % 3600 / 60) + "m"
  : sec >= 60 ? Math.floor(sec / 60) + "m" : sec + "s";

function paintChain(s, tiers) {
  const chain = $("tierChain");
  stages.forEach(([id, title, help], index) => {
    const local = index >= 4;
    const routes = tiers.filter((t) => t.tier === id);
    const tripped = routes.filter((t) => t.circuit_open);
    const active = local || routes.length > 0;
    let card = chain.children[index]?.firstElementChild;
    if (!card) {
      const item = node("li");
      card = node("button");
      card.type = "button";
      card.setAttribute("aria-controls", "routeDetail");
      card.addEventListener("click", () => {
        s.stage = s.stage === id ? null : id;
        paintChain(s, s.runtime.tiers);
      });
      item.append(card);
      chain.append(item);
    }
    card.className = "route-step" + (active ? "" : " skip") + (tripped.length ? " tripped" : "");
    card.setAttribute("aria-pressed", String(s.stage === id));
    const label = node("span", null, "route-id");
    label.append(node("span", "①②③④⑤⑥"[index]), id);
    const type = local ? "LOCAL" : !active ? "跳过" : routes[0].kind === "cli_harness" ? "CLI" : "API";
    const kind = node("span", type, "route-kind");
    const heading = node("span", null, "row");
    heading.append(label, kind);
    const model = routes.map((t) => t.model || "CLI 默认模型").join(" → ");
    const pool = routes.map((t) => t.pool).join(" / ");
    const status = node("span", null, "route-status");
    if (tripped.length) {
      const minutes = Math.ceil(Math.max(...tripped.map((t) => t.circuit_remaining_sec)) / 60);
      status.append(dot("warn"), "熔断中 " + Math.max(1, minutes) + "m");
    } else {
      status.append(dot(active ? "good" : ""), local ? "角色语料" : pool || "未配置");
    }
    card.replaceChildren(heading, node("strong", model || title), status);
    card.title = [title, model, pool, help].filter(Boolean).join(" · ");
    if (s.stage === id) {
      const lines = [node("span", title + " · " + help)];
      if (!active) lines.push(node("span", "当前未配置，自动跳过。"));
      for (const r of routes) {
        const affected = (r.open_bots || []).map((b) => b.bot_name + " " + duration(Math.ceil(b.remaining_sec)));
        const reason = r.circuit_open ? " · " + r.circuit_reason + " · " + affected.join("、") : "";
        lines.push(node("span", (r.model || "CLI 默认模型") + " · 额度池 " + r.pool + " · 超时 " + r.timeout + "s" + reason, "num"));
      }
      $("routeDetail").replaceChildren(...lines);
    }
  });
  if (!s.stage) $("routeDetail").textContent = "点击层级查看详情。直连请求按顺序降级，主动插话在模型均不可用时保持静默。";
}

function paintWorkers(cfg, sessions) {
  $("workerPane").hidden = !(persistent(cfg.preset) && cfg.session_mode === "persistent") && !sessions.length;
  $("recycleWorkers").disabled = !sessions.length;
  $("workerCount").textContent = String(sessions.length);
  const rows = sessions.map((worker) => {
    const row = node("tr");
    const prefix = worker.bot_id + ":";
    const key = worker.session_key.startsWith(prefix) ? worker.session_key.slice(prefix.length) : worker.session_key;
    const state = node("td");
    const text = !worker.alive ? "已离线" : worker.resumed ? "已恢复记忆" : "常驻在线";
    state.append(node("span", text, "tag " + (worker.alive ? "good" : "warn")));
    row.append(node("td", worker.bot_name || worker.bot_id), node("td", key), node("td", worker.model || "CLI 默认模型"),
      node("td", worker.turns + "/" + worker.max_turns), node("td", duration(worker.idle_sec)), state);
    return row;
  });
  if (!rows.length) {
    const row = node("tr");
    const empty = node("td", "暂无常驻会话。首次对话推理后，会话将在这里显示。", "empty");
    empty.colSpan = 6;
    row.append(empty);
    rows.push(row);
  }
  $("workerRows").replaceChildren(...rows);
}

function updateOptions() {
  const fields = $("harnessForm").elements;
  const preset = fields.preset.value;
  const hasDefault = ["claude", "codex", "gemini"].includes(preset);
  fields.binary.placeholder = hasDefault ? "默认使用 " + preset : "输入命令或绝对路径";
  fields.binary.required = fields.enabled.checked && !hasDefault;
  fields.session_mode.options[1].disabled = !persistent(preset);
  if (!persistent(preset)) fields.session_mode.value = "oneshot";
  fields.session_max_turns.disabled = fields.session_mode.value !== "persistent";
  $("presetHint").textContent = presets[preset][1];
  $("enableLabel").textContent = fields.enabled.checked ? "已启用" : "已关闭";
}

function paintHarness(s, { config: cfg, runtime, presets: ids }) {
  s.runtime = runtime;
  const cli = runtime.tiers[0]?.kind === "cli_harness";
  const engine = cli ? "CLI Harness · " + cfg.preset : runtime.tiers.length ? "OpenAI 兼容 API" : "仅本地语料";
  badge("engineBadge", engine, "good");
  badge("apiRole", cli ? "当前作为 Relay 兜底" : "当前主力", cli ? "purple" : "good");
  badge("sourceBadge", { env: "环境变量", panel: "控制台覆盖", disabled: "未启用" }[cfg.source]);
  badge("modeBadge", persistent(cfg.preset) && cfg.session_mode === "persistent" ? "常驻会话 persistent" : "单次 oneshot");
  badge("binaryBadge", runtime.executable_ok ? "可执行文件已就绪" : "未找到可执行文件",
    runtime.executable_ok ? "good" : cfg.enabled ? "warn" : "");
  $("binaryPath").textContent = runtime.resolved_binary || cfg.binary;
  $("binaryPath").title = $("binaryPath").textContent;
  $("routeTime").textContent = runtime.bot_count + " 个运行角色 · 自动刷新 · " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
  paintChain(s, runtime.tiers);
  paintWorkers(cfg, runtime.active_sessions);
  $("resetHarness").hidden = cfg.source !== "panel";
  if (s.harnessDirty || s.configStamp === JSON.stringify(cfg)) return;
  const form = $("harnessForm");
  if (ids) form.elements.preset.replaceChildren(...ids.map((id) => new Option(presets[id][0] + " · " + id, id)));
  for (const field of form.elements) {
    if (field.name === "enabled") field.checked = cfg.enabled;
    else if (field.name) field.value = cfg[field.name];
  }
  updateOptions();
  s.configStamp = JSON.stringify(cfg);
  form.inert = false;
}

function scheduleHarnessPoll(s) {
  clearTimeout(s.harnessPollTimer);
  if (!current(s) || document.hidden) return;
  s.harnessPollTimer = setTimeout(() => {
    if (current(s) && !document.hidden) refreshHarness(s, false);
  }, 4000);
}

export async function refreshHarness(s, manual = false) {
  if (!current(s) || s.harnessBusy || s.refreshing) return;
  clearTimeout(s.harnessPollTimer);
  s.refreshing = true;
  const seq = s.harnessSeq;
  if (manual) $("refreshHarness").disabled = true;
  try {
    const state = await request("harness", { scope: s });
    if (seq !== s.harnessSeq) return;
    paintHarness(s, state);
    if (manual) feedback("routeMsg", "路由和会话状态已刷新。", "good");
    else feedback("routeMsg");
  } catch (e) {
    if (current(s)) feedback("routeMsg", "状态刷新失败 · " + e.message, "err");
  } finally {
    s.refreshing = false;
    if (current(s)) {
      $("refreshHarness").disabled = false;
      scheduleHarnessPoll(s);
    }
  }
}

export function initModels(s, onConfig) {
  const form = $("harnessForm");
  s.harnessSeq = 0;
  form.reset();
  form.inert = true;
  $("tierChain").replaceChildren();
  $("workerPane").hidden = true;
  $("routeTime").textContent = "正在读取状态…";
  for (const id of ["routeDetail", "engineBadge", "sourceBadge", "modeBadge", "binaryBadge", "binaryPath", "apiRole"]) {
    $(id).textContent = "";
  }
  $("harnessDraft").textContent = "";
  feedback("harnessMsg");
  feedback("routeMsg");
  $("refreshHarness").onclick = () => refreshHarness(s, true);
  $("recycleWorkers").onclick = () => {
    if (!confirm("等待当前推理完成后回收全部进程？已保存的会话记忆会保留。")) return;
    run(s, $("recycleWorkers"), "routeMsg", async () => {
      feedback("routeMsg", "正在等待会话结束…");
      const result = await request("harness/reset-sessions", { scope: s, body: {} });
      await refreshHarness(s);
      if (current(s)) feedback("routeMsg", "已回收 " + result.closed + " 个常驻会话。", "good");
    });
  };
  form.oninput = () => {
    s.harnessDirty = true;
    $("harnessDraft").textContent = "尚未保存";
    feedback("harnessMsg");
    updateOptions();
  };

  async function action(kind) {
    if (s.harnessBusy || form.inert) return;
    const reset = kind === "reset";
    const test = kind === "test";
    if (reset && !confirm("移除控制台覆盖并放弃当前草稿，恢复跟随环境变量？")) return;
    if (!reset && !form.reportValidity()) return;
    const body = reset ? { reset_to_env: true } : {
      ...formData("harnessForm"), enabled: form.elements.enabled.checked,
      session_max_turns: Number(form.elements.session_max_turns.value),
    };
    s.harnessBusy = true;
    s.harnessSeq++;
    await run(s, form, "harnessMsg", async () => {
      if (test) {
        const start = performance.now();
        const tick = () => feedback("harnessMsg", "单次测试中 · " + ((performance.now() - start) / 1000).toFixed(1) + " / 30 s");
        tick();
        const timer = setInterval(tick, 200);
        try {
          const result = await request("harness/test", { body, scope: s });
          const detail = result.ok ? "连接成功 · " + result.reply : result.error;
          feedback("harnessMsg", result.latency_ms + " ms · " + detail, result.ok ? "good" : "err");
        } finally {
          clearInterval(timer);
        }
        return;
      }
      const result = await request("harness", { body, scope: s });
      s.harnessDirty = false;
      s.configStamp = null;
      $("harnessDraft").textContent = "";
      paintHarness(s, result);
      onConfig(result.api);
      feedback("harnessMsg", reset ? "已恢复跟随环境变量。" : "已保存，所有角色下次调用时生效。", "good");
    });
    s.harnessBusy = false;
  }

  onSubmit("harnessForm", () => action("save"));
  $("testHarness").onclick = () => action("test");
  $("resetHarness").onclick = () => action("reset");
  refreshHarness(s);
}
