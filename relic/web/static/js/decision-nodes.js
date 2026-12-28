import { date, format, timeShort } from "./dom.js";
import { batchInfo, describe } from "./graph.js";
import { isDirectAI, reasonLabel, selectionFailure, selectionInfo } from "./policy.js";

const has = obj => !!obj && Object.keys(obj).length > 0;
const join = (...parts) => parts.filter(v => v || v === 0).join(" · ");
const duration = ms => ms == null ? "" : ms < 1000 ? ms + " ms" : (Math.round(ms / 10) / 100).toFixed(2) + " s";
const amount = (n, suffix = " 条") => n == null ? "" : format(n) + suffix;
const section = (title, fields, tag) => ({ title, fields, tag });
const stats = pairs => pairs.filter(([, value]) => value != null).map(([label, value]) => [label, format(value)]);
const localTier = tier => tier === "local_match" || tier === "random_original";

// SSE workers only have progress and a small amount of metadata until the final trace arrives.
function progressByNode(trace) {
  const progress = trace.stages?.progress || trace.progress || [];
  const points = Object.create(null);
  let selector = "select";
  for (const p of progress) {
    if (p.stage === "selecting") {
      if (p.event === "request") selector = p.tier === "proactive_gate" ? "gate" : "select";
      if (p.event === "local") selector = "local";
    }
    const key = p.stage === "selecting" ? selector : p.stage;
    (points[key] ??= []).push(p);
  }
  function span(key) {
    const first = points[key]?.[0];
    if (first?.at_ms == null) return;
    const end = progress.slice(progress.indexOf(first) + 1).find(p => p.stage !== first.stage)?.at_ms ?? trace.elapsed_ms;
    if (end >= first.at_ms) return end - first.at_ms;
  }
  return { points, span };
}

function inputs(trace, batchStage, context, policy, points) {
  const b = batchStage?.data;
  const source = { ...context.fields, 开始时间: trace.started_at ? date(trace.started_at) : null };
  const rules = policy && {
    id: "policy", title: policy.title, icon: "sliders", data: policy.data, badge: policy.fields.判定 || "",
    summary: join(policy.fields.连发条数 && policy.fields.连发条数 + " 条",
      policy.fields.连发句间间隔 && "间隔 " + policy.fields.连发句间间隔) || policy.subtitle || "查看规则",
    sections: [section("回复规则", policy.fields)],
  };
  if (!b) {
    const contextNode = {
      id: "context", title: context.title, icon: "trackReceived", badge: duration(context.time),
      summary: join(amount(context.data.window_count, " 条上下文"), trace.trigger_text) || trace.chat_name || "查看消息",
      data: context.data, sections: [section("消息上下文", { 上下文条数: source.上下文条数, 引用: source.引用,
        视觉标签: source.视觉标签, 识图耗时: source.识图耗时, 开始时间: source.开始时间 })], points: [...points.queued || [], ...points.vision || []],
    };
    return [[contextNode, rules].filter(Boolean)];
  }

  const { size, trigger, messages, fields, preview, context: contextText } = batchInfo(b);
  const matched = b.context_batch_count, count = b.context_count;
  // Older or evicted message IDs can make the intersection unknowable. Never infer it from the preview.
  const known = matched != null && count != null && count >= matched;
  const composition = known ? "本包 " + matched + " 条 + 其他 " + (count - matched) + " 条 → " + count + " 条上下文" : contextText;
  const stamp = b.watermark_ts || trace.started_at || trace.created_at;
  const queue = {
    id: "queue", title: "消息入队", icon: "trackReceived", badge: "", summary: amount(size),
    data: { count: size, buffered_count: b.buffered_count, messages, message_ids: b.message_ids },
    points: points.queued, sections: [section("入包情况", {
      会话: source.会话, 入包消息: fields.入包消息, 普通消息: fields.其中普通消息, 消息预览: preview, 最新在前: [...messages].reverse(),
    })],
  };
  const timer = {
    id: "trigger", title: b.trigger === "direct" ? "@ / 引用" : b.trigger === "proactive" ? "定时触发" : "触发方式", icon: b.trigger === "direct" ? "trackMention" : "clock",
    badge: "", summary: stamp ? timeShort(stamp) : fields.打包窗口 || trigger,
    sections: [section("触发条件", { 触发方式: trigger, 主动间隔: fields.主动间隔, 打包窗口: fields.打包窗口, 水位重置时间: fields.水位重置时间 })],
    data: { trigger: b.trigger, interval_sec: b.interval_sec, window_sec: b.window_sec, watermark_ts: b.watermark_ts, watermark_reset: b.watermark_reset },
  };
  const batch = {
    id: "batch", title: batchStage.title, icon: "trackBatch", badge: fields.打包窗口 ? "窗口 " + fields.打包窗口 : amount(size),
    summary: messages.length ? "最新 · " + messages.at(-1) : batchStage.subtitle,
    extra: fields.判断结果 || composition, note: fields.判断结果 || (known && matched !== size ? "入包 " + size + " 条，其中 " + matched + " 条进入上下文。" : contextText),
    stats: b.skipped ? [] : stats([["本包消息", size], known && matched === size ? ["其他消息", count - matched] : ["本包命中", matched], ["上下文合计", count]]),
    data: b, points: points.vision,
    sections: [section("打包信息", { 会话: source.会话, 打包窗口: fields.打包窗口, 判断时间: stamp && date(stamp) }, trigger),
      section("消息上下文", { 引用: source.引用, 视觉标签: source.视觉标签, 识图耗时: source.识图耗时, 触发消息: source.触发消息 })],
  };
  return [[queue, timer], [batch], ...(rules ? [[rules]] : [])];
}

function catalogNode(trace, stage, { points, span }) {
  const d = stage?.data || {};
  const included = d.included_count ?? trace.catalog_count;
  const removed = d.total_rows != null && d.unique_count != null ? d.total_rows - d.unique_count : null;
  const time = duration(d.elapsed_ms ?? span("preparing"));
  return {
    id: "catalog", title: "全量语料", icon: "database", badge: time, data: d, points: points.preparing,
    summary: join(amount(included, " 句"), d.est_tokens != null && "约 " + format(d.est_tokens) + " tokens",
      d.avoid_count != null && "避重 " + amount(d.avoid_count)) || "检查与准备",
    stats: stats([["原始语料", d.total_rows], ["去除重复", removed], ["实际入模", included]]),
    sections: [section("语料与预算", { ...stage?.fields, 检查与准备: duration(span("preparing")) }, time)],
  };
}

function selectionNodes(trace, stage, { points, span }) {
  const ai = isDirectAI(trace);
  const sel = stage?.data || {}, ver = sel.verification || {}, avoid = sel.avoidance || {};
  const info = selectionInfo(trace);
  const attempts = Array.isArray(sel.attempts) ? sel.attempts.filter(Boolean) : [];
  const gate = attempts.find(a => a.tier === "proactive_gate");
  const models = attempts.filter(a => a.tier !== "proactive_gate" && !localTier(a.tier));
  const local = sel.via === "local" || localTier(sel.tier) || !!points.local;
  const last = models.at(-1), fields = stage?.fields || {};
  const localTitle = sel.tier === "random_original" ? "随机原话" : "本地匹配";
  const fallback = avoid.strategy === "all_avoided" ? reasonLabel(avoid.strategy) : selectionFailure(sel);
  const output = { 选句结果: fields.选句结果, 选中内容: fields.选中内容, 表情包: fields.表情包 };
  const nodes = [];
  if (gate || points.gate || sel.tier === "proactive_gate") {
    const state = gate?.status === "reject" ? "未通过" : reasonLabel(gate?.status);
    const model = gate?.model || points.gate?.[0].model || sel.model;
    nodes.push({
      id: "gate", title: "主动插话判断", icon: "target", badge: duration(gate?.elapsed_ms ?? (sel.tier === "proactive_gate" ? sel.elapsed_ms : null)),
      summary: join(model, state || points.gate?.at(-1).detail), data: gate || sel, points: points.gate, error: gate?.error,
      sections: [section("门控判断", { 模型: model, 判断结果: state, 原因: gate?.reason, 熔断剩余秒数: gate?.remaining_sec })],
    });
  }
  const request = points.select?.findLast(p => p.event === "request");
  const modelRan = models.length || request || (!local && sel.tier !== "proactive_gate" && !points.gate && (has(sel) || points.select));
  if (ai && modelRan) {
    nodes.push({
      id: "select", title: stage.title, icon: "chip", badge: duration(gate ? last?.elapsed_ms : sel.elapsed_ms),
      summary: stage.subtitle || (trace.outcome === "working" ? "生成中" : "未记录生成详情"), error: stage.error, data: sel,
      sections: [section("生成详情", fields), section("尝试与诊断", stage.diagnostics)],
      points: [...points.select || [], ...points.verifying || []],
    });
  } else if (modelRan) {
    const model = last?.model || request?.model || sel.model || trace.model;
    const tier = reasonLabel(last?.tier || request?.tier || (local ? null : sel.tier));
    const state = ver.explicit_silent ? "选择静默" : ver.candidate_count != null ? "候选 " + ver.candidate_count : reasonLabel(last?.status);
    const time = models.length === 1 && last.elapsed_ms != null ? last.elapsed_ms : !local && !gate ? sel.elapsed_ms : null;
    nodes.push({
      id: "select", title: "模型选句", icon: "chip", badge: duration(time),
      summary: join(model, tier?.split(" · ")[0], state) || stage?.subtitle || "选句中",
      note: ver.explicit_silent ? "模型明确选择了静默。" : selectionFailure(sel),
      sections: [section("模型请求", {
        模型: model, 请求类型: tier, 输出字数: points.select?.findLast(p => p.event === "response")?.chars,
        选句总耗时: duration(sel.elapsed_ms), ...(!local && output),
      }), section("尝试与诊断", stage?.diagnostics || {})],
      data: sel, candidates: stage?.candidates, points: points.select, error: stage?.error,
    });
  } else if (nodes.length && points.select) {
    nodes[0].points = [...points.select, ...points.gate || []];
  }
  if (ai) {
    if (nodes.length && points.preparing) nodes[0].points = [...points.preparing, ...nodes[0].points || []];
    return nodes;
  }
  if ((!ver.explicit_silent && (has(ver) || has(avoid) || stage?.candidates?.length)) || (!local && points.verifying)) {
    const filtered = avoid.filtered_count, surviving = avoid.surviving_ranks;
    nodes.push({
      id: "verify", title: "核对与避重", icon: "shield", badge: filtered ? "已过滤 " + amount(filtered) : info.rank || "",
      summary: join(ver.matched_by_id != null && "编号匹配 " + amount(ver.matched_by_id), info.strategy || info.rank) || "复核原话与发送条件",
      extra: local ? "转入" + localTitle : null,
      note: join(fields.避重与抽签, info.rank, local && "转入" + localTitle), candidates: stage?.candidates,
      stats: stats([["有效候选", ver.candidate_count], ["过滤候选", filtered], ["剩余候选", surviving?.length]]),
      sections: [
        section("双重核对", { 编号匹配: ver.matched_by_id, 按原文找回: ver.recovered_by_text, 按标签找回表情: ver.recovered_stickers,
          截断候选: ver.truncated_candidates, 丢弃行: ver.dropped_count, 丢弃行预览: ver.dropped_preview,
          核对原话: !local ? duration(span("verifying")) : null }),
        section("避重与抽签", { 本群避重条数: trace.stages?.catalog?.avoid_count, 保留前缀: avoid.rescued_count,
          参与名次: surviving, ...(!local && output) }, info.rank),
      ],
      data: { verification: ver, avoidance: avoid, candidates: sel.candidates }, points: !local ? points.verifying : [],
    });
  }
  if (local) {
    const chosen = Array.isArray(fields.选中内容) ? fields.选中内容 : [];
    const start = !modelRan && !points.gate ? points.select : null;
    const selected = chosen.length ? "选中 " + amount(chosen.length) : "";
    nodes.push({
      id: "local", title: localTitle, icon: "target",
      badge: reasonLabel(sel.tier)?.split(" · ")[0] || "",
      summary: join(selected, chosen.join(" / ") || sel.sticker_id || selectionFailure(sel)) || (sel.action === "silent" ? "未选中原话" : "本地匹配中"),
      note: fallback, data: sel, points: [...start || [], ...points.local || [], ...points.verifying || []],
      sections: [section("选句结果", { ...output, 降级前模型: sel.model, 降级原因: fallback,
        核对原话: duration(span("verifying")) }, duration(sel.elapsed_ms)), section("尝试与诊断", stage?.diagnostics || {})],
    });
  }
  return nodes;
}

function legacyNode(trace, stage, points) {
  const id = stage.route != null ? "route-" + stage.route : Object.keys(trace.stages).find(k => trace.stages[k] === stage.data);
  const ids = trace.stages.select?.selected_ids || [];
  return {
    id, title: stage.title, icon: id === "select" ? "chip" : "target", badge: duration(stage.time),
    summary: stage.subtitle, error: stage.error, sections: [section("节点信息", stage.fields)],
    candidates: stage.candidates?.map(c => ({ chosen: ids.includes(c.cid), label: join(c.cid, c.route, c.score), trigger: c.trigger, reply: c.reply })),
    data: stage.data, points: id === "select" ? [...points.select || [], ...points.verifying || []] : [],
  };
}

function deliveryNode(trace, stage, { points, span }) {
  const d = stage.data, status = trace.outcome || d.outcome, sent = points.sending?.filter(p => p.event === "sent") || [];
  const planned = (d.planned_bubbles || trace.planned_bubbles)?.length;
  const actual = d.sent_bubbles?.length ?? (d.sent_mids?.length || sent.length || (status === "sent" ? trace.final_bubbles?.length : undefined));
  const interval = sent.length === 2 ? duration(sent[1].at_ms - sent[0].at_ms) : "";
  const time = duration(span("sending"));
  const count = d.sticker_id || trace.sticker_id || planned == null ? amount(actual) : actual + " / " + planned + " 条";
  const select = trace.stages?.select;
  const gate = select?.tier === "proactive_gate" && Array.isArray(select.attempts) && select.attempts.find(a => a?.tier === "proactive_gate");
  const reason = gate && gate.status !== "pass" ? "主动插话判断" + (gate.status === "reject" ? "未通过" : "不可用") : stage.fields.原因;
  const fields = { ...stage.fields, 原因: reason, 发送阶段耗时: time, 句间隔: interval };
  const preview = status === "dry_run";
  const bubbles = preview ? [...(trace.planned_bubbles || d.planned_bubbles || trace.final_bubbles || [])]
    : d.sent_bubbles ?? (status === "sent" ? trace.final_bubbles : null);
  if (preview && trace.sticker_id) bubbles.push("[表情包 " + trace.sticker_id + "]");
  const replies = Array.isArray(bubbles) ? bubbles.map((text, index) => {
    const item = select?.items?.find(it => it.text === text);
    return { text, id: item?.short_id || item?.id, receipt: d.sent_mids?.[index] };
  }) : [];
  if (replies.length) {
    delete fields.实发;
    if (d.sent_mids?.length === replies.length) delete fields.回执;
    if (JSON.stringify(fields.计划) === JSON.stringify(bubbles)) delete fields.计划;
  }
  const result = status === "sent" && actual != null ? join(stage.subtitle + " " + count, interval && "间隔 " + interval)
    : reason || stage.error || stage.subtitle;
  return {
    id: "delivery", title: status === "sent" ? "发送回复" : stage.subtitle,
    icon: status === "silent" ? "trackMoon" : "sendIcon", badge: time || amount(actual),
    summary: result, error: stage.error, points: points.sending, data: d,
    replies, preview, sections: [section("投递结果", fields)],
  };
}

export function decisionNodes(trace) {
  const stages = trace.stages || {}, live = trace.outcome === "working";
  const progress = progressByNode(trace), { points } = progress;
  const rows = describe(trace), delivery = rows.pop()[0];
  const batch = has(stages.batch) ? rows.shift()[0] : null;
  const context = rows.shift()[0], policy = has(stages.policy) ? rows.shift()[0] : null;
  const layers = inputs(trace, batch, context, policy, points);
  const ai = isDirectAI(trace);
  // describe() owns the legacy parallel routes and the two full-corpus stages.
  const full = rows.at(-1)?.[0].diagnostics;
  if (ai) {
    for (const step of selectionNodes(trace, rows[0][0], progress)) layers.push([step]);
  } else if (full || !rows.length) {
    const catalog = rows[0]?.[0], selection = rows[1]?.[0];
    if (has(catalog?.data) || points.preparing || trace.catalog_count != null) layers.push([catalogNode(trace, catalog, progress)]);
    for (const step of selectionNodes(trace, has(selection?.data) ? selection : null, progress)) layers.push([step]);
  } else {
    for (const row of rows) layers.push(row.map(stage => legacyNode(trace, stage, points)));
  }
  if (!live && (has(delivery.data) || (trace.outcome && !batch?.data.skipped))) layers.push([deliveryNode(trace, delivery, progress)]);
  if (live) {
    const current = trace.stage || (stages.progress || trace.progress)?.at(-1)?.stage;
    const generated = layers.at(-1)[0].id === "select";
    const fallback = {
      preparing: ai ? ["preparing", "准备回复", "sliders"] : ["catalog", "检查与准备", "database"],
      selecting: ["select", ai ? "AI 生成回复" : "模型选句", "chip"],
      verifying: ai && generated ? null : ["verify", ai ? "检查发送条件" : "核对原话", "shield"],
      sending: ["delivery", "发送回复", "sendIcon"],
    }[current];
    if (fallback && !layers.flat().some(n => n.id === fallback[0] || (current === "selecting" && ["local", "gate"].includes(n.id)))) {
      const [id, title, icon] = fallback;
      layers.push([{ id, title, icon, badge: "", summary: trace.detail || trace.model || "进行中", data: { stage: current }, points: points[current] }]);
    }
    const active = layers.at(-1)[0];
    active.active = true;
    active.badge = "进行中";
  }
  return layers;
}
