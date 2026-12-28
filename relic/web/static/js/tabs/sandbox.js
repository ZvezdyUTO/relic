import { botApi, current } from "../api.js";
import { $, first, node, onSubmit, toast } from "../dom.js";
import { renderGraph } from "../graph.js";
import { selectionInfo } from "../policy.js";
import { thumbnail } from "./stickers.js";

export function chatHint(s) {
  if (!$("useModel")) return;
  const external = $("useModel").checked;
  const ai = s.saved?.reply_mode === "ai";
  const tools = $("simAllowTools");
  const canUseTools = ai && !!s.saved.allow_harness_tools;
  if (tools) {
    tools.closest("label").hidden = !canUseTools;
    tools.disabled = !external || !!s.sending;
    if (!canUseTools || !external) tools.checked = false;
  }
  $("send").disabled = !!s.sending || (ai && !external);
  if (ai && !external) {
    $("chatHint").textContent = "AI 直回需要接入 Harness 或大模型。请勾选「调用大模型」再试聊。";
    return;
  }
  const toolHint = !canUseTools ? "" : tools?.checked
    ? "本轮允许调用真实工具，可能修改文件或访问外部服务。"
    : "试聊默认不执行真实工具，如需测试工具请勾选本轮允许调用工具。";
  const method = ai
    ? "AI 直回会根据人设和对话上下文生成回复。" + toolHint
    : external ? "模型将直接阅读全量去重语料给出 3 个候选，经编号+原文双重核对、按群避重与 6:3:1 加权抽签产出回复。"
      : "当前仅使用离线本地匹配与随机原句兜底。";
  $("chatHint").textContent = (s.dirty ? "有未保存的更改，试聊使用上次保存的设置。" : "试聊不会外发至真实会话。") +
    ($("recordTrace").checked ? " 本轮决策将保存至本地。" : " 不保存本轮决策。") + " " + method;
}

function clearChat(s) {
  s.turn++;
  s.history = [];
  s.sending = false;
  if ($("simAllowTools")) $("simAllowTools").checked = false;
  chatHint(s);
  $("quotedBy").value = $("quotedText").value = $("message").value = "";
  $("quote").open = false;
  const empty = node("div", null, "empty");
  empty.append(node("strong", "在这里试试 " + s.bot.name + " 的反应"), node("span", "发送一条消息，查看模拟回复。"));
  $("chat").replaceChildren(empty);
}

function messageRow(s, mine) {
  const row = node("div", null, "message" + (mine ? " me" : ""));
  const body = node("div", null, "body");
  row.append(node("span", mine ? "我" : first(s.bot.name), "avatar"), body);
  $("chat").append(row);
  return body;
}

function appendDecision(reply, result) {
  const { trace, action, tier } = result;
  const info = selectionInfo(trace, { tier, ...action?.meta });
  const summary = [
    trace.elapsed_ms != null && `试聊耗时 ${trace.elapsed_ms} ms`,
    info.model, info.tier, info.rank, info.strategy,
  ].filter(Boolean).join(" · ");
  if (summary) reply.append(node("small", summary));

  const details = node("details", null, "sandbox-trace");
  details.append(node("summary", "查看本轮决策图"));
  details.addEventListener("toggle", () => {
    if (!details.open) return;
    if (!details.querySelector("decision-graph")) details.append(renderGraph(trace));
    const chat = $("chat");
    chat.scrollTop += details.getBoundingClientRect().top - chat.getBoundingClientRect().top - 8;
  });
  reply.append(details);
}

async function simulate(s) {
  const text = $("message").value.trim();
  if (!text || $("send").disabled) return;
  const quote = $("quote").open && $("quotedText").value.trim()
    ? [$("quotedBy").value.trim() || "群友", $("quotedText").value.trim()] : null;
  const tools = $("simAllowTools");
  const body = {
    message: text,
    expected_rev: s.rev,
    allow_tools: Boolean(tools && !tools.closest("label").hidden && tools.checked),
    direct: $("direct").checked,
    record_trace: $("recordTrace").checked,
    use_model: $("useModel").checked,
    history: s.history.slice(-24),
    quoted_message: quote,
  };
  const turn = ++s.turn;
  const valid = () => current(s) && turn === s.turn;
  s.sending = true;
  chatHint(s);
  const chat = $("chat");
  chat.querySelector(".empty")?.remove();
  const bubble = node("div", null, "bubble");
  if (quote) bubble.append(node("blockquote", quote.join(" · ")));
  bubble.append(node("span", text));
  messageRow(s, true).append(bubble);
  const reply = messageRow(s, false);
  const startedAt = Date.now();
  const baseLabel = s.saved.reply_mode === "ai" ? "正在由 AI 生成回复…"
    : body.use_model ? "正在从全量语料中选句并核对…" : "正在本地选择原话…";
  const statusEl = node("small", `${baseLabel} (0.0s)`);
  reply.append(statusEl);
  const simTimer = setInterval(() => {
    if (!valid() || !statusEl.isConnected) {
      clearInterval(simTimer);
      return;
    }
    const sec = ((Date.now() - startedAt) / 1000).toFixed(1);
    statusEl.textContent = `${baseLabel} (${sec}s)`;
  }, 200);
  $("message").value = $("quotedText").value = "";
  chat.scrollTop = chat.scrollHeight;

  try {
    const result = await botApi(s, "/simulate", body);
    clearInterval(simTimer);
    if (!valid()) return;
    reply.replaceChildren();
    const act = result.action || {};
    const items = Array.isArray(act.items) && act.items.length ? act.items : null;
    const lines = act.bubbles || [];
    const historyLines = [];
    if (items) {
      for (const it of items) {
        if (it.type === "sticker" && it.id) {
          const label = s.saved.stickers.find((a) => a.id === it.id)?.text || "表情包";
          reply.append(thumbnail(s, it.id, label), node("small", label));
          historyLines.push(`[表情包：${label}]`);
        } else if (it.text) {
          reply.append(node("div", it.text, "bubble"));
          historyLines.push(it.text);
        }
      }
    } else if (act.action === "sticker" && act.id) {
      const label = s.saved.stickers.find((a) => a.id === act.id)?.text || "表情包";
      reply.append(thumbnail(s, act.id, label), node("small", label));
      historyLines.push(`[表情包：${label}]`);
    } else if (lines.length) {
      for (const line of lines) {
        reply.append(node("div", line, "bubble"));
        historyLines.push(line);
      }
    } else {
      reply.append(node("small", "本次保持沉默"));
    }
    if (result.trace) appendDecision(reply, result);
    s.history.push(["本人", text], ...historyLines.map((line) => ["机器人", line]));
    s.history = s.history.slice(-24);
  } catch (e) {
    if (!valid()) return;
    const message = e.status === 409 ? "角色设置已变更，请刷新页面或同步最新设置后再试聊。" : e.message;
    reply.replaceChildren(node("p", message, "notice err"));
    if (!$("message").value) $("message").value = text;
    if (quote && !$("quotedText").value) $("quotedText").value = quote[1];
  } finally {
    clearInterval(simTimer);
    if (valid()) {
      s.sending = false;
      if (tools) tools.checked = false;
      chatHint(s);
      chat.scrollTop = chat.scrollHeight;
    }
  }
}

export function initChat(s) {
  clearChat(s);
  $("clearChat").onclick = () => clearChat(s);
  $("recordTrace").onchange = () => chatHint(s);
  if ($("simAllowTools")) $("simAllowTools").onchange = () => chatHint(s);
  $("useModel").onchange = () => {
    if (s.history.length || s.sending) {
      clearChat(s);
      toast("已切换试聊方式，之前的上下文已清空");
    } else chatHint(s);
  };
  onSubmit("chatForm", () => simulate(s));
}
