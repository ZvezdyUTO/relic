import { authCancelled, botApi, current, request, run } from "../api.js";
import { $, badge, button, date, feedback, format, node, toast } from "../dom.js";

const maxTextBytes = 10 * 1024 * 1024;
const builds = new Map();

const jsonFields = [
  "正文必填，使用 text、content、message 或 raw_message。",
  "可选字段包括昵称（speaker / nickname / sender）、账号（user_id / qq / uin）、时间（time / timestamp / date）和会话（group_id / chat_id）。",
];
const importFormats = new Map([
  ["qq_txt", {
    label: "QQ 导出 TXT", tab: "QQ TXT",
    notes: [
      "适合 QQ 导出的聊天记录。首行写日期、时间和昵称，可附 QQ 号，下一行写正文。",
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

function initFormatGuide(fill) {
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
  $("useExample").onclick = () => {
    const text = $("content").value;
    if (text.trim() && ![...importFormats.values()].some((entry) => entry.example === text)
      && !confirm("填入示例会替换当前内容并清空发言人筛选，继续吗？")) return;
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

export function paintMemoryControls(s, config) {
  const mem = s.persona_memory;
  const hasMemory = !!mem?.summary;
  const total = s.enrichment?.total ?? s.corpus.total_pairs;
  const changed = hasMemory && mem.corpus_total !== total;
  badge("memoryBadge", s.building ? "提炼中" : changed ? "语料已变化" : hasMemory ? "已提炼" : "未提炼",
    changed ? "warn" : hasMemory ? "good" : "");
  $("buildMemory").textContent = s.building ? "正在抽样提炼…" : hasMemory ? "更新人物记忆" : "提炼人物记忆";
  const hint = !total ? "请先导入或收集语料。" : !config.ready ? "请先在模型与 API 中配置对话模型。" : "";
  $("buildMemory").disabled = !!s.building || !!s.reading || !!hint;
  $("reloadMemory").disabled = !!s.building || !!s.reading;
  const info = hasMemory ? `抽样 ${format(mem.sample_count)} / ${format(mem.corpus_total)} 条 · ${mem.model} · ${date(mem.updated_at)}` : "";
  $("memoryMeta").textContent = [info, hint].filter(Boolean).join(" · ");
}

export function updateJobControls(s, config) {
  const job = s.enrichment;
  if (!$("doCards")) return;
  const cards = $("doCards").checked, vectors = $("doVectors").checked;
  let hint = "";
  if (job.running) hint = job.auto_running ? "自动标注中，关闭自动生成可停止后续任务。" : "任务运行中，进度自动刷新。";
  else if (!job.total) hint = "请先导入语料。";
  else if (!cards && !vectors) hint = "请选择增强方式。";
  else if (!$("limit").validity.valid) hint = "请输入 1–20,000 的整数。";
  else if (cards && !config.ready) hint = "请先配置对话模型。";
  else if (vectors && !config.embedding_ready) hint = "请先配置向量模型。";
  $("jobHint").textContent = hint;
  $("jobFields").disabled = !!s.jobBusy || job.running;
  $("autoCards").disabled = $("refreshJob").disabled = !!s.jobBusy;
  $("startJob").disabled = !!hint || !!s.jobBusy;
  $("stopJob").disabled = !job.running || !!s.jobBusy;
}

function paintJob(s, config) {
  const job = s.enrichment;
  $("autoCards").checked = job.auto_cards;
  $("jobTotal").textContent = format(job.total);
  for (const [type, count] of [["cards", job.cards_done], ["vectors", job.vectors_done]]) {
    $(type + "Done").textContent = format(count);
    $(type + "Bar").max = Math.max(job.total, 1);
    $(type + "Bar").value = count;
  }
  badge("jobState", job.running ? job.auto_running ? "自动标注中" : "运行中" : job.last_error ? "任务失败" : "空闲",
    job.last_error ? "warn" : job.running ? "good" : "");
  if (job.last_error) feedback("jobMsg", "增强失败 · " + job.last_error, "err");
  updateJobControls(s, config);
}

function scheduleJob(s, getConfig) {
  clearTimeout(s.jobTimer);
  if (!current(s) || authCancelled) return;
  if (s.enrichment.running || (s.enrichment.auto_cards && s.tab === "memory")) {
    s.jobTimer = setTimeout(() => refreshJob(s, getConfig), s.enrichment.running ? 2500 : 10000);
  }
}

export async function refreshJob(s, getConfig, suffix = "", body) {
  if (!current(s) || s.jobBusy) return;
  clearTimeout(s.jobTimer);
  const ticket = ++s.jobSeq;
  const valid = () => current(s) && ticket === s.jobSeq;
  s.jobBusy = body !== undefined;
  updateJobControls(s, getConfig());
  try {
    const result = await botApi(s, "/corpus/enrich" + suffix, body);
    if (!valid()) return;
    const ended = s.enrichment.running && !result.running;
    s.enrichment = result;
    feedback("jobMsg", suffix === "/auto" ? (result.auto_cards ? "已开启新增语料自动标注。" : "已关闭自动标注。")
      : suffix === "/stop" ? "已请求停止任务。" : ended ? "本次增强已结束。" : "", "good");
    paintMemoryControls(s, getConfig());
  } catch (e) {
    if (valid()) feedback("jobMsg", e.message, "err");
  } finally {
    if (valid()) {
      s.jobBusy = false;
      paintJob(s, getConfig());
      scheduleJob(s, getConfig);
    }
  }
}

export function initMemory(s, { getConfig, patchRole }) {
  function paintMemory() {
    const profile = $("profile"), mem = s.persona_memory;
    profile.replaceChildren();
    if (mem?.summary) {
      profile.append(node("p", mem.summary, "box"));
      for (const [title, values] of [["性格", mem.traits], ["说话风格", mem.style], ["兴趣", mem.interests], ["常用表达", mem.catchphrases]]) {
        if (!values?.length) continue;
        const row = node("div");
        row.append(node("small", title));
        if (Array.isArray(values)) {
          const tags = node("div", null, "tags");
          for (const value of values) tags.append(node("span", value, "tag"));
          row.append(tags);
        } else row.append(node("p", values));
        profile.append(row);
      }
    } else {
      const empty = node("div", null, "box empty");
      empty.append(node("strong", "尚未生成人物记忆"), node("span", "从历史发言中提炼性格、口吻、兴趣与常用表达，帮助模型选择合适的原话。"));
      profile.append(empty);
    }
    paintMemoryControls(s, getConfig());
  }

  async function memoryAction(build) {
    if (s.building || s.reading) return;
    if (build && !$("sampleLimit").reportValidity()) return;
    s.building = build;
    s.reading = !build;
    paintMemoryControls(s, getConfig());
    feedback("memoryMsg", build ? "正在抽样提炼人物记忆…" : "正在读取本地档案…");
    let pending = builds.get(s.id);
    try {
      if (build && !pending) {
        pending = request(s.path + "/persona-memory/build", { body: { sample_limit: $("sampleLimit").valueAsNumber } });
        builds.set(s.id, pending);
      }
      const data = build ? await pending : await botApi(s, "/persona-memory");
      if (!current(s)) return;
      s.persona_memory = build ? data.persona_memory : data;
      paintMemory();
      feedback("memoryMsg", build ? "已更新本地人物记忆。" : "已读取本地档案。", "good");
    } catch (e) {
      if (current(s)) feedback("memoryMsg", e.message, "err");
    } finally {
      if (build && pending === builds.get(s.id)) builds.delete(s.id);
      if (current(s)) {
        s.building = s.reading = false;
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
    badge("corpusCount", format(total_pairs) + " 条语料", "good");
    badge("batchCount", format(batches.length));
    const selected = $("batch").value;
    $("batch").replaceChildren(new Option("全部批次", ""));
    $("batches").replaceChildren();
    if (!batches.length) $("batches").append(node("small", "暂无导入或自动收集的批次"));
    for (const b of batches) {
      $("batch").append(new Option(b.name + " · " + format(b.pair_count) + " 条", b.id));
      const row = node("div", null, "row item");
      const info = node("div", null, "grow");
      const live = b.format === "live_auto";
      info.append(node("strong", b.name),
        node("small", [formatName(b.format), format(b.pair_count) + " 条", !live && b.target_speaker, date(b.created_at)].filter(Boolean).join(" · ")));
      row.append(info, button("删除", () => {
        if (!confirm(`删除批次「${b.name}」的全部语料及其索引？已有的人物记忆将保留。`)) return;
        changeCorpus("/corpus/delete", { batch_id: b.id });
      }, "danger"));
      $("batches").append(row);
    }
    if (batches.some((b) => b.id === selected)) $("batch").value = selected;
  }

  function changeCorpus(endpoint, body) {
    const applying = endpoint === "/import/apply";
    run(s, $("importCard"), "importMsg", async () => {
      const ticket = ++s.corpusSeq;
      feedback("importMsg", applying ? "正在导入…" : "正在更新批次…");
      const data = await botApi(s, endpoint, body);
      if (ticket !== s.corpusSeq) return;
      s.corpus = data.corpus;
      s.enrichment.total = s.corpus.total_pairs;
      if (applying) {
        clearSource();
        $("speaker").value = "";
        $("importFormat").value = $("importMode").value = "auto";
      }
      feedback("importMsg", applying ? "已导入 " + format(data.pairs_added) + " 条原话。" : body ? "已删除批次。" : "已刷新批次。", "good");
      paintBatches();
      patchRole(s, { corpus_total: s.corpus.total_pairs });
      paintMemoryControls(s, getConfig());
      refreshJob(s, getConfig);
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
  if (builds.has(s.id)) memoryAction(true);
  $("buildMemory").onclick = () => memoryAction(true);
  $("reloadMemory").onclick = () => memoryAction(false);
  const showFormat = initFormatGuide((id, example) => {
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
  paintBatches();

  const cfg = getConfig();
  $("doCards").checked = cfg.ready || !cfg.embedding_ready;
  $("doVectors").checked = !cfg.ready && cfg.embedding_ready;
  $("jobFields").oninput = () => updateJobControls(s, getConfig());
  $("autoCards").onchange = () => refreshJob(s, getConfig, "/auto", { enabled: $("autoCards").checked });
  $("refreshJob").onclick = () => refreshJob(s, getConfig);
  $("startJob").onclick = () => refreshJob(s, getConfig, "", {
    do_cards: $("doCards").checked,
    do_vectors: $("doVectors").checked,
    limit: $("limit").valueAsNumber,
    batch_id: $("batch").value,
  });
  $("stopJob").onclick = () => refreshJob(s, getConfig, "/stop", {});
  paintJob(s, cfg);
  scheduleJob(s, getConfig);
}
