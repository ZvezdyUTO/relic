import { node } from "./dom.js";

const reasons = new Map(Object.entries({
  proactive_burst_limit: "短时间内主动回复次数已达上限",
  proactive_cooldown: "距离上次主动插话的间隔不足",
  entered_quiet_hours: "当前不在主动插话时段内",
  already_answered: "已回复过这条消息",
  proactive_quota_or_quiet_hours: "未满足主动插话的时段、间隔或次数限制",
  direct_prob_skip: "未命中被 @ 回复概率",
  hourly_chat_turns: "本群回复轮数已达上限",
  hourly_proactive_turns: "本群主动插话已达上限",
  hourly_global_turns: "角色总回复轮数已达上限",
  hourly_chat_bubbles: "本群消息条数已达上限",
  bot_peer_blocked: "触发者为已标注机器人账号，已禁止回复",
  bot_peer_hourly_limit: "本群近 1 小时回复机器人账号已达上限",
  bot_peer_cooldown: "机器人防互刷冷却中",
  mention_suppress_interval: "高频 @ 延长了主动间隔",
  mention_suppress_prob: "高频 @ 降低了主动通过率",
  select_unavailable: "选句阶段失败（降级静默）",
  model_silent: "模型主动选择静默",
  ai_direct: "AI 直回",
  tool: "调用工具",
  critic_reject: "历史审核未通过",
  observe_dry_run: "观察试跑，未实际发送",
  sandbox_simulate: "沙盒试聊，未实际发送",
  invalid_tool_call: "模型返回的工具调用不合法",
  no_tool_call: "模型直接输出了文本，未调用工具",
  multiple_tool_calls: "模型返回了多个工具调用",
  unknown_tool: "模型调用了未知工具",
  invalid_tool_args: "工具参数 JSON 或字段不合法",
  invalid_reply_ids: "选中的原话编号数量或内容不合法",
  duplicate_or_empty_lines: "选中的原话重复或为空",
  cooling_hit: "选中的原话命中冷却期",
  invalid_sticker_id: "表情包 ID 无效",
  reply_not_allowed: "当前轮不允许回复",
  api_error: "模型接口调用异常",
  no_valid_candidates: "模型输出未通过编号+原文双重核对",
  empty_response: "模型返回为空",
  tool_call_rejected: "模型试图调用工具，已作废",
  tool_turn_interrupted: "工具调用后中断（未自动重放）",
  thinking_leak_rejected: "模型思考标签未闭合，已拦截",
  quota_exhausted: "模型额度用尽，已熔断跳过",
  quota_skipped: "处于额度熔断窗口，已跳过",
  all_avoided: "全部候选命中本群避重",
  model_unavailable: "全部模型降级链路均无可用候选",
  primary: "第 1 层 · 常规请求",
  fast: "第 2 层 · 快速请求",
  backup: "第 3 层 · 备用模型",
  relay: "第 4 层 · 中继接口",
  local_match: "第 5 层 · 本地匹配",
  random_original: "第 6 层 · 随机原话",
  silent: "静默",
  local: "本地",
  model: "模型",
  unavailable: "不可用",
  ok: "成功",
  error: "调用失败",
  context_shrunk_retry: "缩减语料后重试",
  explicit_silent: "模型选择静默",
  weighted_draw: "6:3:1 名次加权抽签",
  prefix_rescue: "保留未重复的前缀后抽签",
  empty: "无候选",
  chosen: "已选中",
  valid: "可用",
  filtered: "已过滤",
  prefix_rescued: "保留前缀",
  id_match: "编号匹配",
  text_recovery: "按原文找回",
  label_recovery: "按标签找回",
  pass: "通过", allowed: "通过",
}));
export const reasonLabel = code => reasons.get(code) || code;
export const turnReplyMode = trace => trace?.reply_mode || trace?.stages?.catalog?.mode;

export function isDirectAI(trace) {
  const mode = turnReplyMode(trace);
  if (mode) return mode === "ai";
  const select = trace?.stages?.select;
  return select?.source === "ai_direct" ||
    select?.verification?.mode === "ai_direct" || (typeof select?.tool === "string" && select.tool.startsWith("ai_direct:"));
}

export function selectionInfo(trace, meta = {}) {
  const select = trace.stages?.select || {};
  const tier = select.tier || meta.tier || select.via;
  const model = select.model || trace.model;
  const local = tier === "local_match" || tier === "random_original" || select.via === "local";
  const rank = select.chosen_rank || select.avoidance?.chosen_rank || meta.chosen_rank;
  return {
    tier: reasonLabel(tier),
    model: model && `${local ? "降级前模型" : "模型"} ${model}`,
    chosenRank: rank,
    rank: rank > 0 ? `选中第 ${rank} 名` : "",
    strategy: reasonLabel(select.avoidance?.strategy || select.draw_strategy || meta.draw_strategy),
  };
}

export function selectionFailure(detail) {
  if (detail?.reason === "select_unavailable" || detail?.via === "unavailable" || detail?.error) {
    return reasonLabel(detail.error_detail?.reason || detail.error || "select_unavailable");
  }
}

const pct = value => value == null ? null : Number((value * 100).toFixed(2)) + "%";
const usage = (used, limit) => (used ?? 0) + " / " + (limit === 0 ? "不限" : limit ?? "—");

function suppressionText(info) {
  if (!info) return "";
  const count = `近 ${info.window_min} 分钟被 @ ${info.mentions} 次（阈值 ${info.threshold}）`;
  if (!info.effective_interval) return count + " · 主动插话已关闭";
  return count + (info.active
    ? ` · 间隔 ×${info.multiplier}，当前 ${info.effective_interval} 秒 · 通过率 ${pct(info.proactive_pass_prob)}`
    : ` · 未抑频 · 间隔 ${info.effective_interval} 秒`);
}

export function policyStage(p) {
  const u = p.hourly_usage;
  const range = Array.isArray(p.bubble_range) ? p.bubble_range.join("–") : "";
  const [lo, hi] = Array.isArray(p.bubble_delay_range) ? p.bubble_delay_range : [];
  return {
    title: "回复策略", data: p,
    subtitle: [range && range + " 条", p.direct_reply_prob != null && "被 @ 回复 " + pct(p.direct_reply_prob)].filter(Boolean).join(" · "),
    fields: {
      判定: reasonLabel(p.decision),
      连发条数: range,
      连发句间间隔: lo == null || hi == null ? null : lo === hi ? `${lo} 秒` : `${lo}–${hi} 秒`,
      "被 @ 回复概率": pct(p.direct_reply_prob),
      "被 @ 抽样值": pct(p.direct_prob_roll),
      "被 @ 豁免限流": p.hourly_direct_exempt == null ? null : p.hourly_direct_exempt ? "是" : "否",
      "决策前一小时用量": u?.global_turns == null ? null :
        `角色 ${u.global_turns} 轮 · 本群 ${u.chat_turns} 轮 · 主动 ${u.chat_proactive_turns} 轮 · 消息 ${u.chat_bubbles} 条`,
      动态抑频: suppressionText(p.mention_suppression),
      主动抽样值: pct(p.proactive_suppress_roll),
    },
  };
}

export function paintPolicyStatus(s, status) {
  const panel = document.getElementById("policyStatus");
  panel.hidden = !status;
  if (!status) return;
  const chats = Object.entries(status.by_chat || {});
  const suppressed = chats.filter(([, c]) => c.suppression?.active).length;
  const total = status.global_turns, limit = status.hourly_global_turns;
  const globalTag = node("span", "角色回复 " + usage(total, limit) + " 轮", "tag " + (limit && total >= limit ? "warn" : ""));
  const summary = panel.querySelector("summary");
  summary.replaceChildren(node("strong", "近 1 小时用量"), globalTag,
    node("span", `${chats.length} 个会话 · ${suppressed} 个抑频中`, "tag " + (suppressed ? "warn" : "")));
  const list = panel.querySelector(".policy-rooms");
  list.replaceChildren();
  if (!chats.length) list.append(node("small", "暂无会话用量"));
  chats.sort(([,a],[,b]) => Number(b.suppression?.active) - Number(a.suppression?.active) || b.chat_turns - a.chat_turns);
  for (const [id, c] of chats) {
    const limits = c.limits || {};
    const room = node("div", null, "policy-room");
    const heading = node("div", null, "actions");
    const name = s.rooms.get(id);
    heading.append(node("strong", name && name !== id ? name + " · " + id : id));
    if (c.suppression?.active) heading.append(node("span", "抑频中", "tag warn"));
    if (limits.hourly_direct_exempt) heading.append(node("span", "被 @ 豁免限流", "tag"));
    room.append(heading);
    const values = node("div", null, "actions");
    for (const [key, label] of [["chat_turns","回复轮数"], ["proactive_turns","主动轮数"], ["chat_bubbles","消息条数"]]) {
      const used = key === "proactive_turns" ? c.chat_proactive_turns : c[key];
      const max = limits["hourly_" + key];
      values.append(node("span", label + " " + usage(used, max), "tag " + (max && used >= max ? "warn" : "")));
    }
    room.append(values, node("small", suppressionText(c.suppression)));
    list.append(room);
  }
}
