import { node, timeShort } from "./dom.js";

const outcomeBadges = {
  sent: ["已实发", "good"],
  dry_run: ["观察试跑", "purple"],
  silent: ["保持静默", ""],
  preempted: ["已抢占/叫停", "warn"],
  skipped: ["已跳过", ""],
  error: ["异常", "err"],
};

const modeLabels = {
  live: "正式",
  observe_dry_run: "观察试跑",
  simulate: "沙盒试聊",
};

export function renderTraceStages(trace) {
  const stages = trace.stages || {};
  const wrap = node("div", null, "trace-stages");

  // Context stage
  const ctx = stages.context || {};
  const ctxBox = node("div", null, "stage-box");
  ctxBox.append(
    node("div", null, "stage-title"),
    node("div", `触发发言 · ${trace.trigger_speaker || "群友"}：${trace.trigger_text || ""}`, "stage-kv")
  );
  ctxBox.firstChild.append(
    node("span", "① 上下文与输入信号"),
    node("span", `窗口 ${ctx.window_count ?? 0} 条` + (ctx.vision_ms ? ` · 识图 ${ctx.vision_ms} ms` : ""), "num")
  );
  if (trace.quoted_message?.length === 2) {
    ctxBox.append(node("div", `引用原话${ctx.backfilled_quote ? "（回溯）" : ""} · ${trace.quoted_message[0]}：${trace.quoted_message[1]}`, "stage-kv"));
  }
  if (trace.visual_tags) {
    ctxBox.append(node("div", `视觉安全标签 · ${trace.visual_tags}`, "stage-kv mint"));
  }
  wrap.append(ctxBox);

  // Stage 1: Plan
  const plan = stages.plan || {};
  const planBox = node("div", null, "stage-box");
  const planHead = node("div", null, "stage-title");
  planHead.append(
    node("span", "② Stage 1 · HyDE 意图与假设短句规划"),
    node("span", `${plan.model || "未调用模型"} · ${plan.elapsed_ms ?? 0} ms`, "num")
  );
  planBox.append(planHead);
  if (plan.reply_intent) planBox.append(node("div", `回复意图 · ${plan.reply_intent}`, "stage-kv"));
  if (plan.mood) planBox.append(node("div", `情绪口吻 · ${plan.mood}` + (plan.response_act?.length ? ` · 动作桶 [${plan.response_act.join(", ")}]` : ""), "stage-kv"));
  if (plan.queries?.length) planBox.append(node("div", `HyDE 查询词 · ${plan.queries.join("  |  ")}`, "stage-kv"));
  if (!plan.queries?.length && !plan.reply_intent) planBox.append(node("div", "未使用规划模型（直接进入原句词法检索）", "stage-kv"));
  wrap.append(planBox);

  // Stage 2: Recall
  const rec = stages.recall || {};
  const routes = rec.routes || {};
  const recBox = node("div", null, "stage-box");
  const recHead = node("div", null, "stage-title");
  recHead.append(
    node("span", "③ Stage 2 · 五路混合召回与分层 MMR"),
    node("span", `召回 ${rec.recalled ?? 0} → 冷却过滤 ${rec.cooldown_filtered ?? 0} → 候选 ${rec.candidate_count ?? 0} · ${rec.elapsed_ms ?? 0} ms`, "num")
  );
  recBox.append(
    recHead,
    node("div", `各路命中 · HyDE ${routes.hyde ?? 0} · 向量 ${routes.vector ?? 0} · 动作桶 ${routes.act ?? 0} · 原句引用 ${routes.raw ?? 0} · 条件探索 ${routes.exploration ?? 0}`, "stage-kv")
  );
  if (rec.vector_error) recBox.append(node("div", `向量检索降级 · ${rec.vector_error}`, "stage-kv gold"));
  if (rec.top_candidates?.length) {
    const topDet = node("details");
    topDet.append(node("summary", `查看候选池 Top ${rec.top_candidates.length}`));
    const ol = node("ol", null, "cand-list");
    for (const c of rec.top_candidates) {
      ol.append(node("li", `[${c.cid} · ${c.route} · ${c.score}] ${c.trigger ? c.trigger + " → " : ""}${c.reply}`));
    }
    topDet.append(ol);
    recBox.append(topDet);
  }
  wrap.append(recBox);

  // Stage 3A & 3B: Select + Critic
  const sel = stages.select || {};
  const crit = stages.critic || {};
  const selBox = node("div", null, "stage-box");
  const selHead = node("div", null, "stage-title");
  selHead.append(
    node("span", "④ Stage 3 · 纯原话工具选句 & Critic 删句审稿"),
    node("span", `${sel.tool || sel.via || "-"} (${sel.elapsed_ms ?? 0} ms) · Critic ${crit.verdict || "skipped"} (${crit.elapsed_ms ?? 0} ms)`, "num")
  );
  selBox.append(selHead);
  if (sel.selected_ids?.length) {
    selBox.append(node("div", `选中编号 · ${sel.selected_ids.join(", ")}` + (crit.verdict === "revise" ? ` → 审稿保留 ${crit.kept_ids?.join(", ")}` : ""), "stage-kv"));
  }
  const draftBubbles = sel.draft_bubbles || [];
  const droppedSet = new Set(crit.dropped_bubbles || []);
  if (draftBubbles.length) {
    const bl = node("div", null, "bubble-list");
    for (const b of draftBubbles) {
      const isDrop = crit.verdict === "reject" || droppedSet.has(b);
      bl.append(node("div", (isDrop ? "[审稿剔除] " : "") + b, "bubble-pill" + (isDrop ? " dropped" : "")));
    }
    selBox.append(bl);
  } else if (sel.sticker_id) {
    selBox.append(node("div", `选用表情包 · ${sel.sticker_id}`, "stage-kv"));
  } else {
    selBox.append(node("div", `模型决定不接话 (${sel.error || "stay_silent"})`, "stage-kv"));
  }
  wrap.append(selBox);

  // Stage 4: Delivery
  const del = stages.delivery || {};
  const delBox = node("div", null, "stage-box");
  const delHead = node("div", null, "stage-title");
  delHead.append(
    node("span", "⑤ Stage 4 · 投递与总耗时"),
    node("span", `总计 ${trace.elapsed_ms ?? del.total_elapsed_ms ?? 0} ms`, "num")
  );
  delBox.append(delHead);
  const infoParts = [
    `最终状态: ${del.outcome || trace.outcome}`,
    del.reason && `原因: ${del.reason}`,
    del.sent_mids?.length && `回执 ID: ${del.sent_mids.join(", ")}`,
    del.error && `错误: ${del.error}`,
  ].filter(Boolean);
  delBox.append(node("div", infoParts.join(" · "), "stage-kv"));
  wrap.append(delBox);

  return wrap;
}

export function renderTraceCard(trace, { loadDetail, autoOpen = false } = {}) {
  const details = node("details", null, "trace-card");
  details.dataset.traceId = trace.trace_id;
  const summary = node("summary");
  const head = node("div", null, "trace-head");
  const [outLabel, outTone] = outcomeBadges[trace.outcome] || [trace.outcome, ""];
  const modeLbl = modeLabels[trace.mode] || trace.mode;
  const preview = trace.final_bubbles?.length
    ? trace.final_bubbles.join(" / ")
    : (trace.sticker_id ? `[表情包 ${trace.sticker_id}]` : (trace.summary_meta?.reply_intent || "保持静默"));

  head.append(
    node("time", timeShort(trace.started_at || Date.now() / 1000)),
    node("span", outLabel, "tag " + outTone),
    node("span", modeLbl + (trace.direct ? " · 直连" : " · 主动"), "tag"),
    node("span", `${trace.chat_name || trace.chat_key} · ${trace.trigger_speaker || "群友"}: ${(trace.trigger_text || "").slice(0, 32)} → ${preview.slice(0, 44)}`, "trace-title"),
    node("small", `${trace.elapsed_ms || 0} ms`, "num")
  );
  summary.append(head);
  details.append(summary);

  const bodyHolder = node("div");
  details.append(bodyHolder);

  const populate = async () => {
    if (bodyHolder.childElementCount) return;
    if (trace.stages) {
      bodyHolder.append(renderTraceStages(trace));
      return;
    }
    if (!loadDetail) return;
    bodyHolder.append(node("small", "正在加载完整决策阶段…"));
    try {
      const full = await loadDetail(trace.trace_id);
      bodyHolder.replaceChildren(renderTraceStages(full));
    } catch (err) {
      bodyHolder.replaceChildren(node("small", "加载失败：" + err.message));
    }
  };

  details.addEventListener("toggle", () => {
    if (details.open) populate();
  });
  if (autoOpen) {
    details.open = true;
    populate();
  }
  return details;
}
