const $ = (id) => document.getElementById(id);

const scenes = [
  [
    "这个会只占大家五分钟，怎么开了五十分钟？",
    ["你们来了十个人吧", "五分钟是人均的", "说好五分钟|也没说是总价啊"],
    "q06",
  ],
  [
    "为了给大家减负，以后每天填一张减负进度表。",
    ["减负这事也得留痕", "表我填完了|负在哪领", "第一条建议|把这张表减了"],
    "q04",
  ],
  [
    "今晚谁自愿加个班？",
    ["我精神上报名了", "我自愿|替大家先下班", "自愿这俩字挺好|我选自"],
    "q07",
  ],
  [
    "说是弹性上班，怎么只有下班时间在变？",
    ["弹的是下班时间", "这弹簧装反了吧", "早上是打卡|晚上是开盲盒"],
    "q08",
  ],
];

const base = [1, 1, 1, true];
const choices = [
  [
    "话多话少",
    ["安静点", "适中", "爱接话"],
    [
      "主动文字与贴纸至少隔 10 分钟，贴表情隔 4 分钟",
      "主动文字与贴纸至少隔 3 分钟，贴表情隔 90 秒",
      "主动文字与贴纸至少隔 75 秒，贴表情隔 45 秒",
    ],
  ],
  [
    "整活程度",
    ["收着点", "会接梗", "放飞"],
    [
      "轻松接话，不刻意找反转",
      "抓住对方话里最有趣的细节",
      "顺着话头铺垫，最后一句再拐弯",
    ],
  ],
  [
    "偏好形式",
    ["短句", "看情况", "表情包"],
    [
      "连发几条短句，每条尽量简短",
      "文字、贴纸、贴表情都可以",
      "能用一张图表达就少打字",
    ],
  ],
];

let active = "", panelLoadSeq = 0, tab = 0, model = false, embeddingReady = false;
let state, rev, baseline, assets = [], recent = [], corpus, historyStack = [];
let savedLiveReply, savedCollection;
let dirty = false, busy = false, apiDirty = false, timer, poll;
let hubRequest = 0, cardsSnapshot = "", apiBusy = false, hubBusy = false;
let scene = 0, simHistory = [], simSeq = 0, simPending = false, showingScene = false;
let impFilename = "", previewSeq = 0, fileSeq = 0, importing = false, drawerSeq = 0;
let corpusSeq = 0, previewReady = false, filePending = false, uploading = false;
let enrichTimer, enrichSeq = 0, enrichStatus = null, enrichAction = "", enrichStopping = false;
let personaMemory = null, memoryAction = "", memoryTotal = 0;
const memoryBuilds = new Map();
const stickerNames = new Map();
const scope = () => $("scope").value;
const prefs = () => state.profiles[scope()] || state.profiles["0"];

function node(type, text, cls) {
  const el = document.createElement(type);
  if (text != null) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

function button(label, handler, cls) {
  const el = node("button", label, cls);
  el.type = "button";
  el.addEventListener("click", handler);
  return el;
}

function avatar(index = 0) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("class", "avatar " + ["", "sage", "blue"][index % 3]);
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(ns, "use");
  use.setAttribute("href", "#cat");
  svg.append(use);
  return svg;
}

function note(message) {
  $("toast").textContent = message;
  clearTimeout(timer);
  timer = setTimeout(() => ($("toast").textContent = ""), 3500);
}

function feedback(id, message, tone = "") {
  $(id).className = "feedback " + tone;
  $(id).textContent = message;
}

function display(id) {
  for (const name of ["hub", "app", "login"]) $(name).hidden = id !== name;
  $("home").hidden = id !== "app";
  $("hubActions").hidden = id !== "hub";
}

async function request(path, body) {
  const options = { cache: "no-store" };
  if (body !== undefined) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json", "X-Tuner": "1" };
    options.body = JSON.stringify(body);
  }
  const r = await fetch("./" + path, options);
  const d = await r.json().catch(() => null);
  if (!r.ok || !d) {
    const errors = {
      401: "登录已失效，请运行 ./start login 获取新的管理链接",
      403: "请求被拒绝，请检查管理台地址并重新加载",
      409: "配置已更新，请重新进入工作台后再编辑",
      413: "提交内容过大，请减少内容后重试",
    };
    throw Error(d?.error || errors[r.status] || "请求失败，请稍后再试");
  }
  return d;
}

function api(path, body, id = active) {
  return request("b/" + encodeURIComponent(id) + "/" + path, body);
}

function installState(data) {
  ({ rev, state } = data);
  state.auto_collect ??= { enabled: false, targets: [] };
  state.live_reply ??= true;
  markSaved();
  historyStack = [];
  dirty = false;
}

function markSaved() {
  baseline = JSON.stringify(state);
  savedLiveReply = state.live_reply;
  savedCollection = JSON.stringify(state.auto_collect);
}

function change(fn, repaint = true) {
  if (busy) return;
  const previous = JSON.stringify(state);
  fn();
  if (previous !== JSON.stringify(state)) historyStack.push(previous);
  if (repaint) paint();
  else paintSaveBar();
}

function setPref(i, value) {
  change(() => {
    const p = prefs().slice();
    p[i] = value;
    state.profiles[scope()] = p;
  });
}

function lockApp(locked) {
  busy = locked;
  $("app").inert = locked;
  $("home").disabled = locked;
}

function paintSaveBar() {
  dirty = JSON.stringify(state) !== baseline;
  const invalid = targetError();
  paintBotSummary(invalid);
  $("version").textContent = dirty ? "未保存" : "已保存 · v" + rev;
  $("tip").textContent = invalid ? "请修正目标 QQ 号" : dirty ? "有未保存的更改" : "已同步 · 配置 v" + rev;
  $("status").textContent = dirty
    ? "有未保存的更改，发送消息仍使用上次保存的配置。"
    : "试聊使用已保存的配置，不会发送到 QQ 群。";
  for (const id of ["tip", "version", "status"]) $(id).classList.toggle("dirty", dirty);
  $("undo").disabled = busy || !historyStack.length;
  $("apply").disabled = busy || !dirty || !!invalid;
}

function paintBotSummary(invalid) {
  const live = state.live_reply;
  $("observeMode").setAttribute("aria-pressed", !live);
  $("liveMode").setAttribute("aria-pressed", live);
  $("liveCard").classList.toggle("observing", !live || !savedLiveReply);
  const pending = live !== savedLiveReply;
  $("liveHint").textContent = active === "demo"
    ? "离线示例不连接 QQ，两种模式都不会向真实群聊发消息。"
    : pending
      ? live ? "当前仍在观察。保存更改后，允许机器人在已启用群中回复。"
        : "当前仍允许群聊回复。请保存更改以进入观察模式，暂停真实群聊发言。"
      : live ? "正式开口 · 允许机器人按设定节奏在已启用群中回复。"
        : "观察模式 · 暂不在真实群聊发言。仍会记录已启用群的消息，按设置自动收集，也可试聊。";

  const { enabled, targets } = state.auto_collect;
  const collecting = enabled && targets.length && !invalid && active !== "demo";
  const changed = savedCollection !== JSON.stringify(state.auto_collect);
  const label = invalid ? "格式有误" : !enabled ? "已关闭" : !targets.length ? "待添加" : active === "demo" ? "离线示例" : "已开启";
  $("collectBadge").textContent = label + (changed ? " · 未保存" : "");
  $("collectBadge").className = invalid || changed ? "tag warm" : collecting ? "tag" : "tag neutral";
  $("collectSummary").textContent = invalid || (!targets.length
    ? "添加要收集的 QQ 号，对所有已启用群生效，不含图片和媒体。"
    : targets.slice(0, 3).join("、") + (targets.length > 3 ? " 等 " + targets.length + " 个账号" : "") +
      (active === "demo" ? " · 离线示例不收集消息" : " · 对所有已启用群生效"));
}

$("observeMode").onclick = () => change(() => { state.live_reply = false; }, false);
$("liveMode").onclick = () => change(() => { state.live_reply = true; }, false);
$("editTargets").onclick = () => {
  if (busy) return;
  if (tab !== 0) document.querySelector('[data-tab="0"]').click();
  $("collectEditor").scrollIntoView({ block: "center" });
  $("collectTargets").focus({ preventScroll: true });
};

function paint() {
  paintSaveBar();
  $("qn").textContent = state.bank[0].length;
  $("sn").textContent = state.bank[1].length;
  $("cn").textContent = corpus.total_pairs;
  $("modeBadge").textContent = !prefs()[3] ? "严格原话模式" : model ? "AI 造梗模式" : embeddingReady ? "混合检索模式" : "本地检索模式";
  $("modeBadge").className = prefs()[3] && model ? "tag warm" : "tag";
  $("tab0").hidden = tab !== 0;
  $("tab1").hidden = tab !== 1;
  $("catalog").hidden = tab < 2;
  for (const b of document.querySelectorAll("[data-tab]")) {
    b.setAttribute("aria-current", Number(b.dataset.tab) === tab);
  }
  if (tab === 0) paintTuning();
  else if (tab === 1) renderBatches();
  else renderLibrary();
}

function paintTuning() {
  const sc = scope();
  $("inherit").textContent = sc === "0" ? "全局设置" : state.profiles[sc] ? "独立设置" : "继承全局";
  $("reset").textContent = sc === "0" ? "恢复默认" : "恢复默认 · 跟随全局";
  $("groupEnableWrap").hidden = sc === "0";
  $("groupEnabled").checked = !(state.disabled_groups || []).includes(sc);
  choices.forEach(([, , tips], i) => {
    const control = $("controls").children[i];
    const selected = prefs()[i];
    control.querySelectorAll("button").forEach((b, j) => b.setAttribute("aria-pressed", j === selected));
    control.lastChild.textContent = tips[selected];
  });
  $("modeCard").classList.remove("creative");
  $("modeTitle").textContent = "严格原话模式";
  $("hint").textContent = "已关闭自由生成：所有文字回复只从导入的历史原话或已启用语录中挑选，绝不现编。";
  if (document.activeElement !== $("persona")) $("persona").value = state.persona || "";
  [$("qStart").value, $("qEnd").value] = state.quiet_hours || [9, 23];
  paintCollection();
  if (showingScene) previewStatic();
  syncCollections();
}

function targetError() {
  const { targets } = state.auto_collect;
  if (targets.length > 20) return "最多添加 20 个不同的 QQ 号";
  const bad = targets.findIndex((id) => !/^[1-9][0-9]{4,14}$/.test(id));
  return bad < 0 ? "" : `第 ${bad + 1} 个 QQ 号有误，请输入 5–15 位数字，首位不能为 0`;
}

function paintCollection() {
  const { enabled, targets } = state.auto_collect;
  $("autoCollect").checked = enabled;
  $("collectDemo").hidden = active !== "demo";
  const field = $("collectTargets");
  if (document.activeElement !== field) field.value = targets.join(", ");
  const error = targetError();
  field.setAttribute("aria-invalid", !!error);
  $("collectStatus").className = error ? "feedback err" : "meta";
  $("collectStatus").textContent = error || (enabled && !targets.length
    ? "尚未填写目标 QQ 号，不会收集任何发言。"
    : `已添加 ${targets.length} / 20 · 保存更改后生效`);
  $("targetChips").replaceChildren(...targets.slice(0, 20).map((id) => {
    const chip = button(id + " ×", () => change(() => {
      state.auto_collect.targets = targets.filter((value) => value !== id);
    }), "chip");
    chip.setAttribute("aria-label", "移除目标 " + id);
    return chip;
  }));
}

$("autoCollect").onchange = (e) => change(() => { state.auto_collect.enabled = e.target.checked; });
let targetsBefore;
$("collectTargets").onfocus = () => { targetsBefore = JSON.stringify(state); };
$("collectTargets").oninput = (e) => {
  if (busy) return;
  const targets = [...new Set(e.target.value.split(/[,，\r\n]+/).map((s) => s.trim()).filter(Boolean))];
  if (JSON.stringify(targets) === JSON.stringify(state.auto_collect.targets)) return;
  if (targetsBefore) historyStack.push(targetsBefore);
  targetsBefore = null;
  state.auto_collect.targets = targets;
  paintCollection();
  paintSaveBar();
};

choices.forEach(([name, options], i) => {
  const control = node("div", null, "control");
  const group = node("div", null, "segments");
  group.setAttribute("role", "group");
  group.setAttribute("aria-label", name);
  options.forEach((label, j) => group.append(button(label, () => setPref(i, j))));
  control.append(node("b", name), group, node("small"));
  $("controls").append(control);
});

document.querySelectorAll("[data-tab]").forEach((b) => {
  b.addEventListener("click", () => {
    if (busy || tab === Number(b.dataset.tab)) return;
    tab = Number(b.dataset.tab);
    $("drawer").open = false;
    paint();
  });
});

$("groupEnabled").onchange = (e) => {
  const sc = scope();
  if (sc === "0") return;
  change(() => {
    const disabled = new Set(state.disabled_groups || []);
    if (e.target.checked) disabled.delete(sc);
    else disabled.add(sc);
    state.disabled_groups = Array.from(disabled).sort();
  });
};

// Keep a single undo step per editing session while marking the first keystroke dirty.
let personaBefore;
$("persona").onfocus = () => { personaBefore = JSON.stringify(state); };
$("persona").oninput = (e) => {
  if (busy) return;
  if (personaBefore) historyStack.push(personaBefore);
  personaBefore = null;
  state.persona = e.target.value.trim();
  paintSaveBar();
};
function updateQuiet() {
  const hour = (id, fallback) => Math.max(0, Math.min(24, Math.trunc(Number($(id).value || fallback))));
  change(() => { state.quiet_hours = [hour("qStart", 9), hour("qEnd", 23)]; });
}
$("qStart").onchange = $("qEnd").onchange = updateQuiet;
$("scope").onchange = () => {
  clearConversation(true);
  paint();
};
$("reset").onclick = () => change(() => {
  if (scope() === "0") state.profiles["0"] = base.slice();
  else delete state.profiles[scope()];
});
$("undo").onclick = () => {
  if (busy || !historyStack.length) return;
  state = JSON.parse(historyStack.pop());
  paint();
  note("已撤销");
};
$("apply").onclick = async () => {
  if (busy || !dirty || targetError()) return;
  const seq = panelLoadSeq;
  lockApp(true);
  $("apply").textContent = "保存中…";
  try {
    const result = await api("save", { rev, state });
    if (seq !== panelLoadSeq) return;
    rev = result.rev;
    markSaved();
    note("已保存，下一轮生效");
  } catch (e) {
    if (seq === panelLoadSeq) note(e.message);
  } finally {
    if (seq === panelLoadSeq) {
      lockApp(false);
      $("apply").textContent = "保存更改";
      paintSaveBar();
    }
  }
};

window.onbeforeunload = (e) => {
  if (dirty || apiDirty || importing || busy) {
    e.preventDefault();
    e.returnValue = "";
  }
};

// A scene is a local preview of the draft. Only actual messages enter /simulate history.
function clearConversation(withScene = false) {
  simSeq++;
  simHistory = [];
  simPending = false;
  showingScene = withScene;
  $("simInput").value = "";
  $("simBtn").disabled = false;
  $("chat").replaceChildren(node("p", "对话已清空，发送一句消息开始试聊", "chat-info"));
}

function message(text, mine = false) {
  const row = node("div", null, mine ? "message me" : "message");
  const content = node("div", null, "content");
  row.append(mine ? node("span", "我", "person") : avatar(), content);
  if (text) content.append(node("div", text, "bubble"));
  $("chat").append(row);
  return content;
}

const collectionTexts = new WeakMap();
function syncCollections() {
  const saved = new Set(state.bank[0].map((x) => x.text));
  for (const btn of $("chat").querySelectorAll(".collect")) {
    btn.disabled = saved.has(collectionTexts.get(btn));
    btn.textContent = btn.disabled ? "已收藏" : "＋ 收藏回复";
  }
}

function retrievalSummary(meta) {
  const summary = node("div", null, "retrieval");
  const routes = meta.routes || {};
  summary.append(node("div", `词法 ${routes.lexical ?? 0} · 向量 ${routes.vector ?? 0} · 探索 ${routes.exploration ?? 0} · 合并召回 ${meta.recalled ?? 0} 条`));
  const skipped = node("div", `冷却跳过 ${meta.cooldown_filtered ?? 0} 条 · 去重后可用 ${meta.fresh_count ?? 0} 条`);
  skipped.title = "跳过本机器人跨群 3 小时内使用过的原话，以及本轮上下文中近期回复过的内容。";
  summary.append(skipped);
  summary.append(node("div", `本轮对话 ${meta.context_count ?? 0} 条 · 历史原话候选 ${meta.candidate_count ?? 0} 条`));
  if (meta.reply_intent) summary.append(node("div", "想表达的意思 · " + meta.reply_intent));
  if (meta.mood) summary.append(node("div", "期望氛围 · " + meta.mood));
  if (Array.isArray(meta.queries) && meta.queries.length) {
    const queries = node("div", null, "tags");
    queries.append(node("span", "扩展查询"));
    for (const query of meta.queries) queries.append(node("span", query, "tag sky"));
    summary.append(queries);
  }
  if (meta.vector_error) summary.append(node("div", "向量检索未完成 · " + meta.vector_error, "err"));
  return summary;
}

function showReply(action, engine, source, hits = [], meta) {
  const content = message();
  let lines = [];
  if (action.action === "reply") {
    lines = action.bubbles || [];
    for (const line of lines) content.append(node("div", line, "bubble"));
  } else if (action.action === "react") {
    content.append(node("div", "贴了 QQ 表情 · " + action.emoji, "bubble"));
  } else if (action.action !== "sticker") {
    content.append(node("div", "这次没有接话", "bubble"));
  }
  if (action.id) {
    const label = state.bank[1].find((x) => x.id === action.id)?.text || "表情包";
    content.append(thumbnail(action.id, label), node("div", label, "meta"));
  }
  const tags = node("div", null, "tags");
  tags.append(node("span", engine, engine === "回退本地" ? "tag warm" : "tag"),
    node("span", "来源 · " + source, "tag sky"));
  if (lines.length) {
    const text = lines.join("\n");
    const collect = button("＋ 收藏回复", () => addBankItem(text), "bare collect");
    collectionTexts.set(collect, text);
    tags.append(collect);
  }
  content.append(tags);
  if (action.meta?.speaker) {
    const context = action.meta.trigger ? " · 前文「" + action.meta.trigger + "」" : " · 独立原话";
    content.append(node("small", action.meta.speaker + context));
  }
  if (meta) content.append(retrievalSummary(meta));
  if (hits.length) {
    const details = node("details", null, "hits");
    details.append(node("summary", "历史候选预览 · Top " + Math.min(5, hits.length)));
    const box = node("div");
    hits.slice(0, 5).forEach((hit, i) => {
      const row = node("div", null, "hit");
      row.append(node("b", `#${i + 1}  相关分 ${Number(hit.score).toFixed(3)} · ${hit.speaker}`),
        node("div", hit.trigger ? "前文 · " + hit.trigger : "独立原话（无他人触发语）", "meta"),
        node("div", hit.reply));
      box.append(row);
    });
    details.append(box);
    content.append(details);
  }
  syncCollections();
  return lines;
}

function previewStatic() {
  const [, fun, how] = prefs();
  const [question, _replies, key] = scenes[scene];
  const quotes = state.bank[0].filter((item) => item.on);
  const variant = key + ["a", "", "b"][fun];
  const quote = quotes.find((item) => item.id === variant) || quotes.find((item) => item.id === key) || quotes[0];
  const sticker = state.bank[1].find((item) => item.on);
  const lines = quote?.text.split("\n") || [];
  $("chat").replaceChildren(node("p", `内置场景 ${scene + 1} / ${scenes.length} · 随调参预览，不计入试聊`, "chat-info"));
  message(question, true);
  if (sticker && (how === 2 || !lines.length)) {
    showReply({ action: "sticker", id: sticker.id }, "内置示例", "表情包库");
  } else if (lines.length) {
    showReply({ action: "reply", bubbles: lines }, "内置示例", "语录库");
  } else {
    showReply({ action: "react", emoji: "赞" }, "内置示例", "QQ 表情");
  }
}

async function runSim() {
  const text = $("simInput").value.trim();
  if (!text) return note("先输入一句试聊消息");
  if (busy || simPending) return;
  const seq = panelLoadSeq, turn = ++simSeq;
  const current = () => seq === panelLoadSeq && turn === simSeq;
  const useExt = (model || embeddingReady) && $("simUseModel").checked;
  const chat = $("chat");
  if (!simHistory.length) chat.replaceChildren();
  showingScene = false;
  simPending = true;
  $("simBtn").disabled = true;
  $("simInput").value = "";
  message(text, true);
  const pending = node("p", "正在思考…", "chat-info");
  chat.append(pending);
  chat.scrollTop = chat.scrollHeight;
  try {
    const res = await api("simulate", {
      message: text, scope: scope(), direct: true, history: simHistory.slice(-12),
      use_model: useExt, allow_external_for_demo: active === "demo" && useExt,
    });
    if (!current()) return;
    pending.remove();
    const act = res.action || {};
    const sources = { corpus: "历史原话", corpus_local: "历史原话", quote: "语录库", riff: "临场造梗",
      sticker: "表情包库", react: "QQ 表情", silent: "保持沉默" };
    const engine = res.used_model ? "大模型 API" : res.fallback ? "模型未给出有效回复"
      : res.retrieval_meta?.routes?.vector ? "混合检索 · 本地选句" : "本地检索";
    const lines = showReply(act, engine, sources[act.source] || sources[act.action] || "其他", res.corpus_hits, res.retrieval_meta);
    simHistory.push(["本人", text], ...lines.map((line) => ["机器人", line]));
    simHistory = simHistory.slice(-12);
    chat.scrollTop = chat.scrollHeight;
  } catch (e) {
    if (!current()) return;
    pending.textContent = "试聊失败 · " + e.message;
    pending.classList.add("err");
    if (!$("simInput").value) $("simInput").value = text;
    chat.scrollTop = chat.scrollHeight;
  } finally {
    if (current()) {
      simPending = false;
      $("simBtn").disabled = false;
    }
  }
}
$("simForm").onsubmit = (e) => { e.preventDefault(); runSim(); };
$("clearSim").onclick = () => clearConversation();
$("next").onclick = () => {
  if ((simHistory.length || simPending) && !confirm("切换到内置场景会清空当前试聊，继续吗？")) return;
  clearConversation(true);
  scene = (scene + 1) % scenes.length;
  previewStatic();
};
$("simUseModel").onchange = () => {
  paintPrivacy();
  // Never forward previously local turns when opting in.
  if (showingScene) previewStatic();
  else {
    clearConversation();
    note("已切换试聊方式，之前的对话不会作为上下文发送");
  }
};

function paintPrivacy() {
  const available = model || embeddingReady;
  const external = available && $("simUseModel").checked;
  $("simModelWrap").hidden = !available;
  $("simModelLabel").textContent = active === "demo" ? "允许离线示例调用外部模型" : "本次试聊使用外部模型";
  $("simPrivacy").classList.toggle("external", external);
  $("simPrivacy").textContent = external
    ? "使用外部 API 时，对话模型会收到当前消息和最近 12 条试聊上下文（含角色）、最多 200 条候选原话、启用的语录和表情包标签及编号、机器人名称、人物记忆、人设与回复偏好、点名状态、可用动作和表情键。向量检索会提交当前及上一条消息文本。不会发送图片。"
    : (active === "demo" ? "离线示例默认不外发。" : "") + "试聊仅使用本地检索。" + (available ? "" : "尚未配置对话或向量模型。");
}

// Each navigation invalidates all work started in the previous view, even for the same ID.
function resetBotDrafts() {
  clearInterval(poll);
  clearNapcat();
  if ($("webuiDialog").open) $("webuiDialog").close();
  resetEnrichment();
  resetMemory();
  clearTimeout(timer);
  $("toast").textContent = "";
  $("code").textContent = "";
  $("join").hidden = $("retry").hidden = true;
  active = "";
  tab = scene = 0;
  state = baseline = rev = corpus = personaBefore = targetsBefore = undefined;
  savedLiveReply = savedCollection = undefined;
  $("collectSummary").textContent = $("collectBadge").textContent = $("liveHint").textContent = "";
  historyStack = [];
  recent = [];
  assets = [];
  stickerNames.clear();
  dirty = importing = uploading = filePending = false;
  lockApp(false);
  clearConversation();
  $("simUseModel").checked = false;
  $("drawer").open = false;
  $("collectDemo").hidden = true;
  $("autoCollect").checked = false;
  $("collectTargets").value = $("add").value = $("persona").value = $("search").value = "";
  $("stickerFile").value = "";
  $("stickerUploadBtn").textContent = "上传本地图片";
  $("apply").textContent = "保存更改";
  $("refreshGroups").disabled = $("refreshBatches").disabled = $("stickerUploadBtn").disabled = false;
  for (const id of ["list", "choices", "targetChips", "batchList", "scope"]) $(id).replaceChildren();
  clearImport();
}

function navigate(view) {
  ++panelLoadSeq;
  hubBusy = $("hub").inert = $("hubActions").inert = false;
  apiBusy = $("apiForm").inert = false;
  resetBotDrafts();
  display(view);
  window.scrollTo(0, 0);
  return panelLoadSeq;
}

function setGroups(groups) {
  const current = scope();
  const options = [new Option("全局默认", "0")];
  for (const [id, name] of Object.entries(groups)) {
    options.push(new Option(name && name !== id ? name + " · " + id : id, id));
  }
  $("scope").replaceChildren(...options);
  if (Object.hasOwn(groups, current)) $("scope").value = current;
}

$("refreshGroups").onclick = async () => {
  const seq = panelLoadSeq;
  $("refreshGroups").disabled = true;
  try {
    const data = await api("state");
    if (seq !== panelLoadSeq) return;
    const sc = scope();
    setGroups(data.groups);
    if (sc !== scope()) clearConversation(true);
    paint();
    note("已刷新群列表，共 " + Object.keys(data.groups).length + " 个群");
  } catch (e) {
    if (seq === panelLoadSeq) note(e.message);
  } finally {
    if (seq === panelLoadSeq) $("refreshGroups").disabled = false;
  }
};

async function openBot(id, name, bot) {
  if (apiBusy || hubBusy) return note("请等待当前操作完成");
  const seq = navigate("login");
  active = id;
  $("welcome").textContent = "正在打开工作台…";
  $("explain").textContent = name;
  try {
    const data = await api("state");
    if (seq !== panelLoadSeq) return;
    installState(data);
    ({ assets, recent, corpus } = data);
    memoryTotal = corpus.total_pairs;
    showMemory(data.persona_memory);
    if (memoryBuilds.has(id)) updateMemory(true);
    setGroups(data.groups);
    $("botnameTitle").textContent = name;
    $("engine").textContent = (id === "demo" ? "离线示例" : id) + (model ? " · 对话模型已配置" : embeddingReady ? " · 向量模型已配置" : " · 本地检索");
    $("simUseModel").checked = (model || embeddingReady) && id !== "demo";
    $("enrichConsentWrap").hidden = id !== "demo";
    $("doCards").checked = model || !embeddingReady;
    $("doVectors").checked = !model && embeddingReady;
    clearConversation(true);
    paintPrivacy();
    display("app");
    if (bot && id !== "demo") syncNapcat([bot], $("botNapcat"));
    paint();
  } catch (e) {
    if (seq === panelLoadSeq) {
      showHub();
      note(e.message);
    }
  }
}

$("home").onclick = () => {
  if (busy || importing || (dirty && !confirm("有未保存的更改，确定放弃并返回控制台吗？"))) return;
  showHub();
};
$("demo").onclick = () => openBot("demo", "离线沙盒");

// Hub and connection setup.
let wsMode = "ws_client";
const addresses = { ws_client: "ws://127.0.0.1:3001", ws_server: "ws://127.0.0.1:3002/onebot" };
function chooseMode(mode) {
  if (wsMode !== mode) addresses[wsMode] = $("wsurl").value;
  wsMode = mode;
  const reverse = mode === "ws_server";
  for (const b of $("mode").querySelectorAll("button")) b.setAttribute("aria-pressed", b.dataset.mode === mode);
  $("wsurl").value = addresses[mode];
  $("wsLabel").textContent = reverse ? "本机监听地址（ws://）" : "NapCat WebSocket 地址";
  $("wsGuide").textContent = reverse
    ? "在 NapCat 新建 WebSocket 客户端，填入下方监听地址和相同的 Token。非本机监听需至少 8 位 Token。"
    : "在 NapCat 启用 WebSocket 服务器，将它的地址和 Token 填到下方。建议仅在本机监听。";
  $("wsExample").textContent = reverse ? "NapCat → 工作台 · ws://127.0.0.1:3002/onebot" : "工作台 → NapCat · ws://127.0.0.1:3001";
}
for (const b of $("mode").querySelectorAll("button")) b.onclick = () => chooseMode(b.dataset.mode);
chooseMode(wsMode);
$("goConnect").onclick = () => {
  $("setup").scrollIntoView({ block: "start" });
  $("botid").focus({ preventScroll: true });
};

function paintApi(config) {
  model = config.ready;
  embeddingReady = config.embedding_ready;
  $("model").textContent = model || embeddingReady ? "模型已配置" : "本地检索";
  $("model").className = model || embeddingReady ? "tag dot" : "tag dot neutral";
  $("apiBadge").textContent = [model ? "对话已配置" : "未配置对话", config.vision_ready && "识图已启用",
    embeddingReady ? "向量已启用" : "向量未启用"].filter(Boolean).join(" · ");
  $("apiBadge").className = model || embeddingReady ? "tag" : "tag neutral";
  if (apiDirty || apiBusy) return;
  $("apiBase").value = config.base_url;
  $("apiModel").value = config.chat_model;
  $("apiVision").value = config.vision_model;
  $("apiEmbedding").value = config.embedding_model || "";
  $("apiKeyHint").textContent = config.has_api_key ? "已设置 " + config.api_key_masked : "未设置";
  $("apiKey").value = "";
  $("clearKey").checked = $("apiKey").disabled = $("testApi").disabled = false;
  $("apiDraft").textContent = "";
}

$("apiForm").oninput = () => {
  apiDirty = true;
  $("apiDraft").textContent = "有未保存的配置";
  $("apiKey").disabled = $("testApi").disabled = $("clearKey").checked;
  feedback("apiMsg", "");
};

async function submitApi(test) {
  if (apiBusy || hubBusy) return;
  const seq = panelLoadSeq;
  const body = {
    base_url: $("apiBase").value.trim(), chat_model: $("apiModel").value.trim(),
    embedding_model: $("apiEmbedding").value.trim(),
    vision_model: $("apiVision").value.trim(), clear_key: $("clearKey").checked,
    api_key: $("clearKey").checked ? "" : $("apiKey").value.trim(),
  };
  if (test && (!body.base_url || !body.chat_model || body.clear_key)) {
    return feedback("apiMsg", "请填写 Base URL 和对话模型，并取消清空 Key。", "err");
  }
  if (!test && (body.clear_key || (!body.base_url && !body.api_key)) &&
      !confirm("此操作将清空所有机器人共用的 API Key，继续吗？")) return;
  apiBusy = true;
  $("apiForm").inert = true;
  feedback("apiMsg", test ? "正在测试连接…" : "正在保存…");
  try {
    const result = await request(test ? "api-config/test" : "api-config", body);
    if (seq !== panelLoadSeq) return;
    if (test) {
      feedback("apiMsg", result.ok ? `连接成功 · ${result.latency_ms} ms · ${result.reply || "无返回内容"}` : "连接失败", result.ok ? "ok" : "err");
    } else {
      hubRequest++;
      apiDirty = apiBusy = false;
      paintApi(result.api);
      feedback("apiMsg", body.clear_key ? "Key 已清空，配置已生效" : "配置已保存，下一次模型调用生效", "ok");
    }
  } catch (e) {
    if (seq === panelLoadSeq) feedback("apiMsg", e.message, "err");
  } finally {
    if (seq === panelLoadSeq) {
      apiBusy = false;
      $("apiForm").inert = false;
    }
  }
}
$("apiForm").onsubmit = (e) => { e.preventDefault(); submitApi(false); };
$("testApi").onclick = () => submitApi(true);

// Keep login polling independent of the five-second robot list refresh.
const napcatCards = new Map();
function removeNapcat(id) {
  const entry = napcatCards.get(id);
  if (!entry) return;
  clearTimeout(entry.timer);
  entry.card.remove();
  napcatCards.delete(id);
}

function clearNapcat() {
  for (const id of napcatCards.keys()) removeNapcat(id);
}

function syncNapcat(bots, container) {
  const configured = bots.filter((bot) => bot.bot_id !== "demo" && bot.webui_url);
  for (const [id, entry] of napcatCards) {
    const current = configured.find((bot) => bot.bot_id === id);
    if (!current || current.webui_url !== entry.url || current.has_webui_token !== entry.hasToken) removeNapcat(id);
  }
  for (const bot of configured) {
    const id = bot.bot_id;
    const label = "NapCat 登录 · " + bot.name;
    if (napcatCards.has(id)) {
      napcatCards.get(id).title.textContent = label;
      continue;
    }
    const card = node("article", null, "panel nap-card");
    const heading = node("div", null, "row wrap");
    const title = node("h3", label);
    const info = node("div", null, "tags");
    const badge = node("span", "检查 QQ 状态中…", "tag dot neutral");
    badge.setAttribute("role", "status");
    const login = node("div", null, "nap-login");
    login.hidden = true;
    const errors = node("p", null, "feedback err");
    errors.setAttribute("role", "status");
    const refresh = button("刷新状态", () => queryNapcat(entry), "bare");
    const entry = { id, card, title, badge, login, errors, refresh, url: bot.webui_url,
      hasToken: bot.has_webui_token, seq: panelLoadSeq, request: 0, online: false };
    info.append(title, badge);
    heading.append(info, refresh);
    card.append(heading, login, errors);
    container.append(card);
    napcatCards.set(id, entry);
    queryNapcat(entry);
  }
}

function paintNapcat(entry, data) {
  const { card, badge, login, errors } = entry;
  const online = data.online === true || data.state === "online";
  entry.online = online;
  const identity = [data.nickname, data.uin && "(" + data.uin + ")"].filter(Boolean).join(" ");
  const labels = { waiting_qr: "等待扫码", offline: "QQ 离线", unreachable: "无法连接 NapCat", unconfigured: "未配置 WebUI" };
  badge.textContent = online ? "QQ 在线" + (identity ? " · " + identity : "") : labels[data.state] || "QQ 离线";
  badge.className = online ? "tag dot" : "tag dot warm";
  card.classList.toggle("waiting", !online);
  const warnings = [data.login_error, ...(Array.isArray(data.errors) ? data.errors : [])].filter(Boolean);
  errors.textContent = warnings.join(" · ");
  login.hidden = online;
  if (online) {
    login.replaceChildren();
    entry.loginKey = null;
    return;
  }
  // Only accept the base64 image types returned by the local QR renderer.
  const uri = data.qrcode_data_uri;
  const qr = typeof uri === "string" && /^data:image\/(?:svg\+xml|png|jpeg|webp);base64,[A-Za-z0-9+/=]+$/.test(uri) ? uri : "";
  const accounts = Array.isArray(data.quick_accounts) ? data.quick_accounts : [];
  const key = JSON.stringify([qr, accounts, data.state]);
  if (key === entry.loginKey) return;
  entry.loginKey = key;
  login.replaceChildren();
  if (qr) {
    const img = node("img", null, "nap-qr");
    img.alt = "NapCat QQ 登录二维码";
    img.src = qr;
    login.append(img);
  }
  const body = node("div", null, "grow");
  body.append(node("b", qr ? "用手机 QQ 扫码登录" : "暂未获取到登录二维码"),
    node("p", qr ? "请用机器人对应的 QQ 扫码并在手机上确认。请勿转发二维码。"
      : "请检查 NapCat 是否运行、WebUI 地址和 Token 是否正确。页面将自动重试。", "meta"));
  const actions = node("div", null, "actions");
  actions.append(button("刷新二维码", () => queryNapcat(entry, "refresh-qr"), "primary"));
  body.append(actions);
  if (accounts.length) {
    const quick = node("div", null, "actions");
    quick.append(node("small", "快速登录"));
    for (const account of accounts) {
      const uin = String(account.uin);
      if (!/^[1-9][0-9]{4,14}$/.test(uin)) continue;
      const label = account.nickName ? account.nickName + " (" + uin + ")" : uin;
      quick.append(button(label, () => queryNapcat(entry, "quick-login", uin), "chip"));
    }
    body.append(quick);
  }
  login.append(body);
}

async function queryNapcat(entry, action = "status", uin) {
  const attached = () => entry.seq === panelLoadSeq && napcatCards.get(entry.id) === entry;
  if (!attached() || entry.mutating) return;
  const ticket = ++entry.request;
  const current = () => attached() && ticket === entry.request;
  clearTimeout(entry.timer);
  entry.mutating = action !== "status";
  entry.refresh.disabled = true;
  entry.login.inert = entry.mutating;
  if (entry.mutating) entry.badge.textContent = uin ? "正在快速登录…" : "正在刷新二维码…";
  try {
    const body = action === "status" ? undefined : uin ? { uin } : {};
    let data = await api("napcat/" + action, body, entry.id);
    if (!current()) return;
    if (action === "quick-login") {
      note("已请求登录 QQ " + uin + "，正在检查状态");
      data = await api("napcat/status", undefined, entry.id);
      if (!current()) return;
    }
    paintNapcat(entry, data);
  } catch (e) {
    if (!current()) return;
    entry.online = false;
    entry.badge.className = "tag dot warm";
    entry.badge.textContent = action === "quick-login" ? "快速登录失败" : "状态待确认";
    entry.errors.textContent = e.message;
  } finally {
    if (current()) {
      entry.mutating = entry.refresh.disabled = entry.login.inert = false;
      entry.timer = setTimeout(() => queryNapcat(entry), entry.online ? 30000 : 4000);
    }
  }
}

window.addEventListener("pagehide", clearNapcat);
window.addEventListener("pageshow", (e) => {
  if (!e.persisted || !cardsSnapshot) return;
  const bots = JSON.parse(cardsSnapshot);
  if (!$("hub").hidden) syncNapcat(bots, $("hubNapcat"));
  else if (!$("app").hidden) syncNapcat(bots.filter((bot) => bot.bot_id === active), $("botNapcat"));
});

function editWebui(bot) {
  const dialog = $("webuiDialog");
  const form = $("webuiForm");
  const seq = panelLoadSeq;
  form.reset();
  form.inert = $("editWebuiToken").disabled = false;
  $("webuiTitle").textContent = "NapCat WebUI · " + bot.name;
  $("editWebuiUrl").value = bot.webui_url || "";
  $("webuiTokenHint").textContent = bot.has_webui_token ? "已设置" : "未设置";
  feedback("webuiError", "");
  $("webuiClear").onchange = (e) => { $("editWebuiToken").disabled = e.target.checked; };
  $("webuiCancel").onclick = () => dialog.close();
  dialog.oncancel = (e) => { if (form.inert) e.preventDefault(); };
  dialog.onclose = () => form.reset();
  form.onsubmit = async (e) => {
    e.preventDefault();
    if (form.inert || seq !== panelLoadSeq) return;
    const body = { webui_url: $("editWebuiUrl").value.trim(), clear_token: $("webuiClear").checked,
      webui_token: $("webuiClear").checked ? "" : $("editWebuiToken").value.trim() };
    if (!body.webui_url && body.webui_token) return feedback("webuiError", "请同时填写 WebUI 地址。", "err");
    if (!body.webui_url && bot.webui_url && !confirm("确定移除扫码登录配置和已保存的 WebUI Token 吗？")) return;
    form.inert = true;
    feedback("webuiError", "正在保存…");
    try {
      await api("napcat/config", body, bot.bot_id);
      if (seq !== panelLoadSeq) return;
      removeNapcat(bot.bot_id);
      dialog.close();
      note("WebUI 配置已保存");
      refreshHub();
    } catch (error) {
      if (seq === panelLoadSeq) feedback("webuiError", error.message, "err");
    } finally {
      if (seq === panelLoadSeq) form.inert = false;
    }
  };
  dialog.showModal();
}

function renderCards(bots) {
  syncNapcat(bots, $("hubNapcat"));
  const snapshot = JSON.stringify(bots);
  if (snapshot === cardsSnapshot) return;
  cardsSnapshot = snapshot;
  const online = bots.filter((b) => b.active && b.status === "已连接").length;
  $("botCount").textContent = `已接入 ${bots.length} 个机器人 · ${online} 个 WS 已连接`;
  const cards = $("cards");
  cards.replaceChildren();
  if (!bots.length) {
    const empty = node("div", null, "empty panel");
    empty.append(avatar(1), node("h3", "还没有接入机器人"), node("p", "从下方连接 NapCat，或先在离线沙盒里试聊。"));
    cards.append(empty);
  }
  bots.forEach((bot, index) => {
    const { bot_id: id, name, bound, status } = bot;
    const card = node("article", null, "bot-card panel");
    const title = node("div", null, "flex");
    const info = node("div", null, "grow");
    const top = node("div", null, "tags");
    const tone = !bot.active ? " neutral" : status === "已连接" ? "" : " warm";
    top.append(node("h3", name), node("span", status, "tag dot" + tone));
    info.append(top, node("p", (bot.self_id ? "QQ " + bot.self_id : "QQ 待识别") + " · " + id, "meta"));
    title.append(avatar(index), info);
    const connection = node("div", null, "connection");
    const tags = node("div", null, "tags");
    tags.append(node("span", bot.mode === "ws_server" ? "反向 WS" : "正向 WS", "tag sky"),
      node("span", bound ? "已绑定 · " + bot.owner : "待绑定", bound ? "tag" : "tag warm"),
      button(bot.webui_url ? "WebUI 设置" : "配置扫码登录", () => editWebui(bot), "bare nap-settings"));
    connection.append(tags, node("p", bot.ws_url, "meta endpoint"));
    const actions = node("div", null, "actions");
    actions.append(button("调调味", () => openBot(id, name, bot), "primary"));
    if (!bound) {
      const pair = button("去绑定", () => beginPair(bot));
      pair.disabled = !bot.active;
      pair.title = bot.active ? "生成私聊绑定指令" : "请先启动机器人";
      actions.append(pair);
    }
    const toggle = (enabled) => hubMutation(() => api("switch", { enabled }, id), enabled ? "正在连接" : "已暂停");
    actions.append(button(bot.active ? "暂停" : "启动", () => toggle(!bot.active)));
    if (bot.active) actions.append(button("重连", () => toggle(true), "bare"));
    actions.append(button("删除", () => {
      if (confirm(`确定停止并删除「${name}」的接入配置？本地语料和设置会保留。`)) {
        hubMutation(() => api("delete", {}, id), "已删除接入配置");
      }
    }, "bare danger"));
    card.append(title, connection, actions);
    cards.append(card);
  });
}

async function refreshHub() {
  if (hubBusy) return;
  const seq = panelLoadSeq, ticket = ++hubRequest;
  try {
    const result = await request("bots");
    if (seq !== panelLoadSeq || ticket !== hubRequest) return;
    paintApi(result.api);
    renderCards(result.bots);
    feedback("hubStatus", "");
  } catch (e) {
    if (seq !== panelLoadSeq || ticket !== hubRequest) return;
    if (!cardsSnapshot) showLogin(e.message);
    else feedback("hubStatus", e.message, "err");
  }
}

function showHub() {
  navigate("hub");
  refreshHub();
  poll = setInterval(refreshHub, 5000);
}

async function hubMutation(fn, success, errorId = "hubStatus") {
  if (hubBusy || apiBusy) return note("请等待当前操作完成");
  const seq = panelLoadSeq;
  hubRequest++;
  hubBusy = $("hub").inert = $("hubActions").inert = true;
  feedback(errorId, "");
  try {
    await fn();
    if (seq !== panelLoadSeq) return;
    note(success);
    hubBusy = false;
    refreshHub();
  } catch (e) {
    if (seq === panelLoadSeq) feedback(errorId, e.message, "err");
  } finally {
    if (seq === panelLoadSeq) hubBusy = $("hub").inert = $("hubActions").inert = false;
  }
}

$("form").onsubmit = (e) => {
  e.preventDefault();
  const body = {
    bot_id: $("botid").value.trim(), name: $("botname").value.trim(), mode: wsMode,
    ws_url: $("wsurl").value.trim(), http_url: $("httpurl").value.trim(),
    webui_url: $("webuiUrl").value.trim(), webui_token: $("webuiToken").value.trim(),
    owner: $("ownerqq").value.trim(), self_id: $("selfid").value.trim(), access_token: $("token").value,
  };
  if (!body.bot_id && !body.self_id) return feedback("error", "请填写机器人 ID 或高级选项里的机器人 QQ 号", "err");
  if (body.webui_token && !body.webui_url) return feedback("error", "填写 WebUI Token 时请同时指定 WebUI 地址。", "err");
  const id = body.bot_id.toLowerCase() || "qq_" + body.self_id;
  if (cardsSnapshot && JSON.parse(cardsSnapshot).some((b) => b.bot_id === id) &&
      !confirm("将更新 " + id + " 的连接配置并重连，继续吗？")) return;
  const seq = panelLoadSeq;
  hubMutation(async () => {
    const result = await request("connect", body);
    if (seq !== panelLoadSeq) return;
    removeNapcat(result.bot_id);
    $("form").reset();
    chooseMode(wsMode);
    window.scrollTo(0, 0);
  }, "已保存，正在连接", "error");
};

function beginPair(bot) {
  if (apiBusy || hubBusy) return note("请等待当前操作完成");
  const seq = navigate("login");
  $("welcome").textContent = "绑定主人 QQ";
  $("explain").textContent = "指令仅限本人使用，5 分钟内有效。";
  $("join").hidden = false;
  $("connection").textContent = bot.name + " · " + bot.status;
  const renew = async () => {
    $("copy").disabled = $("renew").disabled = true;
    $("code").textContent = "正在生成…";
    $("waiting").textContent = "";
    try {
      const result = await api("pair", {}, bot.bot_id);
      if (seq !== panelLoadSeq) return;
      $("code").textContent = "绑定后台 " + result.code;
      $("copy").disabled = false;
      $("waiting").textContent = "等待私聊绑定…";
    } catch (e) {
      if (seq === panelLoadSeq) $("code").textContent = e.message;
    } finally {
      if (seq === panelLoadSeq) $("renew").disabled = false;
    }
  };
  $("renew").onclick = renew;
  $("copy").onclick = async () => {
    try {
      await navigator.clipboard.writeText($("code").textContent);
      if (seq === panelLoadSeq) note("指令已复制");
    } catch {
      if (seq === panelLoadSeq) note("请手动选中并复制绑定指令");
    }
  };
  renew();
  poll = setInterval(async () => {
    try {
      const result = await request("bots");
      if (seq !== panelLoadSeq) return;
      const current = result.bots.find((b) => b.bot_id === bot.bot_id);
      if (!current?.active) {
        showHub();
        note("机器人已暂停或删除");
      } else if (current.bound) {
        paintApi(result.api);
        openBot(bot.bot_id, current.name, current);
      } else $("connection").textContent = current.name + " · " + current.status;
    } catch (e) {
      if (seq === panelLoadSeq) $("waiting").textContent = e.message;
    }
  }, 2500);
}
$("cancel").onclick = showHub;

function showLogin(message) {
  navigate("login");
  $("welcome").textContent = "登录 QQ Bot Tuner";
  $("explain").textContent = message;
  $("retry").hidden = false;
}
$("retry").onclick = () => location.reload();
$("logout").onclick = () => {
  if (apiDirty && !confirm("未保存的 API 配置将被丢弃，确定退出吗？")) return;
  const seq = panelLoadSeq;
  hubMutation(async () => {
    await request("logout", {});
    if (seq !== panelLoadSeq) return;
    apiDirty = false;
    $("form").reset();
    $("apiForm").reset();
    $("cards").replaceChildren();
    cardsSnapshot = "";
    showLogin("已退出登录。请运行 ./start login 获取新的管理链接。");
  });
};

// Import previews only apply to the exact file, text and speaker selection that produced them.
const maxTextSize = 10 * 1024 * 1024;
function updateImportButtons() {
  $("impPreviewBtn").disabled = filePending || importing;
  $("impApplyBtn").disabled = filePending || importing || !previewReady ||
    (!$("optCorpus").checked && !$("optQuotes").checked);
}
function invalidatePreview() {
  previewSeq++;
  previewReady = false;
  $("impPreviewBox").hidden = true;
  $("sampleQuoteBox").open = false;
  for (const id of ["impSummary", "speakerChips", "samplePairs", "sampleQuotes"]) $(id).replaceChildren();
  feedback("impStatus", "");
  updateImportButtons();
}
function clearFile() {
  fileSeq++;
  filePending = false;
  impFilename = $("impFile").value = "";
  $("fileLabel").textContent = "点击选择文件，或拖拽到这里";
  $("dropZone").classList.remove("drag");
}
function clearImport() {
  clearFile();
  $("impText").value = $("impSpeaker").value = "";
  $("optCorpus").checked = true;
  $("optQuotes").checked = false;
  invalidatePreview();
}
$("impText").oninput = () => { clearFile(); invalidatePreview(); };
$("impSpeaker").oninput = invalidatePreview;
$("optCorpus").onchange = $("optQuotes").onchange = updateImportButtons;

async function loadFile(file) {
  if (!file || importing || busy) return;
  clearFile();
  invalidatePreview();
  $("impText").value = "";
  if (file.size > maxTextSize) return feedback("impStatus", "文件超过 10 MB，请拆分文件或使用 ./start import。", "err");
  const seq = panelLoadSeq, read = fileSeq;
  filePending = true;
  updateImportButtons();
  $("fileLabel").textContent = "正在读取…";
  try {
    const content = await file.text();
    if (seq !== panelLoadSeq || read !== fileSeq) return;
    impFilename = file.name;
    $("impText").value = content;
    $("fileLabel").textContent = file.name + " · 点击重新选择";
    feedback("impStatus", "文件已在本地读取，请解析预览。");
  } catch {
    if (seq === panelLoadSeq && read === fileSeq) {
      clearFile();
      feedback("impStatus", "文件读取失败，请重新选择。", "err");
    }
  } finally {
    if (seq === panelLoadSeq && read === fileSeq) {
      filePending = false;
      updateImportButtons();
    }
  }
}
$("impFile").onchange = (e) => loadFile(e.target.files[0]);
$("dropZone").ondragover = (e) => { e.preventDefault(); $("dropZone").classList.add("drag"); };
$("dropZone").ondragleave = () => $("dropZone").classList.remove("drag");
$("dropZone").ondrop = (e) => {
  e.preventDefault();
  $("dropZone").classList.remove("drag");
  if (e.dataTransfer.files.length !== 1) return feedback("impStatus", "请一次拖入一个文件", "err");
  loadFile(e.dataTransfer.files[0]);
};

function importBody() {
  const content = $("impText").value;
  if (!content.trim()) throw Error("请先粘贴聊天记录或选择文件。");
  if (new TextEncoder().encode(content).length > maxTextSize) throw Error("文本超过 10 MB，请拆分或使用 ./start import。");
  return { content, format: "auto", filename: impFilename || "手动粘贴", target_speaker: $("impSpeaker").value.trim() };
}

function renderPreview(data) {
  const solo = data.corpus_mode === "solo";
  const stats = [
    ["识别格式", data.format], ["原始消息", data.record_count], ["样本模式", data.corpus_mode],
    [solo ? "独立原话" : "前文 → 原话", data.pair_count], ["候选短句", data.quote_count],
  ];
  for (const [label, value] of stats) {
    const block = node("div", null, "stat");
    block.append(node("small", label), node("b", value));
    $("impSummary").append(block);
  }
  const selected = new Set($("impSpeaker").value.split(/[,，\n]/).map((s) => s.trim()).filter(Boolean));
  for (const sp of data.speakers) {
    const key = sp.user_id ? "qq:" + sp.user_id : "nick:" + sp.name;
    const chip = button(sp.label + " · " + sp.count, () => {
      if (selected.has(key)) selected.delete(key);
      else selected.add(key);
      $("impSpeaker").value = [...selected].join(", ");
      previewImport();
    }, "chip");
    chip.setAttribute("aria-pressed", selected.has(key));
    $("speakerChips").append(chip);
  }
  for (const pair of data.sample_pairs) {
    const item = node("div", null, "sample");
    item.append(node("small", solo ? "独立原话 · " + pair.speaker : "前文 · " + pair.trigger),
      node("p", (solo ? "" : "→ " + pair.speaker + " · ") + pair.reply));
    $("samplePairs").append(item);
  }
  if (!data.sample_pairs.length) $("samplePairs").append(node("p", "当前筛选条件下没有可导入的样本。", "meta"));
  $("sampleQuoteBox").hidden = !data.sample_quotes.length;
  for (const quote of data.sample_quotes) $("sampleQuotes").append(node("p", quote, "item"));
  $("impPreviewBox").hidden = false;
  feedback("impStatus", data.truncated ? `网页仅导入前 ${data.max_web_pairs} 条样本，完整导入请使用 ./start import。`
    : solo ? "单人记录 · 仅保留独立原话，不拼接前文。" : "已解析 · 请检查发言人和样本后确认导入。", data.truncated ? "" : "ok");
}

async function previewImport() {
  if (busy || importing || filePending) return;
  invalidatePreview();
  const seq = panelLoadSeq, ticket = previewSeq;
  feedback("impStatus", "正在解析…");
  try {
    const data = await api("import/preview", importBody());
    if (seq !== panelLoadSeq || ticket !== previewSeq) return;
    renderPreview(data);
    previewReady = true;
    updateImportButtons();
  } catch (e) {
    if (seq === panelLoadSeq && ticket === previewSeq) feedback("impStatus", e.message, "err");
  }
}
$("impPreviewBtn").onclick = previewImport;

$("impApplyBtn").onclick = async () => {
  if (busy || importing || !previewReady) return;
  const optQuotes = $("optQuotes").checked, optCorpus = $("optCorpus").checked;
  if (optQuotes && dirty) return feedback("impStatus", "导入语录前请先保存或撤销工作台中的修改。", "err");
  if (!optCorpus && !optQuotes) return;
  const seq = panelLoadSeq;
  importing = true;
  lockApp(true);
  updateImportButtons();
  corpusSeq++;
  feedback("impStatus", "正在写入本地语料库…");
  let committed = false;
  try {
    const result = await api("import/apply", { ...importBody(), import_corpus: optCorpus, import_quotes: optQuotes });
    if (seq !== panelLoadSeq) return;
    committed = true;
    corpus = result.corpus;
    clearImport();
    if (optQuotes) {
      // No snapshot from before this independent revision may be restored by Undo.
      historyStack = [];
      const data = await api("state");
      if (seq !== panelLoadSeq) return;
      installState(data);
      corpus = data.corpus;
    }
    const msg = `已导入 ${result.pairs_added} 条历史样本，新增 ${result.quotes_added} 条语录。`;
    feedback("impStatus", msg + (result.truncated ? "样本已按网页上限截取。" : ""), "ok");
  } catch (e) {
    if (seq === panelLoadSeq) feedback("impStatus", committed ? "已导入，请重新进入工作台以同步语录。 " + e.message : e.message, "err");
  } finally {
    if (seq === panelLoadSeq) {
      importing = false;
      lockApp(false);
      updateImportButtons();
      paint();
    }
  }
};

function renderBatches() {
  $("corpusTotal").textContent = corpus.total_pairs + " 条历史样本";
  updateMemoryControls(corpus.total_pairs);
  const selected = $("enrichBatch").value;
  $("enrichBatch").replaceChildren(new Option("全部批次", ""));
  const list = $("batchList");
  list.replaceChildren();
  if (!corpus.batches.length) list.append(node("p", "还没有导入或自动收集的样本", "empty"));
  for (const batch of corpus.batches) {
    $("enrichBatch").append(new Option(batch.name + " · " + batch.pair_count + " 条", batch.id));
    const row = node("div", null, "row item");
    const info = node("div", null, "grow batch-name");
    const live = batch.format === "live_auto";
    const title = live ? batch.name.replace(/^群自动收集 · /, "") : batch.name;
    info.append(node("span", live ? "群自动收集" : batch.format, live ? "tag" : "tag sky"), node("span", title));
    const time = new Date(batch.created_at * 1000).toLocaleString("zh-CN", { hour12: false });
    const target = !live && batch.target_speaker ? " · " + batch.target_speaker : "";
    info.append(node("small", `${batch.pair_count} 条 · ${time}${target}`, "meta"));
    row.append(info, button("删除", () => deleteBatch(batch), "bare danger"));
    list.append(row);
  }
  if (corpus.batches.some((b) => b.id === selected)) $("enrichBatch").value = selected;
  else if (selected) $("enrichConsent").checked = false;
  updateEnrichment();
}

// The profile is stored separately from editable settings. Reading or rebuilding it
// must not replace a draft, advance rev or change the undo stack.
function resetMemory() {
  personaMemory = null;
  memoryAction = "";
  memoryTotal = 0;
  $("memoryConsent").checked = false;
  $("memoryDetails").open = false;
  $("memoryDetails").hidden = true;
  $("memoryProfile").replaceChildren();
  $("memoryMeta").textContent = $("memoryHint").textContent = "";
  feedback("memoryMessage", "");
}

function showMemory(memory) {
  personaMemory = memory?.updated_at ? memory : null;
  const profile = $("memoryProfile");
  profile.replaceChildren();
  $("memoryDetails").hidden = !personaMemory;
  $("memoryDetails").open = !!personaMemory;
  if (personaMemory) {
    profile.append(node("p", memory.summary));
    for (const [label, value, tone] of [
      ["性格特征", memory.traits, "tag"],
      ["说话风格", memory.style],
      ["兴趣话题", memory.interests, "tag sky"],
      ["常用表达", memory.catchphrases, "tag warm"],
    ]) {
      const row = node("div", null, "memory-row");
      row.append(node("b", label));
      if (Array.isArray(value) && value.length) {
        const tags = node("div", null, "tags");
        for (const text of value) tags.append(node("span", text, tone));
        row.append(tags);
      } else row.append(node("p", typeof value === "string" && value || "暂无"));
      profile.append(row);
    }
  }
  updateMemoryControls();
}

function updateMemoryControls(total = memoryTotal) {
  if (total !== memoryTotal) $("memoryConsent").checked = false;
  memoryTotal = total;
  const mem = personaMemory;
  const building = memoryAction === "build";
  const changed = mem && mem.corpus_total !== total;
  const label = building ? "提炼中" : !mem ? "未提炼" : changed ? "语料有变化" : "已提炼";
  $("memoryBadge").textContent = label;
  $("memoryBadge").className = $("memoryLink").className = "tag" + (building || changed ? " warm" : mem ? "" : " neutral");
  $("memoryLink").textContent = "人物记忆 · " + label + " →";
  $("memoryMeta").textContent = mem
    ? `提炼时抽样 ${mem.sample_count} / ${mem.corpus_total} 条 · ${mem.model || "未知模型"} · 更新于 ${new Date(mem.updated_at * 1000).toLocaleString("zh-CN", { hour12: false })}` +
      (changed ? ` · 当前语料 ${total} 条` : "")
    : `当前语料 ${total} 条。提炼后可在这里查看人物画像、性格、说话风格、兴趣和常用表达。`;
  const missing = [];
  if (!total) missing.push("先导入聊天记录或收集群聊样本");
  if (!model) missing.push("在控制台配置对话模型、API 地址和 Key");
  $("memoryConsentWrap").hidden = active !== "demo";
  $("memoryConsent").disabled = !!memoryAction || !!missing.length;
  if (active === "demo" && !missing.length && !$("memoryConsent").checked) missing.push("勾选本次外发授权");
  $("memoryHint").textContent = !memoryAction && missing.length ? "请" + missing.join("，并") + "。" : "";
  $("memoryBuild").textContent = building ? "正在提炼…" : mem ? "刷新人物记忆" : "提炼人物记忆";
  $("memoryReload").disabled = !!memoryAction;
  $("memoryBuild").disabled = !!memoryAction || !!missing.length;
}

async function updateMemory(build) {
  const seq = panelLoadSeq, id = active;
  if (!id || memoryAction) return;
  // Returning to a bot during a build should follow the original request, never submit another one.
  let pending = memoryBuilds.get(id);
  if (build && !pending) {
    if ($("memoryBuild").disabled || (id === "demo" && !$("memoryConsent").checked)) return;
    const body = { sample_limit: 480 };
    if (id === "demo") body.allow_external_for_demo = true;
    $("memoryConsent").checked = false;
    pending = api("persona-memory/build", body, id);
    memoryBuilds.set(id, pending);
  }
  memoryAction = build ? "build" : "read";
  updateMemoryControls();
  feedback("memoryMessage", build ? "正在抽样提炼人物记忆…" : "正在读取本地档案…");
  try {
    const data = build ? await pending : await api("persona-memory", undefined, id);
    if (seq !== panelLoadSeq) return;
    showMemory(build ? data.persona_memory : data);
    feedback("memoryMessage", build ? "人物记忆已更新并保存在本地。" : "已读取最新本地档案。", "ok");
  } catch (e) {
    if (seq === panelLoadSeq) feedback("memoryMessage", e.message, "err");
  } finally {
    if (build && memoryBuilds.get(id) === pending) memoryBuilds.delete(id);
    if (seq === panelLoadSeq) {
      memoryAction = "";
      updateMemoryControls();
    }
  }
}

$("memoryLink").onclick = () => {
  if (busy) return;
  document.querySelector('[data-tab="1"]').click();
  $("memoryCard").scrollIntoView({ block: "start" });
  $("memoryCard").focus({ preventScroll: true });
};
$("memoryConsent").onchange = () => updateMemoryControls();
$("memoryReload").onclick = () => updateMemory(false);
$("memoryBuild").onclick = () => updateMemory(true);

// The server reports corpus-wide coverage, even when the job only covers one batch.
function resetEnrichment() {
  clearTimeout(enrichTimer);
  ++enrichSeq;
  enrichStatus = null;
  enrichAction = "";
  enrichStopping = false;
  $("autoCardsWrap").hidden = true;
  $("autoCards").checked = false;
  $("autoCards").disabled = true;
  $("enrichBatch").replaceChildren();
  $("enrichLimit").value = "200";
  $("enrichConsent").checked = false;
  $("enrichOptions").disabled = $("enrichRefresh").disabled = false;
  $("enrichStart").disabled = $("enrichStop").disabled = true;
  $("enrichBadge").className = "tag neutral";
  $("enrichBadge").textContent = "读取中…";
  $("enrichHint").textContent = "";
  for (const id of ["enrichTotal", "cardsDone", "vectorsDone"]) $(id).textContent = "—";
  for (const id of ["cardsProgress", "vectorsProgress"]) $(id).value = 0;
  feedback("enrichMessage", "");
}

function updateEnrichControls() {
  const running = !!enrichStatus?.running;
  const pending = !!enrichAction;
  const cards = $("doCards").checked, vectors = $("doVectors").checked;
  let hint = "";
  if (pending) hint = enrichAction === "auto" ? "正在更新自动标注…" : enrichAction === "start" ? "正在启动…" : "正在请求停止…";
  else if (running) hint = "后台运行中，进度自动刷新。";
  else if (!enrichStatus) hint = "请先获取增强进度。";
  else if (!enrichStatus.total) hint = "请先导入或收集历史样本。";
  else if (!cards && !vectors) hint = "请至少选择一项增强方式。";
  else if (!$("enrichLimit").value || !$("enrichLimit").validity.valid) hint = "单次条数须为 1–20,000 的整数。";
  else if (cards && !model) hint = "请先在控制台配置对话模型。";
  else if (vectors && !embeddingReady) hint = "请先在控制台配置向量模型。";
  else if (active === "demo" && !$("enrichConsent").checked) hint = "离线示例需要单独授权外发语料。";
  $("enrichHint").textContent = hint;
  $("enrichOptions").disabled = pending || running;
  $("enrichStart").disabled = !!hint;
  $("autoCards").disabled = pending || !enrichStatus;
  $("enrichStop").disabled = pending || !running || enrichStopping || !!enrichStatus?.auto_running;
  $("enrichRefresh").disabled = pending;
}

function paintEnrichment(data) {
  const ended = !data.running && (enrichStatus?.running || enrichAction === "start");
  enrichStatus = data;
  $("autoCardsWrap").hidden = active === "demo";
  $("autoCards").checked = !!data.auto_cards;
  if (data.total !== memoryTotal) updateMemoryControls(data.total);
  $("enrichTotal").textContent = data.total;
  for (const [name, count] of [["cards", data.cards_done], ["vectors", data.vectors_done]]) {
    $(name + "Done").textContent = count;
    $(name + "Progress").max = Math.max(data.total, 1);
    $(name + "Progress").value = count;
  }
  $("enrichBadge").className = "tag dot" + (data.last_error || (enrichStopping && data.running) ? " warm" : data.running ? "" : " neutral");
  $("enrichBadge").textContent = data.auto_running ? "自动标注中" : data.running ? (enrichStopping ? "正在停止" : "运行中")
    : data.last_error ? "增强失败" : enrichStopping ? "已停止" : ended ? "本次已结束" : "未运行";
  if (data.last_error) feedback("enrichMessage", "增强失败 · " + data.last_error + "。请检查模型配置或网络后重试，已完成的结果会保留。", "err");
  else if (!data.running && enrichStopping) feedback("enrichMessage", "已停止，重新开始时会跳过已完成的项目。", "ok");
  else if (ended) feedback("enrichMessage", "本次增强已结束。仍有缺失项时，可再次开始以继续处理。", "ok");
  else feedback("enrichMessage", "");
  if (!data.running) enrichStopping = false;
}

async function updateEnrichment(action = "") {
  if (enrichAction || !active) return;
  const seq = panelLoadSeq, ticket = ++enrichSeq;
  const current = () => seq === panelLoadSeq && ticket === enrichSeq;
  clearTimeout(enrichTimer);
  let body;
  if (action === "start") {
    updateEnrichControls();
    if ($("enrichStart").disabled) return;
    body = {
      do_cards: $("doCards").checked, do_vectors: $("doVectors").checked,
      batch_id: $("enrichBatch").value, limit: $("enrichLimit").valueAsNumber,
      allow_external_for_demo: active === "demo" && $("enrichConsent").checked,
    };
    $("enrichConsent").checked = false;
  } else if (action === "auto") {
    body = {enabled: $("autoCards").checked};
  } else if (action === "stop") {
    body = {};
  }
  enrichAction = action;
  updateEnrichControls();
  let retry = false;
  try {
    const suffix = action === "stop" || action === "auto" ? "/" + action : "";
    const data = await api("corpus/enrich" + suffix, body);
    if (!current()) return;
    if (action === "stop") enrichStopping = true;
    paintEnrichment(data);
  } catch (e) {
    if (!current()) return;
    $("enrichBadge").textContent = "状态待确认";
    $("enrichBadge").className = "tag dot warm";
    feedback("enrichMessage", e.message, "err");
    // A lost POST response may still mean the server started work. Only retry the read.
    retry = !!action;
  } finally {
    if (current()) {
      enrichAction = "";
      updateEnrichControls();
      if (enrichStatus?.running || retry) {
        enrichTimer = setTimeout(() => { if (current()) updateEnrichment(); }, 2000);
      }
    }
  }
}

$("enrichOptions").oninput = (e) => {
  if (e.target !== $("enrichConsent")) $("enrichConsent").checked = false;
  updateEnrichControls();
};
$("autoCards").onchange = () => updateEnrichment("auto");
$("enrichRefresh").onclick = () => updateEnrichment();
$("enrichStart").onclick = () => updateEnrichment("start");
$("enrichStop").onclick = () => updateEnrichment("stop");

async function deleteBatch(batch) {
  const warning = batch.format === "live_auto" ? "自动收集开启时，新发言仍会入库。" : "已提取的语录会保留。";
  if (busy || !confirm(`确定删除「${batch.name}」的全部历史样本？${warning}`)) return;
  const seq = panelLoadSeq;
  corpusSeq++;
  lockApp(true);
  try {
    const result = await api("corpus/delete", { batch_id: batch.id });
    if (seq !== panelLoadSeq) return;
    corpus = result.corpus;
    note("批次已删除");
  } catch (e) {
    if (seq === panelLoadSeq) note(e.message);
  } finally {
    if (seq === panelLoadSeq) {
      lockApp(false);
      paint();
    }
  }
}

$("refreshBatches").onclick = async () => {
  const seq = panelLoadSeq, ticket = ++corpusSeq;
  $("refreshBatches").disabled = true;
  try {
    const data = await api("state");
    if (seq !== panelLoadSeq || ticket !== corpusSeq) return;
    corpus = data.corpus;
    paint();
    note("已刷新批次");
  } catch (e) {
    if (seq === panelLoadSeq && ticket === corpusSeq) note(e.message);
  } finally {
    if (seq === panelLoadSeq) $("refreshBatches").disabled = false;
  }
};

// Quotes and stickers share the same revision, undo history and save action.
function thumbnail(id, label) {
  const image = node("img", null, "thumb");
  image.alt = label;
  image.loading = "lazy";
  image.src = "./b/" + encodeURIComponent(active) + "/asset/" + encodeURIComponent(id);
  return image;
}

function addBankItem(value, assetId) {
  if (busy) return;
  const text = value.trim();
  const bank = state.bank[assetId ? 1 : 0];
  const lines = text.split("\n");
  if (!text) return note(assetId ? "请先给表情包起个名字" : "请先输入语录");
  if (/[<>@＠{}\x00-\x09\x0b-\x1f]|https?:\/\//i.test(text)) return note("请移除链接、@、尖括号、花括号或控制字符");
  if (assetId && (lines.length > 1 || [...text].length > 60)) return note("表情包名称限 60 字以内，不能换行");
  if (!assetId && (lines.length > 4 || lines.some((line) => !line.trim() || [...line.trim()].length > 180))) {
    return note("连发最多 4 条，每条 1–180 字，不能有空行");
  }
  if (bank.length >= 800) return note("已达到 800 条上限，请先移除一些收藏");
  if (bank.some((row) => row.text === text || row.id === assetId)) return note(assetId ? "该图片或名称已收藏" : "这条语录已存在");
  const id = assetId || "u" + crypto.randomUUID().replaceAll("-", "");
  if (assetId) stickerNames.delete(id);
  change(() => bank.unshift({ id, text, on: true }));
  note("已加入" + (assetId ? "表情包库" : "语录库") + "，保存后生效");
  return true;
}
$("addBtn").onclick = () => {
  if (addBankItem($("add").value)) {
    $("add").value = $("search").value = "";
    renderLibrary();
  }
};

function renderLibrary() {
  const stickers = tab === 3;
  const bank = state.bank[stickers ? 1 : 0];
  $("heading").textContent = stickers ? "表情包库" : "语录库";
  $("counts").textContent = `已启用 ${bank.filter((row) => row.on).length} / ${bank.length}`;
  $("search").hidden = $("entry").hidden = stickers;
  $("stickerUploadWrap").hidden = !stickers;
  $("help").textContent = stickers
    ? "支持 PNG、JPEG、GIF 和 WebP，单张最大 16 MB。上传或私聊发送给机器人后，在缓存中命名收藏。移除收藏会保留缓存。"
    : "每条语录可换行连发，最多 4 条。语录和表情包名称不可包含链接、@、尖括号或花括号。";
  $("drawerTitle").textContent = stickers ? "从已缓存图片中收藏" : "从最近回复中收藏";
  renderList();
  if ($("drawer").open) renderChoices();
}
function renderList() {
  const stickers = tab === 3;
  const bank = state.bank[stickers ? 1 : 0];
  const query = stickers ? "" : $("search").value.trim().toLowerCase();
  const list = $("list");
  list.replaceChildren();
  for (const item of bank) {
    if (query && !item.text.toLowerCase().includes(query)) continue;
    const row = node("div", null, "row item" + (item.on ? "" : " off"));
    if (stickers) row.append(thumbnail(item.id, item.text));
    const toggle = node("input", null, "switch");
    toggle.type = "checkbox";
    toggle.checked = item.on;
    toggle.setAttribute("aria-label", "启用 " + item.text);
    toggle.onchange = () => change(() => { item.on = toggle.checked; });
    const remove = button("移除", () => change(() => bank.splice(bank.indexOf(item), 1)), "bare danger");
    row.append(node("span", item.text, "line"), toggle, remove);
    list.append(row);
  }
  if (!list.childElementCount) list.append(node("p", query ? "找不到匹配的语录" : "还没有收藏，先添加一条吧", "empty"));
}
$("search").oninput = renderList;

function renderChoices() {
  const choices = $("choices");
  choices.replaceChildren();
  if (tab === 2) {
    const saved = new Set(state.bank[0].map((item) => item.text));
    for (const text of recent) {
      const row = node("div", null, "row item");
      const collect = button(saved.has(text) ? "已收藏" : "＋ 收藏", () => addBankItem(text), "bare");
      collect.disabled = saved.has(text);
      row.append(node("span", text, "line"), collect);
      choices.append(row);
    }
  } else if (tab === 3) {
    const saved = new Set(state.bank[1].map((item) => item.id));
    for (const { id } of assets) {
      if (saved.has(id)) continue;
      const row = node("div", null, "row item");
      const input = node("input");
      input.type = "text";
      input.maxLength = 60;
      input.placeholder = "例如，震惊猫猫";
      input.setAttribute("aria-label", "表情包名称");
      input.value = stickerNames.get(id) || "";
      input.oninput = () => stickerNames.set(id, input.value);
      const collect = () => addBankItem(input.value, id);
      input.onkeydown = (e) => { if (e.key === "Enter" && !e.isComposing) collect(); };
      row.append(thumbnail(id, "缓存图片"), input, button("＋ 收藏", collect, "bare"));
      choices.append(row);
    }
  }
  if (!choices.childElementCount) choices.append(node("p", tab === 2 ? "近 14 天暂无文字回复" : "暂无待收藏的图片", "empty"));
}

$("drawer").ontoggle = async () => {
  const seq = panelLoadSeq, ticket = ++drawerSeq;
  if (!$("drawer").open || tab < 2) return;
  renderChoices();
  try {
    const data = await api("state");
    if (seq !== panelLoadSeq || ticket !== drawerSeq || !$("drawer").open || tab < 2) return;
    if (tab === 2) recent = data.recent;
    else assets = data.assets;
    if (!$("choices").contains(document.activeElement)) renderChoices();
  } catch (e) {
    if (seq === panelLoadSeq && ticket === drawerSeq) note(e.message);
  }
};

$("stickerUploadBtn").onclick = async () => {
  const file = $("stickerFile").files[0];
  if (busy || uploading) return;
  if (!file) return note("请先选择一张图片");
  if (file.size > 16 * 1024 * 1024) return note("图片不能超过 16 MB");
  const seq = panelLoadSeq;
  uploading = $("stickerUploadBtn").disabled = true;
  $("stickerUploadBtn").textContent = "上传中…";
  try {
    const data = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(Error("图片读取失败"));
      reader.readAsDataURL(file);
    });
    if (seq !== panelLoadSeq) return;
    const { id } = await api("sticker/upload", { data_base64: data });
    if (seq !== panelLoadSeq) return;
    drawerSeq++;
    assets = [{ id }, ...assets.filter((asset) => asset.id !== id)];
    if ($("stickerFile").files[0] === file) $("stickerFile").value = "";
    if (state.bank[1].some((item) => item.id === id)) return note("该图片已经收藏");
    if (tab === 3) {
      $("drawer").open = true;
      renderChoices();
      $("choices").scrollTop = 0;
      $("choices").querySelector("input")?.focus();
    }
    note("图片已缓存，请命名后收藏");
  } catch (e) {
    if (seq === panelLoadSeq) note(e.message);
  } finally {
    if (seq === panelLoadSeq) {
      uploading = $("stickerUploadBtn").disabled = false;
      $("stickerUploadBtn").textContent = "上传本地图片";
    }
  }
};

async function start() {
  const key = location.hash.slice(1);
  const seq = panelLoadSeq;
  if (key) {
    history.replaceState(null, "", location.pathname + location.search);
    try {
      await request("login", { key });
    } catch (e) {
      if (seq === panelLoadSeq) showLogin(e.message);
      return;
    }
  }
  if (seq === panelLoadSeq) showHub();
}
start();
