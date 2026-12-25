import { policyStage, reasonLabel, selectionFailure } from "./policy.js";
import { button, date, node } from "./dom.js";

const routeLabels = { hyde: "HyDE", vector: "向量", act: "动作桶", raw: "原句", exploration: "条件探索" };
const ms = value => value == null ? "—" : value + " ms";
const present = data => !!data && Object.keys(data).length > 0;

function result(t, reason) {
  const delivery = t.stages.delivery;
  const outcome = t.outcome || delivery?.outcome;
  switch (outcome) {
    case "sent": return delivery?.partial_delivery ? "部分发送" : "已发送";
    case "silent": return reason === "select_unavailable" ? "选句失败（静默）" : "保持静默";
    case "dry_run": return "观察试跑";
    case "skipped": return "已跳过";
    case "preempted": return "已抢占";
    case "error": return "执行异常";
    default: return outcome || "结果未记录";
  }
}

function describeFullCorpus(t) {
  const { context = {}, catalog = {}, select = {}, delivery = {} } = t.stages;
  const diag = select.error_detail || {};
  const ver = select.verification || {};
  const avoid = select.avoidance || {};
  const failure = selectionFailure(select);
  const reason = delivery.reason;
  const outcome = result(t, reason);

  const tierName = reasonLabel(select.tier) || select.via || "—";
  const attemptsText = (select.attempts || []).map(a =>
    [reasonLabel(a.tier) || a.tier, a.model, a.status, a.elapsed_ms != null && ms(a.elapsed_ms), a.error].filter(Boolean).join(" · ")
  );
  const verifySummary = present(ver)
    ? `编号匹配 ${ver.matched_by_id ?? 0} · 原文认回 ${ver.recovered_by_text ?? 0} · 表情认回 ${ver.recovered_stickers ?? 0} · 截断候选 ${ver.truncated_candidates ?? 0}`
    : null;
  const avoidSummary = present(avoid)
    ? [reasonLabel(avoid.strategy) || avoid.strategy, avoid.chosen_rank ? `选中第 ${avoid.chosen_rank} 名` : null, `滤掉 ${avoid.filtered_count ?? 0} 个`].filter(Boolean).join(" · ")
    : null;

  const rankedCandidates = (select.candidates || []).map(c => ({
    cid: `回复${c.rank}`,
    route: `权重 ${c.weight} · ${{ chosen: "已选中", valid: "候选", filtered: "避重滤掉", prefix_rescued: "开头抢救" }[c.status] || c.status}`,
    score: c.truncated ? "已截断" : null,
    chosen: c.status === "chosen",
    reply: (c.items || []).map(it => it.type === "sticker" ? `[表情包 ${it.short_id || it.id}] ${it.text || ""}`.trim() : `${it.short_id ? it.short_id + ": " : ""}${it.text}`).join("\n"),
  }));

  const stages = [
    {
      title: "消息上下文", data: context, subtitle: t.trigger_text,
      fields: {
        触发消息: [t.trigger_speaker, t.trigger_text].filter(Boolean).join(" · "),
        会话: t.chat_name || t.chat_key,
        上下文条数: context.window_count,
        引用: t.quoted_message,
        视觉标签: t.visual_tags,
        识图耗时: context.vision_ms ? ms(context.vision_ms) : null,
      },
    },
    {
      title: "全量语料与避重", data: catalog,
      subtitle: `${catalog.included_count ?? catalog.unique_count ?? 0} 句去重 · 约 ${catalog.est_tokens ?? 0} tok`,
      fields: {
        语料总条数: catalog.total_rows,
        去重原句数: catalog.unique_count,
        入模句数: catalog.included_count,
        估算输入Token: catalog.est_tokens,
        语料指纹: catalog.digest,
        本群避重条数: catalog.avoid_count,
        可用表情包: catalog.sticker_count,
        预算截断: catalog.truncated_to_budget ? "是（超出上限已分层采样）" : "否（全量进 Prompt）",
      },
    },
    {
      title: "全量挑梗与核对", data: select,
      subtitle: failure || [tierName, select.chosen_rank ? `第 ${select.chosen_rank} 名` : null].filter(Boolean).join(" · "),
      showSubtitleOnError: true,
      candidates: rankedCandidates,
      fields: {
        命中层级: tierName,
        模型: select.model,
        双重核对: verifySummary,
        避重与抽签: avoidSummary,
        失败原因: failure,
        异常信息: diag.message,
        原始输出预览: diag.text_preview,
        降级尝试链: attemptsText,
        选中原话: select.draft_bubbles,
        表情包: select.sticker_id,
      },
    },
    {
      title: "投递结果", data: delivery, subtitle: outcome, showSubtitleOnError: true,
      error: delivery.error || (delivery.partial_delivery ? "仅部分投递成功" : ""),
      fields: {
        结果: outcome,
        原因: reasonLabel(reason),
        计划: t.planned_bubbles,
        实发: delivery.sent_bubbles,
        表情: t.sticker_id,
        回执: delivery.sent_mids,
        全程耗时: ms(t.elapsed_ms),
      },
    },
  ];
  for (const stage of stages) {
    stage.time ??= stage.data.elapsed_ms;
    stage.missing ||= !present(stage.data);
    stage.error ||= stage.data.error;
  }
  const rows = stages.map(stage => [stage]);
  if (present(t.stages.policy)) rows.splice(1, 0, [policyStage(t.stages.policy)]);
  return rows;
}

function describe(t) {
  if (present(t.stages?.catalog) || t.stages?.select?.tier) {
    return describeFullCorpus(t);
  }
  const { context = {}, plan = {}, recall = {}, select = {}, critic = {}, delivery = {} } = t.stages;
  const diag = select.error_detail || {};
  const failure = selectionFailure(select);
  // Older traces recorded selection failures as model_silent.
  const reason = failure && delivery.reason === "model_silent" ? "select_unavailable" : delivery.reason;
  const outcome = result(t, reason);
  const countCheck = [
    diag.expected_range?.length && "期望 " + diag.expected_range.join("–"),
    diag.count != null && "实际 " + diag.count,
  ].filter(Boolean).join(" · ");
  const { routes = {}, route_latencies_ms: times = {}, route_errors: errors = {} } = recall;
  const routeIds = new Set([...Object.keys(routes), ...Object.keys(times), ...Object.keys(errors)]);
  routeIds.delete("lexical");
  const branches = [...routeIds].map(id => ({
    title: Object.hasOwn(routeLabels, id) ? routeLabels[id] : id,
    route: id, time: times[id], subtitle: (routes[id] ?? 0) + " 条",
    missing: times[id] == null && !routes[id] && !Object.hasOwn(errors, id),
    error: Object.hasOwn(errors, id) ? errors[id] : "",
    data: { route: id, hits: routes[id], elapsed_ms: times[id], error: errors[id] },
  }));
  const stages = [
    { title: "消息上下文", data: context, subtitle: t.trigger_text,
      fields: { 触发消息: [t.trigger_speaker, t.trigger_text].filter(Boolean).join(" · "), 会话: t.chat_name || t.chat_key,
        上下文条数: context.window_count, 引用: t.quoted_message, 视觉标签: t.visual_tags, 识图耗时: context.vision_ms ? ms(context.vision_ms) : null } },
    { title: "意图规划", data: plan, subtitle: plan.reply_intent || plan.model || "本地检索",
      fields: { 模型: plan.model, 回复意图: plan.reply_intent, 情绪: plan.mood, 动作: plan.response_act, "HyDE 查询": plan.queries } },
    { title: "召回与融合", data: recall, subtitle: `${recall.recalled ?? 0} 条召回 → ${recall.candidate_count ?? 0} 条候选`,
      error: [recall.vector_error, ...Object.values(recall.reranker_errors || {})].filter(Boolean).join("\n"),
      fields: { 耗时口径: "包含并行召回与融合，分支耗时不可累加。", 总召回: recall.recalled, 冷却过滤: recall.cooldown_filtered, 候选数: recall.candidate_count } },
    { title: "原话选句", data: select, subtitle: failure || select.tool || select.via, showSubtitleOnError: true,
      fields: { 模型: select.model, 工具: select.tool || diag.tool, 失败原因: failure,
        工具策略: diag.tool_choice, 结束原因: diag.finish_reason, 数量校验: countCheck,
        异常信息: diag.message, 原始输出预览: diag.text_preview || diag.args_preview,
        编号: select.selected_ids, 草稿: select.draft_bubbles, 表情: select.sticker_id } },
    { title: "审稿", data: critic, subtitle: ({ keep:"保留", revise:"删改", reject:"拦截", skipped:"已跳过" })[critic.verdict] || critic.verdict,
      missing: critic.verdict === "skipped", fields: { 结论: critic.verdict, 输入: critic.input_bubbles, 删除: critic.dropped_bubbles, 保留: critic.final_bubbles } },
    { title: "投递结果", data: delivery, subtitle: outcome, showSubtitleOnError: true,
      error: delivery.error || (delivery.partial_delivery ? "仅部分投递成功" : ""),
      fields: { 结果: outcome, 原因: reasonLabel(reason), 计划: t.planned_bubbles, 实发: delivery.sent_bubbles, 表情: t.sticker_id, 回执: delivery.sent_mids, 全程耗时: ms(t.elapsed_ms) } },
  ];
  for (const stage of stages) {
    stage.time ??= stage.data.elapsed_ms;
    stage.missing ||= !present(stage.data);
    stage.error ||= stage.data.error;
  }
  stages[2].candidates = recall.top_candidates;
  for (const branch of branches) {
    branch.fields = { 命中数: routes[branch.route] ?? 0, 预览范围: "仅展示进入候选预览的原话，按最终来源标记筛选。" };
    branch.candidates = (recall.top_candidates || []).filter(c => c.route === branch.route);
  }
  const rows = stages.map(stage => [stage]);
  if (branches.length) rows.splice(2, 0, branches);
  if (present(t.stages.policy)) rows.splice(1, 0, [policyStage(t.stages.policy)]);
  return rows;
}

// Each expanded event owns its selection and edge geometry.
class DecisionGraph extends HTMLElement {
  connectedCallback() { this.observer?.observe(this.querySelector(".graph")); }
  disconnectedCallback() { this.observer?.disconnect(); }
}
customElements.define("decision-graph", DecisionGraph);

export function renderGraph(t) {
  const root = node("decision-graph");
  const graph = node("div", null, "graph");
  const inspector = node("section", null, "inspector");
  const canvas = node("div", null, "canvas");
  canvas.append(graph);
  const head = node("div", null, "row wrap graph-head");
  head.append(node("strong", "决策图 · " + ms(t.elapsed_ms)), node("small", date(t.started_at) + " · " + t.trace_id, "num"));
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
    for (const [label, value] of Object.entries(stage.fields)) {
      if (stage.missing && !stage.error && !stage.route && !present(stage.data)) break;
      if (value == null || value === "" || value?.length === 0) continue;
      box.append(node("h3", label), node("p", Array.isArray(value) ? value.join("\n") : value));
    }
    if (stage.candidates?.length) {
      box.append(node("h3", "候选预览 · " + stage.candidates.length));
      for (const c of stage.candidates) {
        const chosen = c.chosen === true || t.stages.select?.selected_ids?.includes(c.cid);
        const card = node("div", null, "candidate" + (chosen ? " chosen" : ""));
        card.append(node("small", [c.cid, c.route, c.score, chosen && "已选"].filter(v => v !== false && v != null).join(" · "), "num"));
        if (c.trigger) card.append(node("small", c.trigger));
        card.append(node("p", c.reply));
        box.append(card);
      }
    }
    const raw = node("details");
    raw.append(node("summary", "节点原始数据"), node("pre", JSON.stringify(stage.data, null, 2)));
    box.append(raw);
    box.scrollTop = 0;
    if (scroll && root.clientWidth < 810) {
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
  inspect(all.find(item => item.error) || all.find(item => item.candidates && !item.route) || all[0]);
  return root;
}
