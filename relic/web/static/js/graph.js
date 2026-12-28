import { isDirectAI, policyStage, reasonLabel, selectionFailure, selectionInfo } from "./policy.js";
import { button, date, node } from "./dom.js";

const ms = value => value == null ? "—" : value + " ms";
const present = data => !!data && Object.keys(data).length > 0;

function result(t, reason) {
  const delivery = t.stages?.delivery;
  const outcome = t.outcome || delivery?.outcome;
  switch (outcome) {
    case "sent": return delivery?.partial_delivery ? "部分发送" : "已发送";
    case "silent":
      if (reason === "select_unavailable") return isDirectAI(t) ? "生成失败（静默）" : "选句失败（静默）";
      return "保持静默";
    case "dry_run": return t.mode === "simulate" ? "沙盒试聊" : "观察试跑";
    case "skipped": return "已跳过";
    case "preempted": return "已抢占";
    case "error": return "执行异常";
    default: return outcome || "结果未记录";
  }
}

const records = value => Array.isArray(value) ? value.filter(v => v && typeof v === "object") : [];
const join = parts => parts.filter(Boolean).join(" · ");
const count = (label, value) => value == null ? "" : label + " " + value;

function attemptText(a, directAI = false) {
  return join([
    a.tier === "proactive_gate" ? "主动插话判断" : reasonLabel(a.tier), a.model,
    a.status === "reject" ? "未通过" : reasonLabel(a.status), a.elapsed_ms != null && ms(a.elapsed_ms),
    a.new_chars != null && `缩至 ${a.new_chars} 字符`,
    a.remaining_sec != null && `剩余 ${a.remaining_sec} 秒`,
    a.skip_sec != null && `暂停 ${a.skip_sec} 秒`,
    count("候选", a.candidate_count), a.chosen_rank > 0 && `选中第 ${a.chosen_rank} 名`, reasonLabel(a.strategy),
    count("丢弃行", a.dropped_count), count(directAI ? "消息" : "原话", a.count),
    a.kind === "sticker" && "表情包", a.relaxed_avoid && "放宽避重", a.error || a.reason, a.message,
  ]);
}

function directAIStage(t, catalog, select) {
  const ver = select.verification || {};
  const attempts = records(select.attempts);
  const last = attempts.at(-1);
  const progress = t.stages?.progress || t.progress || [];
  const request = progress.findLast(p => p.event === "request");
  const model = last?.model || request?.model || select.model || t.model;
  const tier = last?.tier || request?.tier || select.tier || (typeof select.tool === "string" ? select.tool.split(":")[1] : "");
  const gateOnly = tier === "proactive_gate";
  const failure = (select.error_detail?.reason || select.error) === "model_unavailable" ? "没有可用的生成模型" : selectionFailure(select);
  const bubbles = ver.bubble_count ?? select.draft_bubbles?.length;
  const stickers = ver.sticker_count ?? (select.sticker_id ? 1 : 0);
  let state = join([bubbles != null && `${bubbles} 条气泡`, stickers > 0 && `${stickers} 张表情包`]);
  if (gateOnly) state = last?.status === "reject" ? "未通过" : reasonLabel(last?.status);
  if (ver.explicit_silent) state = "选择静默";
  return {
    title: gateOnly ? "主动插话判断" : "AI 生成回复", data: select, error: failure,
    subtitle: join([model, !gateOnly && reasonLabel(tier)?.split(" · ")[0], failure || state]),
    fields: {
      回复模式: reasonLabel("ai_direct"), 模型: model, 请求层级: gateOnly ? "主动插话判断" : reasonLabel(tier),
      允许调用工具: ver.allow_tools == null ? null : ver.allow_tools ? "是" : "否",
      气泡条数: bubbles, 生成内容: select.draft_bubbles, 表情包数量: stickers || null, 表情包: select.sticker_id,
      可用表情包: catalog.sticker_count || null, 避重表情包: catalog.avoid_sticker_count || null,
      跳过重复表情包: ver.avoided_sticker_dropped ? "是" : null,
      输出字数: progress.findLast(p => p.event === "response" && p.chars != null)?.chars,
    },
    diagnostics: {
      尝试记录: attempts.map(attempt => attemptText(attempt, true)),
      失败原因: failure, 异常信息: select.error_detail?.message,
    },
  };
}

function itemText(item) {
  const id = item.short_id || item.id;
  const label = item.type === "sticker" ? `[表情包 ${id || ""}]` : id && "#" + id;
  return [label, item.text, item.recovery && `（${reasonLabel(item.recovery)}）`].filter(Boolean).join(" ");
}

function fullCorpusStages(t, catalog, select) {
  const info = selectionInfo(t);
  const diag = select.error_detail || {};
  const ver = select.verification || {};
  const avoid = select.avoidance || {};
  const fallback = select.via === "local" && select.action !== "silent";
  const failure = selectionFailure(select);
  const items = records(select.items).map(itemText);
  const candidates = records(select.candidates).map(c => {
    // Prefix rescue keeps the original candidate in the trace and marks the winner by rank.
    const chosen = c.status === "chosen" || (c.rank > 0 && c.rank === info.chosenRank);
    return {
      chosen,
      label: join([
        c.rank != null && `第 ${c.rank} 名`, count("权重", c.weight), reasonLabel(c.status),
        chosen && c.status !== "chosen" && "已选中", c.truncated && "已截断",
      ]),
      reply: records(c.items).map(itemText).join("\n"),
    };
  });

  return [[{
    title: "全量语料与避重", data: catalog,
    subtitle: join([
      count("去重", catalog.unique_count), catalog.est_tokens != null && `约 ${catalog.est_tokens} tokens`,
      count("避重", catalog.avoid_count),
    ]),
    fields: {
      语料总条数: catalog.total_rows, 去重原句数: catalog.unique_count, 入模句数: catalog.included_count,
      语料字符数: catalog.total_chars, "语料估算 tokens": catalog.est_tokens,
      本群避重条数: catalog.avoid_count, 避重表情包: catalog.avoid_sticker_count, 可用表情包: catalog.sticker_count,
      预算截断: catalog.truncated_to_budget == null ? null : catalog.truncated_to_budget ? "已按预算采样" : "未截断",
      语料指纹: catalog.digest,
    },
  }], [{
    title: "全量选句与双重核对", data: select,
    subtitle: (!fallback && failure) || join([info.tier, info.rank]),
    error: fallback ? "" : select.error, showSubtitleOnError: true,
    candidates,
    fields: {
      选句结果: join([info.tier, info.model, info.rank]),
      双重核对: join([
        ver.explicit_silent && "模型选择静默", count("有效候选", ver.candidate_count),
        count("编号匹配", ver.matched_by_id), count("按原文找回", ver.recovered_by_text),
        count("按标签找回表情", ver.recovered_stickers), count("截断候选", ver.truncated_candidates),
        count("丢弃行", ver.dropped_count),
      ]),
      避重与抽签: join([
        info.strategy, count("过滤", avoid.filtered_count), count("保留前缀", avoid.rescued_count),
        Array.isArray(avoid.surviving_ranks) && avoid.surviving_ranks.length && "参与抽签的名次 " + avoid.surviving_ranks.join("、"),
      ]),
      选中内容: items.length ? items : select.draft_bubbles,
      表情包: select.sticker_id,
    },
    diagnostics: {
      尝试记录: records(select.attempts).map(attempt => attemptText(attempt)),
      [fallback ? "降级原因" : "失败原因"]: failure,
      异常信息: diag.message,
      丢弃行预览: ver.dropped_preview || diag.dropped_preview,
      原始输出预览: diag.text_preview,
    },
  }]];
}

function legacyStages({ plan, recall, select, critic }) {
  const diag = select.error_detail || {};
  const failure = selectionFailure(select);
  const countCheck = [
    Array.isArray(diag.expected_range) && diag.expected_range.length && "期望 " + diag.expected_range.join("–"),
    diag.count != null && "实际 " + diag.count,
  ].filter(Boolean).join(" · ");
  const routes = recall.routes || {}, times = recall.route_latencies_ms || {}, errors = recall.route_errors || {};
  const routeIds = new Set([...Object.keys(routes), ...Object.keys(times), ...Object.keys(errors)]);
  const candidates = records(recall.top_candidates);
  const branches = [...routeIds].map(id => ({
    title: id,
    fields: { 命中数: routes[id] ?? 0 }, candidates: candidates.filter(c => c.route === id),
    route: id, time: times[id], subtitle: (routes[id] ?? 0) + " 条",
    missing: times[id] == null && !routes[id] && !Object.hasOwn(errors, id),
    error: Object.hasOwn(errors, id) ? errors[id] : "",
    data: { route: id, hits: routes[id], elapsed_ms: times[id], error: errors[id] },
  }));
  const stages = [
    { title: "意图规划", data: plan, subtitle: plan.reply_intent || plan.model || "本地检索",
      fields: { 模型: plan.model, 回复意图: plan.reply_intent, 情绪: plan.mood, 动作: plan.response_act, 查询: plan.queries } },
    { title: "召回与融合", data: recall, candidates, subtitle: `${recall.recalled ?? 0} 条召回 → ${recall.candidate_count ?? 0} 条候选`,
      error: [recall.error, recall.vector_error, ...Object.values(recall.reranker_errors || {})].filter(Boolean).join("\n"),
      fields: { 耗时口径: "包含并行召回与融合，分支耗时不可累加。", 总召回: recall.recalled, 冷却过滤: recall.cooldown_filtered, 候选数: recall.candidate_count } },
    { title: "原话选句", data: select, subtitle: failure || select.tool || select.via, showSubtitleOnError: true,
      fields: { 模型: select.model, 工具: select.tool || diag.tool, 失败原因: failure,
        工具策略: diag.tool_choice, 结束原因: diag.finish_reason, 数量校验: countCheck,
        异常信息: diag.message, 原始输出预览: diag.text_preview || diag.args_preview,
        编号: select.selected_ids, 草稿: select.draft_bubbles, 表情: select.sticker_id } },
    { title: "历史审核", data: critic, subtitle: ({ keep:"保留", revise:"删改", reject:"拦截", skipped:"已跳过" })[critic.verdict] || critic.verdict,
      missing: critic.verdict === "skipped", fields: { 结论: critic.verdict, 输入: critic.input_bubbles, 删除: critic.dropped_bubbles, 保留: critic.final_bubbles } },
  ];
  const rows = stages.map(stage => [stage]);
  if (branches.length) rows.splice(1, 0, branches);
  return rows.filter(row => present(row[0].data));
}

export function batchInfo(batch) {
  const messages = Array.isArray(batch.messages) ? batch.messages : [];
  const size = batch.count ?? messages.length;
  const trigger = batch.trigger === "direct" ? "被 @ 或引用触发"
    : batch.trigger === "proactive" ? "定时触发" : "未记录触发方式";
  const reset = batch.watermark_reset === false ? "未重置" : batch.watermark_ts ? date(batch.watermark_ts) : null;
  const context = batch.context_count == null ? "" : join([
    "近期上下文 " + batch.context_count + " 条",
    batch.context_batch_count == null ? "本包命中数未知" : "其中本包 " + batch.context_batch_count + " 条",
  ]);
  const preview = size > messages.length && messages.length ? `仅展示最后 ${messages.length} 条` : "";
  return {
    size, trigger, context, messages, preview,
    subtitle: `入包 ${size} 条 · ${trigger}`,
    fields: {
      入包消息: size + " 条", 触发方式: trigger,
      判断结果: batch.skipped ? join(["打包后跳过", reasonLabel(batch.reason)]) : null,
      其中普通消息: batch.buffered_count == null ? null : batch.buffered_count + " 条",
      上下文构成: context,
      主动间隔: batch.interval_sec == null ? null : batch.interval_sec ? batch.interval_sec + " 秒" : "关闭",
      打包窗口: batch.window_sec == null ? null : batch.window_sec + " 秒",
      水位重置时间: reset, 消息预览: preview,
    },
  };
}

export function describe(t) {
  const s = t.stages || {};
  const context = s.context || {}, delivery = s.delivery || {}, select = s.select || {};
  const plan = s.plan || {}, recall = s.recall || {}, critic = s.critic || {};
  const full = present(s.catalog) || select.tier || select.attempts || select.verification || select.avoidance || select.candidates;
  // Older traces recorded selection failures as model_silent.
  const reason = selectionFailure(select) && delivery.reason === "model_silent" ? "select_unavailable" : delivery.reason;
  const outcome = result(t, reason);
  const rows = [[{
    title: "消息上下文", data: context, subtitle: t.trigger_text,
    fields: {
      触发消息: join([t.trigger_speaker, t.trigger_text]), 会话: t.chat_name || t.chat_key,
      上下文条数: context.window_count, 引用: t.quoted_message, 视觉标签: t.visual_tags,
      识图耗时: context.vision_ms ? ms(context.vision_ms) : null,
    },
  }]];
  if (present(s.batch)) {
    const { subtitle, fields, messages } = batchInfo(s.batch);
    rows.unshift([{
      title: "打包判断", data: s.batch, subtitle,
      fields: { ...fields, 本包消息列表: messages },
    }]);
  }
  if (present(s.policy)) rows.push([policyStage(s.policy)]);
  if (isDirectAI(t)) rows.push([directAIStage(t, s.catalog || {}, select)]);
  else if (full) rows.push(...fullCorpusStages(t, s.catalog || {}, select));
  else if ([plan, recall, critic, select].some(present)) rows.push(...legacyStages({ plan, recall, select, critic }));
  rows.push([{
    title: "投递结果", data: delivery, subtitle: outcome, showSubtitleOnError: true,
    error: delivery.error || (delivery.partial_delivery ? "仅部分投递成功" : ""),
    fields: {
      结果: outcome, 原因: reason === "select_unavailable" && isDirectAI(t) ? "AI 生成失败" : reasonLabel(reason),
      计划: t.planned_bubbles || delivery.planned_bubbles,
      实发: delivery.sent_bubbles, 表情: t.sticker_id || delivery.sticker_id, 回执: delivery.sent_mids, 全程耗时: ms(t.elapsed_ms),
    },
  }]);
  for (const stage of rows.flat()) {
    stage.time ??= stage.data.elapsed_ms;
    stage.missing ||= !present(stage.data);
    stage.error ??= stage.data.error;
  }
  return rows;
}

export function renderGraph(t) {
  // Keep the sandbox observer local to its element, including repeated opens.
  if (!customElements.get("decision-graph")) {
    customElements.define("decision-graph", class extends HTMLElement {
      connectedCallback() { this.observer?.observe(this.querySelector(".graph")); }
      disconnectedCallback() { this.observer?.disconnect(); }
    });
  }
  const root = node("decision-graph");
  const graph = node("div", null, "graph");
  const inspector = node("section", null, "inspector");
  const canvas = node("div", null, "canvas");
  canvas.append(graph);
  const head = node("div", null, "row wrap graph-head");
  const stamp = join([t.started_at != null && date(t.started_at), t.trace_id]);
  head.append(node("strong", "决策图 · " + ms(t.elapsed_ms)), node("small", stamp, "num"));
  root.append(head, canvas, inspector);
  const layers = describe(t);
  let active;

  function inspect(stage, scroll) {
    active = stage;
    for (const item of layers.flat()) item.el.setAttribute("aria-pressed", item === stage);
    drawEdges();
    const box = inspector;
    box.replaceChildren(node("small", "节点详情  /  " + ms(stage.time), "num"), node("h2", stage.title));
    if (stage.error) box.append(node("p", stage.error, "notice err"));
    if (stage.missing) box.append(node("small", "本轮跳过或没有独立执行记录。"));
    function appendFields(fields) {
      for (const [label, value] of Object.entries(fields)) {
        if (value == null || value === "" || value?.length === 0) continue;
        box.append(node("h3", label), node("p", Array.isArray(value) ? value.join("\n") : value));
      }
    }
    if (present(stage.data)) appendFields(stage.fields);
    if (stage.candidates?.length) {
      box.append(node("h3", "候选预览 · " + stage.candidates.length));
      const ids = t.stages?.select?.selected_ids;
      for (const c of stage.candidates) {
        const chosen = c.chosen ?? (Array.isArray(ids) && ids.includes(c.cid));
        const card = node("div", null, "candidate" + (chosen ? " chosen" : ""));
        const label = c.label ?? [c.cid, c.route, c.score, chosen && "已选"].filter(v => v !== false && v != null).join(" · ");
        card.append(node("small", label, "num"));
        if (c.trigger) card.append(node("small", c.trigger));
        card.append(node("p", c.reply));
        box.append(card);
      }
    }
    if (stage.diagnostics) appendFields(stage.diagnostics);
    box.append(node("h3", "节点原始数据"), node("pre", JSON.stringify(stage.data, null, 2)));
    box.scrollTop = 0;
    if (scroll && box.offsetTop >= canvas.offsetTop + canvas.offsetHeight) {
      box.append(button("返回决策图 ↑", () => stage.el.scrollIntoView({ block: "center" }), "thin"));
      box.scrollIntoView({ block: "start" });
    }
  }

  // Connect adjacent layers using the measured card positions, including custom retrieval routes.
  function drawEdges() {
    const svg = graph.querySelector("svg");
    if (!svg) return;
    const origin = svg.getBoundingClientRect();
    svg.replaceChildren();
    for (let i = 1; i < layers.length; i++) {
      for (const a of layers[i - 1]) for (const b of layers[i]) {
        const from = a.el.getBoundingClientRect(), to = b.el.getBoundingClientRect();
        const x = from.left + from.width / 2 - origin.left, y = from.bottom - origin.top;
        const u = to.left + to.width / 2 - origin.left, v = to.top - origin.top;
        const mid = (y + v) / 2;
        const edge = document.createElementNS(svg.namespaceURI, "path");
        edge.setAttribute("d", `M${x} ${y} C${x} ${mid} ${u} ${mid} ${u} ${v - 4} M${u-3} ${v-7} l3 3 3 -3`);
        if (a.missing || b.missing) edge.classList.add("missing");
        else if (a === active || b === active) edge.classList.add("active");
        svg.append(edge);
      }
    }
  }
  root.observer = new ResizeObserver(drawEdges);
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("aria-hidden", "true");
  graph.replaceChildren(svg);
  for (const layer of layers) {
    const row = node("div", null, "layer" + (layer[0].route ? " parallel" : ""));
    row.onscroll = drawEdges;
    for (const stage of layer) {
      const el = stage.el = button(null, () => inspect(stage, true), "step");
      if (stage.route) el.classList.add("route");
      if (stage.error) el.classList.add("warn");
      else if (stage.missing) el.classList.add("missing");
      el.append(node("b", stage.title), node("span", stage.title === "召回与融合" ? "合计 " + ms(stage.time) : ms(stage.time), "num"),
        node("small", stage.error && !stage.showSubtitleOnError ? "异常 · 查看详情" : stage.missing ? "跳过 / 未记录" : stage.subtitle || "已记录"));
      row.append(el);
    }
    graph.append(row);
  }
  const all = layers.flat();
  inspect(all.find(item => item.error) || all.find(item => (item.candidates || (isDirectAI(t) && item.data === t.stages?.select)) && !item.route && !item.missing)
    || all.find(item => !item.missing) || all[0]);
  return root;
}
