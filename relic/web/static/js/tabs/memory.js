import { confirmAction } from "../controls.js";
import { botApi, current, request, run } from "../api.js";
import { $, badge, button, feedback, format, icon, node, toast } from "../dom.js";

const maxTextBytes = 10 * 1024 * 1024;
const builds = new Map();

const jsonFields = [
  "正文必填，使用 text、content、message 或 raw_message。",
  "可选字段包括昵称（speaker / nickname / sender）、账号（user_id / uin）、时间（time / timestamp / date）和会话（group_id / chat_id）。",
];
const importFormats = new Map([
  ["qq_txt", {
    label: "时间线文本 (TXT)", tab: "时间线 TXT",
    notes: [
      "适合标准时间线格式的纯文本聊天记录。首行写日期、时间和昵称，可附账号 ID，下一行写正文。",
      "也可写成「[YYYY-MM-DD HH:MM:SS] 昵称: 内容」，时间外的方括号可省略。用「消息对象: 群名」分隔会话。",
    ],
    example: `2025-05-16 18:20:00 小明(10001)
周六去爬山吗？
2025-05-16 18:20:15 小雨(10002)
好啊，几点出发？`,
  }],
  ["json", {
    label: "JSON",
    notes: ["适合整份聊天记录。消息对象组成一个数组，可直接放在顶层，也可放在 messages、records、chatHistory 或 data 下。", ...jsonFields],
    example: `[
  {"speaker":"小明","text":"周六去爬山吗？"},
  {"speaker":"小雨","text":"好啊，几点出发？"}
]`,
  }],
  ["jsonl", {
    label: "JSONL",
    notes: ["适合逐条导出的大文件。每行一个 JSON 对象，行尾不加逗号，外层不加方括号。", ...jsonFields],
    example: `{"speaker":"小明","text":"周六去爬山吗？"}
{"speaker":"小雨","text":"好啊，几点出发？"}`,
  }],
  ["csv", {
    label: "CSV / TSV",
    notes: [
      "适合表格导出。CSV 使用逗号分列，TSV 使用制表符分列。",
      "第一行是表头，须包含 text、content、message、msg、内容、消息 或 正文 中的一列。",
      "可选列包括 speaker / 昵称 / 发送者、user_id / qq、time / 时间 和 group_id / 群号。",
    ],
    example: `昵称,内容
小明,周六去爬山吗？
小雨,好啊，几点出发？`,
  }],
  ["lines", {
    label: "纯文本 / 语录行", tab: "纯文本",
    notes: [
      "适合直接粘贴聊天片段或单人语录。每行一条正文，无需时间和表头。",
      "多人对话请写成「昵称：内容」，至少两行且占半数以上。只写正文时，每行按独立原话收录。",
    ],
    example: `好啊，几点出发？
我带点水果吧
山顶见！`,
  }],
]);

function formatName(id) {
  return id === "live_auto" ? "群自动收集" : importFormats.get(id)?.label || id;
}

function initFormatGuide(s, fill) {
  let activeId;
  function show(id) {
    activeId = id;
    const active = importFormats.get(id);
    for (const chip of $("formatChoices").children) chip.setAttribute("aria-pressed", chip.value === id);
    $("formatNotes").replaceChildren(...active.notes.map((text) => node("p", text)));
    $("formatExample").textContent = active.example;
  }
  for (const [id, entry] of importFormats) {
    $("importFormat").append(new Option(entry.label, id));
    const chip = button(entry.tab || entry.label, () => show(id), "chip");
    chip.value = id;
    $("formatChoices").append(chip);
  }
  show("qq_txt");
  $("useExample").onclick = async () => {
    const text = $("content").value;
    if (text.trim() && ![...importFormats.values()].some((entry) => entry.example === text)
      && !await confirmAction("填入示例会替换当前内容并清空发言人筛选，继续吗？", {
        title: "填入示例", confirmLabel: "确认替换", signal: s.controller.signal,
      })) return;
    if (!current(s) || !$("importDialog").open || $("content").value !== text) return;
    $("formatGuide").open = false;
    fill(activeId, importFormats.get(activeId).example);
  };
  $("copyExample").onclick = async () => {
    try {
      await navigator.clipboard.writeText(importFormats.get(activeId).example);
      toast("已复制示例。");
    } catch {
      window.getSelection().selectAllChildren($("formatExample"));
      toast("浏览器未允许复制，已选中示例，请手动复制。");
    }
  };
  return show;
}

function paintImportSummary(data) {
  const { stats, truncated, pair_count } = data;
  const summary = $("importSummary");
  summary.replaceChildren();
  for (const [label, value] of [
    ["识别格式", formatName(data.format)],
    ["提取模式", data.corpus_mode === "solo" ? "独立原话" : "对话对"],
    ["原始消息", format(data.record_count) + " 条"],
    ["可导入", format(pair_count) + " 条"],
  ]) {
    const item = node("div");
    item.append(node("small", label), node("strong", value));
    summary.append(item);
  }
  const reasons = {
    empty: "空消息", "len<2": "少于 2 字", has_url: "含链接", media_only: "仅含媒体",
    system_noise: "系统提示", "len>360": "超过 360 字", "lines>4": "超过 4 行", "line>180": "单行超长",
  };
  const hints = [];
  if (stats.filtered_total) {
    const detail = Object.entries(stats.filtered_reasons).map(([key, n]) => `${reasons[key] || key} ${format(n)}`);
    hints.push(`已过滤 ${format(stats.filtered_total)} 条` + (detail.length ? `（${detail.join("、")}）` : ""));
  }
  if (stats.duplicate_count) hints.push(`去重 ${format(stats.duplicate_count)} 条`);
  if (stats.speaker_mismatch) hints.push(`非目标发言人 ${format(stats.speaker_mismatch)} 条`);
  if (stats.time_gap_skipped) hints.push(`因间隔超过 10 分钟或时间倒序跳过 ${format(stats.time_gap_skipped)} 对`);
  $("importStats").textContent = hints.join(" · ");
  feedback("importTruncated", truncated ? `已截断，本次仅导入前 ${format(data.max_web_pairs)} 条。可拆分文件后再导入。` : "", "warn");
  feedback("emptyHint", pair_count ? "" : data.empty_hint || "没有可导入的原话，请检查内容或调整筛选。", "warn");
}

const minute = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
});

function paintWorkspaceValidity(s) {
  const input = $("harnessWorkspace");
  const path = (s.state.harness_workspace || "").trim();
  let error = "";
  if (path && (!path.startsWith("/") || path.split("/").includes(".."))) {
    error = "工作目录须以 / 开头，且不能包含 .. 路径段。";
  } else if ([...path].length > 512 || /[\p{C}\p{Z}]/u.test(path.replaceAll(" ", ""))) {
    error = "工作目录最多 512 个字符，且不能包含不可打印字符。";
  }
  // 后端始终校验目录。隐藏输入框时只撤销无效路径，保留可复用的有效目录。
  if (error && (s.state.reply_mode !== "ai" || !s.state.allow_harness_tools)) {
    input.value = s.state.harness_workspace = s.saved.harness_workspace || "";
    error = "";
  }
  input.setCustomValidity(error);
  input.setAttribute("aria-invalid", String(!!error));
  if ($("workspaceError").textContent !== error) feedback("workspaceError", error, "err");
  return error;
}

export function validateMemory(s) {
  const error = paintWorkspaceValidity(s);
  if (error) {
    $("harnessWorkspace").scrollIntoView({ block: "nearest" });
    throw Error(error);
  }
}

function paintPersonaLength() {
  $("personaLength").textContent = $("persona").value.length + " / " + $("persona").maxLength;
}

export function paintMemoryDraft(s) {
  const ai = s.state.reply_mode === "ai";
  $("replyAI").checked = ai;
  $("replyCorpus").checked = !ai;
  $("replyModeHint").textContent = ai ? "AI 结合人格设定和长期记忆生成回复，无需导入语料。" : "从已导入或收集的语料中挑选原话回复。";
  $("personaLabel").textContent = ai ? "AI 人格设定（System Prompt）" : "补充人设";
  $("persona").placeholder = ai ? "描写角色的身份、性格、口癖、回答风格与边界；AI 将按此人格自由回复" : "补充角色的性格、说话方式和选句偏好";
  $("persona").value = s.state.persona;
  paintPersonaLength();
  $("harnessTools").hidden = !ai;
  $("allowHarnessTools").checked = !!s.state.allow_harness_tools;
  $("workspaceField").hidden = !ai || !s.state.allow_harness_tools;
  $("harnessWorkspace").value = s.state.harness_workspace || "";
  paintWorkspaceValidity(s);
  s.refreshMemoryControls?.();
}

export function paintMemoryControls(s, config) {
  const mem = s.persona_memory;
  const hasMemory = !!mem?.summary;
  const total = s.corpus.total_pairs;
  const ai = s.saved.reply_mode === "ai";
  const manualOnly = ai && !total;
  $("openBuild").hidden = manualOnly;
  const empty = $("profile").querySelector(".empty span");
  if (empty) empty.textContent = manualOnly ? "点击「添加记忆」，先写一段人物概述。" : "添加人物概述，或从语料中提炼。";
  $("autoLabelNotice").hidden = !(s.bot.auto_cards ?? s.enrichment?.auto_cards);
  const changed = hasMemory && mem.sample_count > 0 && mem.corpus_total !== total;
  badge("memoryBadge", "语料已变化", "warn");
  $("memoryBadge").hidden = !changed;
  $("buildLabel").textContent = s.building ? "提炼中…" : hasMemory ? "重新提炼" : "提炼人物记忆";
  $("addMemory").disabled = !!s.building;
  for (const edit of $("profile").querySelectorAll(".pm-edit")) edit.disabled = !!s.building;
  const hint = !total ? "请先导入或收集语料" : !config.ready ? "请先配置对话模型" : "";
  $("openBuild").disabled = $("buildMemory").disabled = !!s.building || !!hint;
  $("openBuild").title = $("buildMemory").title = hint;
  const updated = hasMemory && mem.updated_at ? "更新于 " + minute.format(mem.updated_at * 1000) : "";
  $("memoryMeta").textContent = [updated, ai && "长期记忆会加入 AI 提示词", !manualOnly && hint].filter(Boolean).join(" · ");
  $("memoryMeta").title = hasMemory && mem.model ? `抽样 ${format(mem.sample_count)} / ${format(mem.corpus_total)} 条 · ${mem.model}` : "";
}

const memoryFields = {
  summary: { title: "人物概述", glyph: "pmUser", limit: 1600 },
  style: { title: "说话风格", glyph: "talk", limit: 600 },
  traits: { title: "性格特点", glyph: "smile", limit: 40, max: 12 },
  interests: { title: "兴趣爱好", glyph: "target", limit: 40, max: 16 },
  catchphrases: { title: "常用表达", glyph: "trackReceived", limit: 60, max: 20 },
};

function memoryText(value) {
  return Array.isArray(value) ? value.join("、") : value;
}

function editMemory(s, key, repaint) {
  if (s.building) return;
  const modal = $("memoryDialog"), form = $("memoryEditor"), fields = $("memoryFields");
  const kind = $("memoryKind"), conflict = form.querySelector(".pm-conflict");
  const adding = !key;
  let original = structuredClone(s.persona_memory);
  $("memoryTitle").textContent = adding ? "添加记忆" : "编辑" + memoryFields[key].title;
  $("memoryCategory").hidden = !adding || !original.summary;
  kind.replaceChildren(...Object.entries(memoryFields).map(([id, spec]) => new Option(spec.title, id)));
  kind.value = key || "summary";
  kind.disabled = $("saveMemory").disabled = false;
  conflict.hidden = true;
  feedback("memoryError");

  const list = node("div", null, "pm-inputs"), hint = node("small");
  const more = button("再加一条", () => append("").focus(), "thin");
  fields.replaceChildren(list, hint, more);
  function describe() {
    const { title, limit, max } = memoryFields[kind.value];
    more.hidden = adding || !max;
    more.disabled = list.childElementCount >= max;
    hint.textContent = max ? `${title}最多 ${max} 项，每项不超过 ${limit} 字。`
      : title + "最多 " + limit + " 字。" + (adding && original[kind.value] ? "新内容会追加在原文末尾。" : "");
    if (adding) list.querySelector("textarea").setAttribute("aria-label", title);
  }
  function append(text) {
    const { title, max } = memoryFields[kind.value];
    const row = node("div", null, "flex");
    const input = node("textarea");
    input.rows = !adding && max ? 1 : 5;
    input.value = text;
    input.placeholder = adding && !original.summary ? "先写一段人物概述，再补充兴趣和常用表达等记忆" : "输入记忆内容";
    input.setAttribute("aria-label", title);
    row.append(input);
    if (!adding && max) {
      const remove = button(null, () => { row.remove(); describe(); }, "danger");
      remove.setAttribute("aria-label", "移除此项");
      remove.append(icon("trash"));
      row.append(remove);
    }
    list.append(row);
    describe();
    return input;
  }
  if (adding) append("");
  else if (Array.isArray(original[key])) original[key].forEach(append);
  else append(original[key]);
  kind.onchange = describe;
  describe();

  function payload() {
    const name = kind.value, { title, limit, max } = memoryFields[name];
    const values = [...list.querySelectorAll("textarea")].map(input => input.value.trim());
    if (values.some(value => !value) && (adding || name !== "style")) throw Error("请填写" + title + "。");
    const updated = Object.fromEntries(Object.keys(memoryFields).map(k => [k, original[k]]));
    if (max) {
      const items = adding ? [...original[name], ...values] : values;
      if (items.length > max) throw Error(title + "最多 " + max + " 项，请先编辑已有内容。");
      if (items.some(value => [...value].length > limit)) throw Error(title + "每项最多 " + limit + " 字。");
      updated[name] = items;
    } else {
      const text = adding && original[name] ? original[name] + "\n" + values[0] : values[0];
      if ([...text].length > limit) throw Error(title + "合计不能超过 " + limit + " 字。");
      updated[name] = text;
    }
    return { original, ...updated };
  }

  form.onsubmit = event => {
    event.preventDefault();
    if ($("saveMemory").disabled) return;
    run(s, form, "memoryError", async () => {
      let data;
      try {
        data = await botApi(s, "/persona-memory", payload(), "PUT");
      } catch (error) {
        if (error.message !== "人物记忆已更新，请刷新后重试") throw error;
        const latest = await botApi(s, "/persona-memory");
        if (!current(s)) return;
        s.persona_memory = latest;
        repaint();
        conflict.hidden = false;
        $("memoryLatest").textContent = memoryText(latest[kind.value]) || "此项为空";
        kind.disabled = $("saveMemory").disabled = true;
        $("memoryMerge").onclick = () => {
          original = latest;
          conflict.hidden = true;
          kind.disabled = $("saveMemory").disabled = false;
          describe();
          feedback("memoryError", adding ? "请核对要追加的记忆，再保存。" : "保存后将替换此分类，其他分类保留最新内容。", "warn");
        };
        feedback("memoryError", "档案已被更新，你的编辑已保留。请先核对最新内容。", "warn");
        return;
      }
      if (!current(s)) return;
      s.persona_memory = data.persona_memory;
      modal.close();
      repaint();
      feedback("memoryMsg", "长期记忆已保存。", "good");
    });
  };
  $("cancelMemory").onclick = () => modal.close();
  modal.oncancel = event => { if (form.inert) event.preventDefault(); };
  modal.showModal();
  (adding && original.summary ? kind : list.querySelector("textarea")).focus();
}

export function initMemory(s, { getConfig, patchRole }) {
  s.refreshMemoryControls = () => paintMemoryControls(s, getConfig());
  for (const mode of [$("replyCorpus"), $("replyAI")]) {
    mode.onchange = () => {
      s.state.reply_mode = mode.value;
      paintMemoryDraft(s);
      s.updateDraft();
    };
  }
  $("persona").oninput = () => {
    s.state.persona = $("persona").value;
    paintPersonaLength();
    s.updateDraft();
  };
  $("allowHarnessTools").onchange = () => {
    s.state.allow_harness_tools = $("allowHarnessTools").checked;
    paintMemoryDraft(s);
    s.updateDraft();
  };
  $("harnessWorkspace").oninput = () => {
    s.state.harness_workspace = $("harnessWorkspace").value;
    paintWorkspaceValidity(s);
    s.updateDraft();
  };
  $("addMemory").onclick = () => editMemory(s, null, paintMemory);

  function paintMemory() {
    const profile = $("profile"), mem = s.persona_memory;
    profile.replaceChildren();
    for (const [key, { title, glyph }] of Object.entries(memoryFields)) {
      const text = memoryText(mem?.[key]);
      if (!text) continue;
      const row = node("div", null, "pm-note"), content = node("div", null, "grow");
      const heading = node("h3", title);
      heading.prepend(icon(glyph));
      const description = node("p", text);
      content.append(heading, description);
      const chars = [...text];
      if (chars.length > 112 || text.split("\n").length > 4) {
        const expand = button("展开", () => show(expand.getAttribute("aria-expanded") !== "true"), "bare pm-expand");
        function show(open) {
          description.textContent = open ? text : chars.slice(0, 100).join("").split("\n").slice(0, 3).join("\n") + "…";
          expand.textContent = open ? "收起" : "展开";
          expand.setAttribute("aria-expanded", open);
        }
        show(false);
        content.append(expand);
      }
      const edit = button(null, () => editMemory(s, key, paintMemory), "bare pm-edit");
      edit.setAttribute("aria-label", "编辑" + title);
      edit.setAttribute("aria-haspopup", "dialog");
      edit.append(icon("pmPencil"));
      row.append(content, edit);
      profile.append(row);
    }
    if (!profile.childElementCount) {
      const empty = node("div", null, "empty");
      empty.append(node("strong", "还没有长期记忆"), node("span"));
      profile.append(empty);
    }
    paintMemoryControls(s, getConfig());
  }

  s.refreshMemory = () => run(s, null, null, async () => {
    if (s.building || $("memoryDialog").open) return;
    const before = s.persona_memory;
    const latest = await botApi(s, "/persona-memory");
    if (s.building || $("memoryDialog").open || before !== s.persona_memory) return;
    if (JSON.stringify(before) === JSON.stringify(latest)) return;
    s.persona_memory = latest;
    paintMemory();
  });

  async function buildMemory() {
    if (!current(s) || s.building) return;
    let pending = builds.get(s.id);
    if (!pending) {
      if (!$("sampleLimit").reportValidity()) return;
      $("buildDialog").close();
      pending = request(s.path + "/persona-memory/build", { body: { sample_limit: $("sampleLimit").valueAsNumber } });
      builds.set(s.id, pending);
    }
    s.building = true;
    paintMemoryControls(s, getConfig());
    feedback("memoryMsg", "正在抽样提炼人物记忆…");
    try {
      const data = await pending;
      if (!current(s)) return;
      s.persona_memory = data.persona_memory;
      paintMemory();
      feedback("memoryMsg", "已更新人物记忆。", "good");
    } catch (e) {
      if (current(s)) feedback("memoryMsg", e.message, "err");
    } finally {
      if (pending === builds.get(s.id)) builds.delete(s.id);
      if (current(s)) {
        s.building = false;
        paintMemoryControls(s, getConfig());
      }
    }
  }

  function invalidateImport() {
    s.previewSeq++;
    s.preview = null;
    $("import").disabled = true;
    $("preview").disabled = false;
    $("previewBox").hidden = true;
    $("speakers").replaceChildren();
    $("samples").replaceChildren();
    $("importFixes").replaceChildren();
    feedback("importMsg");
  }

  function importBody() {
    const content = $("content").value;
    if (!content.trim()) throw Error("请先选择文件或粘贴聊天记录。");
    if (new TextEncoder().encode(content).length > maxTextBytes) throw Error("文本超过 10 MB，请拆分文件或使用命令行导入。");
    return {
      content, filename: s.filename || "手动粘贴", format: $("importFormat").value,
      mode: $("importMode").value, target_speaker: $("speaker").value.trim(),
    };
  }

  function importError(message) {
    feedback("importMsg", message, "err");
    $("importMsg").scrollIntoView({ block: "nearest" });
  }

  async function previewImport() {
    invalidateImport();
    const ticket = s.previewSeq;
    try {
      const body = importBody();
      $("preview").disabled = true;
      feedback("importMsg", "正在解析…");
      const data = await botApi(s, "/import/preview", body);
      if (ticket !== s.previewSeq || !current(s)) return;
      const solo = data.corpus_mode === "solo";
      feedback("importMsg");
      paintImportSummary(data);
      $("previewBox").hidden = false;
      $("speakerFilters").hidden = !data.speakers.length;
      const selected = new Set(body.target_speaker.split(/[,，]/).map((v) => v.trim()).filter(Boolean));
      for (const speaker of data.speakers) {
        const key = speaker.user_id ? "qq:" + speaker.user_id : "nick:" + speaker.name;
        const chip = button(speaker.label + " · " + format(speaker.count), () => {
          if (selected.has(key)) selected.delete(key);
          else selected.add(key);
          $("speaker").value = [...selected].join(", ");
          previewImport();
        }, "chip");
        chip.setAttribute("aria-pressed", selected.has(key));
        $("speakers").append(chip);
      }
      $("samplePreview").hidden = !data.sample_pairs.length;
      if (!data.pair_count) {
        if (!solo) $("importFixes").append(button("改用独立原话并预览", () => {
          $("importMode").value = "solo";
          previewImport();
        }, "thin"));
        if (body.target_speaker) $("importFixes").append(button("清空发言人并预览", () => {
          $("speaker").value = "";
          previewImport();
        }, "thin"));
      }
      for (const sample of data.sample_pairs) {
        const row = node("div", null, "item");
        row.append(node("small", solo ? "独立原话 · " + sample.speaker : "前文 · " + sample.trigger),
          node("p", (solo ? "" : "→ " + sample.speaker + " · ") + sample.reply));
        $("samples").append(row);
      }
      if (data.pair_count) {
        s.preview = body;
        $("import").disabled = false;
      }
      const result = !data.pair_count ? "emptyHint" : data.truncated ? "importTruncated" : "importSummary";
      $(result).scrollIntoView({ block: "nearest" });
    } catch (e) {
      if (current(s) && ticket === s.previewSeq) importError(e.message);
    } finally {
      if (current(s) && ticket === s.previewSeq) $("preview").disabled = false;
    }
  }

  function paintBatches() {
    const { total_pairs, batches } = s.corpus;
    $("corpusCount").textContent = `${format(total_pairs)} 条语料 · ${format(batches.length)} 个批次`;
    const table = $("batches");
    table.replaceChildren();
    if (!batches.length) {
      const row = node("tr"), empty = node("td", "暂无语料，可导入聊天记录或粘贴原话。", "empty");
      empty.colSpan = 5;
      row.append(empty);
      table.append(row);
    }
    for (const b of batches) {
      const row = node("tr");
      const name = node("div", null, "batch-name"), info = node("div");
      info.append(node("strong", b.name));
      if (b.format !== "live_auto" && b.target_speaker) info.append(node("small", b.target_speaker));
      name.append(icon("fileIcon"), info);
      const remove = button(null, async () => {
        if (!await confirmAction(`删除批次「${b.name}」的全部语料？已有的人物记忆将保留。`, {
          title: "删除语料批次", confirmLabel: "确认删除", signal: s.controller.signal,
        })) return;
        changeCorpus("/corpus/delete", { batch_id: b.id });
      }, "bare batch-delete");
      remove.title = "删除批次";
      remove.setAttribute("aria-label", "删除批次 " + b.name);
      remove.append(icon("trash"));
      for (const [label, value] of [
        ["批次名称", name], ["文件格式", formatName(b.format)], ["导入时间", minute.format(b.created_at * 1000)],
        ["语料条数", format(b.pair_count) + " 条"], ["操作", remove],
      ]) {
        const cell = node("td");
        cell.dataset.label = label;
        cell.append(value);
        row.append(cell);
      }
      table.append(row);
    }
  }

  function changeCorpus(endpoint, body) {
    const applying = endpoint === "/import/apply";
    const output = applying ? "importMsg" : "corpusMsg";
    run(s, $(applying ? "importCard" : "corpusCard"), output, async () => {
      const ticket = ++s.corpusSeq;
      const previousMemory = s.persona_memory;
      feedback(output, applying ? "正在导入…" : "正在更新批次…");
      const data = await botApi(s, endpoint, body);
      if (!current(s) || ticket !== s.corpusSeq) return;
      s.corpus = data.corpus;
      if (applying) {
        clearSource();
        $("speaker").value = "";
        $("importFormat").value = $("importMode").value = "auto";
        $("importDialog").close();
      }
      feedback("corpusMsg", applying ? "已导入 " + format(data.pairs_added) + " 条原话。" : body ? "已删除批次。" : "已刷新批次。", "good");
      paintBatches();
      patchRole(s, { corpus_total: s.corpus.total_pairs });
      // A refresh started before a build finished must not replace its newer profile.
      if (endpoint === "/state" && !s.building && previousMemory === s.persona_memory) {
        s.persona_memory = data.persona_memory;
        paintMemory();
      } else {
        paintMemoryControls(s, getConfig());
      }
    });
  }

  const filePrompt = $("fileName").textContent, fileHint = $("fileMeta").textContent;
  function clearSource(keepText = false) {
    ++s.fileSeq;
    invalidateImport();
    s.filename = $("file").value = "";
    $("fileName").textContent = filePrompt;
    $("fileMeta").textContent = fileHint;
    $("clearFile").hidden = true;
    $("contentLabel").textContent = "或粘贴聊天记录";
    if (!keepText) $("content").value = "";
  }

  async function readFile(files) {
    const file = files[0], count = files.length;
    if (!file) return;
    clearSource(true);
    if (count !== 1) return importError("请一次选择一个文件。");
    if (!/\.(txt|csv|tsv|json|jsonl)$/i.test(file.name)) return importError("请选择 TXT、CSV、TSV、JSON 或 JSONL 文件。");
    if (file.size > maxTextBytes) return importError("文件超过 10 MB，请拆分文件或使用命令行导入。");
    const ticket = s.fileSeq;
    const size = file.size < 1024 ? file.size + " B" : file.size < 1024 ** 2
      ? (file.size / 1024).toFixed(1) + " KB" : (file.size / 1024 ** 2).toFixed(1) + " MB";
    $("fileName").textContent = file.name;
    $("fileMeta").textContent = size + " · 点击更换文件";
    $("clearFile").hidden = false;
    $("contentLabel").textContent = "文件内容（可编辑）";
    $("content").value = "";
    $("preview").disabled = true;
    feedback("importMsg", "正在读取文件…");
    try {
      const content = await file.text();
      if (!current(s) || ticket !== s.fileSeq) return;
      $("content").value = content;
      s.filename = file.name;
      previewImport();
    } catch {
      if (!current(s) || ticket !== s.fileSeq) return;
      clearSource();
      importError("文件读取失败，请重新选择或粘贴聊天记录。");
    }
  }

  paintMemory();
  if (builds.has(s.id)) buildMemory();
  $("openBuild").onclick = () => $("buildDialog").showModal();
  $("closeBuild").onclick = () => $("buildDialog").close();
  $("buildMemory").onclick = buildMemory;
  $("openImport").onclick = () => $("importDialog").showModal();
  $("closeImport").onclick = () => { if (!$("importCard").inert) $("importDialog").close(); };
  $("importDialog").oncancel = (e) => { if ($("importCard").inert) e.preventDefault(); };
  const showFormat = initFormatGuide(s, (id, example) => {
    clearSource();
    $("content").value = example;
    $("contentLabel").textContent = "示例内容（可编辑）";
    $("importFormat").value = id;
    $("importMode").value = "auto";
    $("speaker").value = "";
    previewImport();
  });
  $("chooseFile").onclick = () => $("file").click();
  $("file").onchange = () => readFile($("file").files);
  $("clearFile").onclick = () => clearSource();
  const drop = $("fileDrop");
  drop.ondragover = (e) => {
    e.preventDefault();
    drop.classList.add("dragging");
  };
  drop.ondragleave = (e) => {
    if (!drop.contains(e.relatedTarget)) drop.classList.remove("dragging");
  };
  drop.ondrop = (e) => {
    e.preventDefault();
    drop.classList.remove("dragging");
    readFile(e.dataTransfer.files);
  };
  $("content").oninput = () => clearSource(true);
  $("importFormat").onchange = () => {
    if ($("importFormat").value !== "auto") showFormat($("importFormat").value);
    invalidateImport();
  };
  $("importMode").onchange = $("speaker").oninput = invalidateImport;
  $("preview").onclick = () => previewImport();
  $("import").onclick = () => { if (s.preview) changeCorpus("/import/apply", s.preview); };
  $("refreshBatches").onclick = () => changeCorpus("/state");
  $("disableAutoLabel").onclick = () => run(s, $("corpusCard"), "corpusMsg", async () => {
    const data = await botApi(s, "/corpus/enrich/auto", { enabled: false });
    patchRole(s, { auto_cards: data.auto_cards });
    paintMemoryControls(s, getConfig());
    feedback("corpusMsg", "已关闭自动标注。", "good");
  });
  paintBatches();
}
