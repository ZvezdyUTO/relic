import { authCancelled, botApi, current, request, run } from "../api.js";
import { $, badge, button, date, feedback, format, node } from "../dom.js";

const maxTextBytes = 10 * 1024 * 1024;
const builds = new Map();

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
    $("previewBox").hidden = true;
    $("speakers").replaceChildren();
    $("samples").replaceChildren();
    feedback("importMsg");
  }

  function importBody() {
    const content = $("content").value;
    if (!content.trim()) throw Error("请先选择文件或粘贴聊天记录。");
    if (new TextEncoder().encode(content).length > maxTextBytes) throw Error("文本超过 10 MB，请拆分文件或使用命令行导入。");
    return { content, filename: s.filename || "手动粘贴", format: "auto", target_speaker: $("speaker").value.trim() };
  }

  async function previewImport() {
    invalidateImport();
    const ticket = s.previewSeq;
    try {
      const body = importBody();
      feedback("importMsg", "正在解析…");
      const data = await botApi(s, "/import/preview", body);
      if (ticket !== s.previewSeq || !current(s)) return;
      const solo = data.corpus_mode === "solo";
      const warning = data.truncated ? " · 已截取前 " + format(data.max_web_pairs) + " 条" : "";
      feedback("importMsg", `${data.format} · ${format(data.record_count)} 条消息 · ${format(data.pair_count)} 条${solo ? "独立原话" : "前文 → 原话"}${warning}`, data.truncated ? "warn" : "good");
      $("previewBox").hidden = false;
      const selected = new Set(body.target_speaker.split(/[,，]/).map((v) => v.trim()).filter(Boolean));
      for (const speaker of data.speakers) {
        const key = speaker.user_id ? "qq:" + speaker.user_id : "nick:" + speaker.name;
        const chip = button(speaker.label + " · " + speaker.count, () => {
          if (selected.has(key)) selected.delete(key);
          else selected.add(key);
          $("speaker").value = [...selected].join(", ");
          previewImport();
        }, "chip");
        chip.setAttribute("aria-pressed", selected.has(key));
        $("speakers").append(chip);
      }
      if (!data.pair_count) $("samples").append(node("small", "没有可导入的原话，请调整目标发言人。"));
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
    } catch (e) {
      if (current(s) && ticket === s.previewSeq) feedback("importMsg", e.message, "err");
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
        node("small", [live ? "群自动收集" : b.format, format(b.pair_count) + " 条", !live && b.target_speaker, date(b.created_at)].filter(Boolean).join(" · ")));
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
    run(s, $("file").closest("section"), "importMsg", async () => {
      const ticket = ++s.corpusSeq;
      feedback("importMsg", applying ? "正在导入…" : "正在更新批次…");
      const data = await botApi(s, endpoint, body);
      if (ticket !== s.corpusSeq) return;
      s.corpus = data.corpus;
      s.enrichment.total = s.corpus.total_pairs;
      if (applying) {
        invalidateImport();
        s.filename = $("file").value = $("content").value = $("speaker").value = "";
      }
      feedback("importMsg", applying ? "已导入 " + format(data.pairs_added) + " 条原话。" : body ? "已删除批次。" : "已刷新批次。", "good");
      paintBatches();
      patchRole(s, { corpus_total: s.corpus.total_pairs });
      paintMemoryControls(s, getConfig());
      refreshJob(s, getConfig);
    });
  }

  paintMemory();
  if (builds.has(s.id)) memoryAction(true);
  $("buildMemory").onclick = () => memoryAction(true);
  $("reloadMemory").onclick = () => memoryAction(false);
  $("file").onchange = async () => {
    const file = $("file").files[0];
    if (!file) return;
    const ticket = ++s.fileSeq;
    invalidateImport();
    s.filename = $("content").value = "";
    if (file.size > maxTextBytes) {
      $("file").value = "";
      return feedback("importMsg", "文件超过 10 MB，请拆分文件或使用命令行导入。", "err");
    }
    $("preview").disabled = true;
    try {
      const content = await file.text();
      if (!current(s) || ticket !== s.fileSeq) return;
      $("content").value = content;
      s.filename = file.name;
      feedback("importMsg", "文件已读取，请解析预览。");
    } catch {
      if (current(s) && ticket === s.fileSeq) feedback("importMsg", "文件读取失败。", "err");
    } finally {
      if (current(s) && ticket === s.fileSeq) $("preview").disabled = false;
    }
  };
  $("content").oninput = () => {
    ++s.fileSeq;
    s.filename = $("file").value = "";
    $("preview").disabled = false;
    invalidateImport();
  };
  $("speaker").oninput = () => invalidateImport();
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
