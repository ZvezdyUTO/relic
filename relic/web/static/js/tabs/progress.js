import { button, date, format, icon as symbol, node, timeShort, toast } from "../dom.js";
import { messageImages, senderAvatar } from "./messageMedia.js";
import { batchInfo, renderGraph } from "../graph.js";
import { reasonLabel, selectionFailure } from "../policy.js";

const stages = {
  queued: "消息排队", preparing: "检查与准备", vision: "识别图片",
  selecting: "模型推理", verifying: "核对原话", sending: "发送回复",
};
const active = {
  queued: "排队中", preparing: "准备中", vision: "识图中", selecting: "选句中",
  verifying: "核对中", sending: "发送中",
};
const outcomes = {
  sent: "已发送", silent: "保持静默", dry_run: "观察试跑", skipped: "已跳过",
  preempted: "已抢占", error: "执行异常",
};
const kinds = {
  received: "收到消息", collect: "自动收录", config: "配置变更", platform: "平台状态",
  batch: "打包判断", observe: "观察试跑", skip: "已跳过", ...outcomes,
};
const join = (...parts) => parts.filter(Boolean).join(" · ");
const seconds = ms => (ms / 1000).toFixed(2) + " s";
const duration = ms => ms < 1000 ? Math.round(ms) + " ms" : seconds(ms);

function svg(tag, attributes) {
  const item = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attributes)) item.setAttribute(key, value);
  return item;
}

function icon(path) {
  const item = svg("svg", { class: "i", viewBox: "0 0 24 24", "aria-hidden": "true" });
  item.append(svg("path", { d: path }));
  return item;
}

const dispositions = new Map(Object.entries({
  batched_proactive: "已加入待判断队列",
  queued_direct: "已进入直接回复队列",
  resolving_quote: "正在查找被引用的消息",
  stored_mention_only: "只记录消息，主动插话已关闭",
  observe_recorded: "全局保险已开启，仅记录消息",
  room_muted: "会话已静音，不触发回复",
  ignored_share_or_other_mention: "分享内容或提及他人，不触发回复",
  stop_cmd: "收到停止指令，已中止本轮回复",
  owner_mute_cmd: "已处理管理员会话指令",
}));

function status(worker, trace, event) {
  if (worker) {
    const last = worker.progress?.at(-1);
    const state = { request: "等待模型", thinking: "推理中", output: "接收输出中", response: "响应已返回", failure: "调用失败", local: "本地匹配" };
    return [state[last?.event] || active[worker.stage] || "执行中", "live"];
  }
  if (!trace && event?.kind === "received") {
    if (event.chat_key?.startsWith("private:")) return ["私聊", ""];
    const direct = event.detail?.direct || event.detail?.disposition === "queued_direct";
    return direct ? ["被 @ 或引用", "purple"] : ["群消息", ""];
  }
  if (!trace && event?.kind === "batch" && event.detail?.skipped) return ["已跳过", "warn"];
  const outcome = trace?.outcome || event?.kind;
  if (trace?.stages?.delivery?.partial_delivery || event?.detail?.partial) return ["部分发送", "warn"];
  if (outcome === "silent" && selectionFailure(trace?.stages?.select || event?.detail)) return ["选句失败", "err"];
  const tone = { sent: "good", error: "err", dry_run: "purple", silent: "purple" };
  return [kinds[outcome] || outcome || "已记录", tone[outcome] || ""];
}

function heading(worker, trace, event) {
  const bar = node("div", null, "pp-bar flex wrap");
  const [label, tone] = status(worker, trace, event);
  const badge = node("span", label, "tag " + tone);
  if (worker) badge.prepend(node("i", null, "dot"));
  const received = event?.kind === "received";
  bar.append(node("h2", received ? "收到消息" : worker || trace ? "推理追踪" : "事件详情"), badge);
  const id = String((received ? event.message_id : worker?.trace_id || trace?.trace_id || event?.trace_id) ?? "");
  const idLabel = received ? "消息编号" : "追踪编号";
  if (id) {
    const copy = button("#" + id.slice(-8), async () => {
      try {
        await navigator.clipboard.writeText(id);
        toast("已复制" + idLabel);
      } catch {
        copy.firstChild.textContent = id;
        toast("请手动复制" + idLabel);
      }
    }, "bare pp-copy");
    copy.title = "复制" + idLabel + " " + id;
    copy.append(icon("M9 9h12v12H9z M5 15H3V3h12v2"));
    bar.append(copy);
  }
  return bar;
}

function origin(s, turn) {
  const item = node("div", null, "pp-origin flex");
  const name = turn.trigger_speaker || turn.sender_name || turn.sender_id;
  const room = turn.chat_name || turn.chat_key;
  const stamp = turn.started_at || turn.created_at;
  const body = node("div", null, "grow");
  const who = node("div", null, "flex wrap");
  who.append(node("strong", name || room || "系统"));
  if (name && room) who.append(node("small", "· " + room));
  if (stamp) {
    const time = node("time", timeShort(stamp));
    time.title = date(stamp);
    who.append(time);
  }
  body.append(who);
  const prefix = turn.sender_name + ": ";
  const text = turn.trigger_text || (turn.sender_name && turn.summary?.startsWith(prefix)
    ? turn.summary.slice(prefix.length) : turn.summary);
  const avatar = senderAvatar(s, turn.trigger_uid || turn.sender_id);
  if (avatar) item.append(avatar);
  const images = messageImages(s, turn, text);
  const caption = images ? (text || "").replace(/\[(?:图片|表情包)\]/g, " ").trim() : text;
  if (caption) body.append(node("p", caption));
  if (images) body.append(images);
  item.append(body);
  return item;
}

function receipt(s, event, relatedBatch, onRelated) {
  const panel = origin(s, event);
  const detail = event.detail || {};
  const line = node("div", null, "pp-receipt");
  const position = detail.batch_count > 0 ? "入队时第 " + format(detail.batch_count) + " 条" : "";
  const timing = detail.trigger_at ? "当时预计 " + timeShort(detail.trigger_at) + " 判断" : "";
  const mode = detail.mode === "observe_dry_run" ? "仅试跑" : "";
  line.append(node("span", join(dispositions.get(detail.disposition) || "已接收", position, timing, mode)));
  if (onRelated && relatedBatch && (relatedBatch.id || relatedBatch.trace_id)) {
    const size = relatedBatch.detail?.count;
    const link = button(size ? "查看所属判断 · " + format(size) + " 条" : "查看对应推理",
      () => onRelated(relatedBatch.trace_id), "bare");
    link.append(icon("M5 12h14m-6-6 6 6-6 6"));
    line.append(link);
  }
  panel.querySelector(".grow").append(line);
  return panel;
}

function batchDetails(s, turn, batch) {
  const { size, trigger, context, messages, preview } = batchInfo(batch);
  const panel = node("section", null, "pp-batch");
  const heading = node("div", null, "pp-batch-title flex wrap");
  heading.append(symbol("trackBatch"), node("h3", "打包判断"),
    node("strong", "入包 " + format(size) + " 条"), node("span", trigger));
  const stamp = batch.watermark_ts || turn.started_at || turn.created_at;
  const windowText = batch.window_sec != null ? "打包窗口 " + batch.window_sec + " 秒" : "";
  panel.append(heading, node("small", join(turn.chat_name || turn.chat_key, stamp && timeShort(stamp), windowText)));
  if (batch.skipped) {
    panel.append(node("p", join("打包后跳过", reasonLabel(batch.reason)), "pp-batch-skipped"));
  } else if (context) {
    panel.append(node("p", context, "pp-batch-context"));
  }

  const triggerId = turn.trigger_mid || turn.message_id;
  const ids = batch.message_ids;
  const index = triggerId && Array.isArray(ids) ? ids.indexOf(triggerId) : messages.length - 1;
  const images = messageImages(s, turn, turn.trigger_text || messages[index] || "");
  if (messages.length) {
    const details = node("details", null, "pp-preview");
    const summary = node("summary", "本包消息");
    summary.append(node("span", join(preview, messages.length > 1 && "最新在前")));
    const list = node("ol");
    list.start = size;
    list.reversed = true;
    for (let i = messages.length - 1; i >= 0; i--) {
      const item = node("li", messages[i]);
      if (i === index && images) item.append(images);
      list.append(item);
    }
    details.append(summary, list);
    panel.append(details);
    // SSE replaces the pane as inference advances. Preserve the reader's position within this turn.
    if (!turn.trace_id || s.batchPreview?.id !== turn.trace_id) {
      s.batchPreview = { id: turn.trace_id, open: true, top: 0 };
    }
    const view = s.batchPreview;
    details.open = view.open;
    details.ontoggle = () => { if (details.isConnected) view.open = details.open; };
    list.onscroll = () => { if (details.open) view.top = list.scrollTop; };
    if (view.top) requestAnimationFrame(() => { if (list.isConnected) list.scrollTop = view.top; });
  } else if (turn.trigger_text) {
    panel.append(node("p", join(turn.trigger_speaker, turn.trigger_text), "pp-batch-context"));
  }
  if (images && index < 0) panel.append(images);
  return panel;
}

function clock(start, kind = "elapsed") {
  const field = node("span");
  field.dataset.clock = kind;
  field.dataset.start = start;
  return field;
}

export function tickProgress(root, worker) {
  if (!worker) return;
  const total = Math.max((worker.elapsed_sec || 0) * 1000, worker.progress?.at(-1)?.at_ms || 0,
    worker.started_at ? Date.now() - worker.started_at * 1000 : 0);
  for (const field of root.querySelectorAll("[data-clock]")) {
    const ms = Math.max(0, total - Number(field.dataset.start));
    field.textContent = field.dataset.clock === "update"
      ? ms < 1000 ? "刚刚更新" : "上次更新 " + Math.floor(ms / 1000) + " 秒前"
      : seconds(ms);
  }
}

// Keep each request's samples separate. A retry starts its own clock and character count.
function modelLog(points, live) {
  const log = node("div", null, "pp-log");
  let request, firstOutput, latest;
  function entry(point, label, value) {
    const line = node("div", null, "pp-entry");
    line.append(node("time", "+" + seconds(point.at_ms)), node("span", label), node("small", value));
    log.append(line);
  }
  for (const p of points) {
    if (p.event === "request") {
      request = p;
      firstOutput = latest = null;
      entry(p, "发起模型请求", join(p.model, p.tier === "proactive_gate" ? "主动插话门控" : reasonLabel(p.tier)));
    } else if (p.event === "thinking") {
      entry(p, "模型开始推理");
    } else if (p.event === "output") {
      if (!firstOutput) {
        firstOutput = p;
        entry(p, "收到首段输出", request && "首段延迟 " + seconds(p.at_ms - request.at_ms));
      }
      latest = p;
    } else if (p.event === "response") {
      const chars = p.chars ?? latest?.chars;
      entry(p, "模型输出结束", chars != null ? "共 " + format(chars) + " 字" : p.detail);
    } else if (p.event === "failure") {
      entry(p, "调用失败", p.detail);
    } else if (p.detail && ["session", "local"].includes(p.event)) {
      entry(p, p.detail);
    }
  }
  if (live) {
    const last = points.at(-1);
    if (last.event === "output") entry(last, "持续接收输出", "已接收 " + format(last.chars) + " 字");
    if (request && ["request", "thinking", "session"].includes(last.event)) {
      const waiting = node("div", "等待模型输出", "pp-wait row");
      waiting.append(clock(request.at_ms));
      log.append(waiting);
    }
  }
  return log;
}

function stepSummary(stage, points, trace, worker) {
  const last = points.at(-1);
  if (stage === "selecting") {
    if (last.event === "local") return "本地匹配";
    const requests = points.filter(p => p.event === "request");
    const current = requests.at(-1);
    return join(current?.model || last.model || trace?.model,
      current && "第 " + (current.attempt || requests.length) + " 次调用");
  }
  if (stage === "queued") return worker?.stage === "queued" ? "等待处理" : "已出队";
  const count = trace?.stages?.catalog?.included_count ?? worker?.catalog_count;
  if (stage === "preparing" && count != null) return "入模 " + format(count) + " 条原话";
  if (stage === "verifying" && trace?.stages?.select?.verification?.matched_by_id) return "编号匹配 " + format(trace.stages.select.verification.matched_by_id) + " 条";
  if (stage === "sending" && trace) return "已发送 " + (trace.stages?.delivery?.sent_bubbles || trace.final_bubbles || []).length + " 条";
  return last.detail || (stage === "vision" && last.model) || "";
}

function timeline(worker, trace, progress) {
  const path = node("div", null, "pp-path");
  const head = node("div", null, "pp-head row");
  const runtime = node("small", worker ? "已用时" : "总耗时", "flex");
  runtime.prepend(icon("M9 2h6M12 10v4m6-6 2-2M20 14a8 8 0 1 1-16 0 8 8 0 1 1 16 0"));
  runtime.append(worker ? clock(0) : node("span", seconds(trace.elapsed_ms)));
  head.append(node("h3", "执行记录"), runtime);
  path.append(head);

  const steps = [];
  for (const p of progress) {
    if (p.event === "done") continue;
    if (steps.at(-1)?.stage !== p.stage) steps.push({ stage: p.stage, start: p.at_ms, points: [] });
    steps.at(-1).points.push(p);
  }
  if (!steps.length && worker) steps.push({ stage: worker.stage, points: [worker] });
  if (!steps.length) {
    path.append(node("small", "此记录没有分阶段耗时，可在决策图中查看已有信息。"));
    return path;
  }
  const current = steps.at(-1);
  if (worker) {
    const order = ["queued", "preparing", "selecting", "verifying", "sending"];
    const index = order.indexOf(current.stage === "vision" ? "preparing" : current.stage);
    if (index >= 0) for (const stage of order.slice(index + 1)) steps.push({ stage });
  }
  const rows = node("div");
  steps.forEach(({ stage, start, points }, i) => {
    const live = worker && steps[i] === current;
    const failed = !worker && steps[i] === current && trace.outcome === "error";
    const state = !points ? "pending" : live ? "active" : failed ? "failed" : "finished";
    const row = node("div", null, "pp-row " + state);
    const line = node("div", null, "pp-line");
    const marker = node("div", !points ? i + 1 : failed ? "!" : "", "pp-icon");
    if (state === "finished") marker.append(icon("m4 12 5 5L20 6"));
    const end = steps[i + 1]?.start ?? trace?.elapsed_ms;
    const cost = node("span", null, "pp-cost");
    if (!points) cost.textContent = "待执行";
    else if (start != null && live) cost.append(clock(start));
    else if (start != null && end >= start) cost.textContent = duration(end - start);
    line.append(marker, node("strong", stages[stage] || stage), node("small", points && stepSummary(stage, points, trace, worker)), cost);
    row.append(line);
    if (stage === "selecting" && points) {
      const log = modelLog(points, live);
      if (log.childElementCount) row.append(log);
    }
    rows.append(row);
  });
  path.append(rows);
  return path;
}

function outputChart(samples) {
  const chart = svg("svg", { viewBox: "0 0 300 56", preserveAspectRatio: "none", role: "img", "aria-label": "已接收累计字数" });
  const firstAt = samples[0].at_ms;
  const span = samples.at(-1).at_ms - firstAt;
  const peak = Math.max(1, ...samples.map(p => p.chars));
  let d = "", x, y;
  for (const p of samples) {
    x = 5 + 290 * (p.at_ms - firstAt) / (span || 1);
    y = 52 - 44 * p.chars / peak;
    d += d ? " H" + x + " V" + y : "M" + x + " " + y;
  }
  chart.append(svg("path", { d: "M0 8H300M0 30H300M0 52H300", stroke: "#334358", "stroke-dasharray": "3 4" }),
    svg("path", { d: d + " V52H5Z", fill: "#71aaff1c" }),
    svg("path", { d, fill: "none", stroke: "#84b8ff", "stroke-width": 2 }),
    svg("circle", { cx: x, cy: y, r: 3, fill: "#8fbdff" }));
  return chart;
}

function liveOutput(progress) {
  const start = progress.findLastIndex(p => p.event === "request");
  if (start < 0 || progress.at(-1).event === "local") return;
  const attempt = progress.slice(start);
  const samples = attempt.filter(p => p.event === "output" && Number.isFinite(p.chars));
  const latest = attempt.at(-1);
  const panel = node("div", null, "pp-foot");
  const heading = node("div", null, "row");
  const note = node("small");
  note.append(clock(latest.at_ms, "update"));
  heading.append(node("h3", "模型输出"), note);
  panel.append(heading);
  if (!samples.length) {
    const label = latest.event === "failure" ? "调用失败" : latest.event === "response" ? "模型已返回" : "等待模型输出";
    panel.append(node("small", label, "pp-message"));
    return panel;
  }
  const stats = node("div", null, "pp-stats");
  for (const [label, value, unit] of [
    ["已接收", format(samples.at(-1).chars), "字"],
    ["首段延迟", ((samples[0].at_ms - attempt[0].at_ms) / 1000).toFixed(2), "s"],
  ]) {
    const field = node("div");
    field.append(node("small", label), node("strong", value), node("span", unit));
    stats.append(field);
  }
  stats.append(outputChart(samples));
  panel.append(stats);
  return panel;
}

function result(trace, label) {
  const panel = node("div", null, "pp-foot");
  const { delivery = {}, select = {} } = trace.stages || {};
  const trial = trace.outcome === "dry_run";
  const bubbles = trial ? [...(trace.planned_bubbles || trace.final_bubbles || [])] : delivery.sent_bubbles || trace.final_bubbles;
  if (trial && trace.sticker_id) bubbles.push("[表情包 " + trace.sticker_id + "]");
  const heading = node("div", null, "flex");
  heading.append(node("h3", trial ? "试跑预览" : bubbles?.length ? "实际回复" : "执行结果"));
  if (bubbles?.length) heading.append(node("small", bubbles.length + " 条" + (trial ? " · 未发送" : "")));
  if (bubbles?.length) {
    const corpus = button("查看语料", () => {
      document.querySelector('[data-tab="memory"]').click();
      document.getElementById("corpusCard")?.scrollIntoView({ block: "center" });
    }, "bare pp-corpus");
    corpus.prepend(symbol("book"));
    corpus.title = "打开当前角色的语料库";
    heading.append(corpus);
  }
  panel.append(heading);
  const reason = reasonLabel(delivery.error) || selectionFailure(select) || reasonLabel(delivery.reason);
  if (reason || !bubbles?.length) panel.append(node("small", reason || label, "pp-message"));
  if (bubbles?.length) {
    const replies = node("div", null, "pp-replies flex wrap");
    for (const text of bubbles) {
      const item = select.items?.find(it => it.text === text);
      const id = item?.short_id || item?.id;
      const line = node("div", null, "flex");
      line.append(node("span", text, "pp-quote"));
      if (!trial) line.append(icon("m2 12 5 5 9-10m-5 8 2 2 9-10"));
      if (id) line.append(node("small", "#" + id, "num"));
      replies.append(line);
    }
    panel.append(replies);
  }
  return panel;
}

// Old failed selections may contain unfiltered provider output in diagnostic previews.
function withoutPreview(record) {
  if (!record?.error_detail) return record;
  const detail = { ...record.error_detail };
  delete detail.text_preview;
  delete detail.args_preview;
  return { ...record, error_detail: detail };
}

function rawEvent(data) {
  const pre = node("pre");
  const text = JSON.stringify(data, null, 2);
  const tokens = /"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:e[+-]?\d+)?|true|false|null/g;
  let start = 0;
  for (const { 0: token, index } of text.matchAll(tokens)) {
    const end = index + token.length;
    if (text[end] === ":") continue;
    pre.append(text.slice(start, index), node("span", token, token.startsWith('"') ? "json-string" : "json-value"));
    start = end;
  }
  pre.append(text.slice(start));
  return pre;
}

export function renderProgress({ session, worker, trace, event, relatedBatch, onRelated }) {
  const received = event?.kind === "received";
  if (received) worker = trace = null;
  const root = node("div", null, "progress-pane");
  const head = heading(worker, trace, event);
  const content = node("div", null, "pp-body");
  root.append(head, content);
  const turn = worker || trace || event;
  const batch = [worker?.batch, trace?.stages?.batch, event?.kind === "batch" && event.detail]
    .find(data => data && Object.keys(data).length);
  if (received) content.append(receipt(session, event, relatedBatch, onRelated));
  else if (batch) content.append(batchDetails(session, turn, batch));
  else content.append(origin(session, turn));
  const related = event?.detail?.during_trace_ids;
  if (onRelated && Array.isArray(related) && related.length) {
    const controls = node("div", null, "pp-related flex wrap");
    for (const id of related) {
      if (id === relatedBatch?.trace_id) continue;
      const label = related.length === 1 ? "查看同期推理" : "查看同期推理 #" + id.slice(-8);
      controls.append(button(label, () => onRelated(id), "thin"));
    }
    if (controls.childElementCount) content.append(controls);
  }
  if (!worker && !trace) {
    const extra = { ...withoutPreview(event.detail) };
    delete extra.during_trace_ids;
    if (Object.keys(extra).length) {
      const raw = node("section", null, "pp-extra");
      raw.append(node("h3", "原始事件数据"), rawEvent(extra));
      content.append(raw);
    }
    return root;
  }
  const progress = worker?.progress || trace?.stages?.progress || [];
  content.append(timeline(worker, trace, progress));
  if (worker) {
    const output = worker.stage === "selecting" && liveOutput(progress);
    if (output) content.append(output);
    tickProgress(root, worker);
  } else {
    content.append(result(trace, status(null, trace, event)[0]));
    const graph = node("div", null, "pp-graph");
    const stages = { ...trace.stages, select: withoutPreview(trace.stages?.select) };
    graph.append(renderGraph({ ...trace, stages }));
    content.append(graph);
  }
  return root;
}
