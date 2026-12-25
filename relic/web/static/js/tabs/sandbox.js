import { botApi, current } from "../api.js";
import { $, first, node, onSubmit, toast } from "../dom.js";
import { renderTraceStages } from "../trace_view.js";
import { thumbnail } from "./stickers.js";

export function chatHint(s) {
  if (!$("useModel")) return;
  const external = $("useModel").checked;
  $("chatHint").textContent = (s.dirty ? "有未保存的更改，试聊使用上次保存的设置。" : "试聊不会外发至真实会话，但会记录完整沙盒 Trace。") +
    (external ? " 模型将完整执行 Stage 1 规划 → Stage 2 五路召回 → Stage 3 选句与审稿。" : " 当前仅使用离线本地检索。");
}

function clearChat(s) {
  s.turn++;
  s.history = [];
  s.sending = $("send").disabled = false;
  $("quotedBy").value = $("quotedText").value = $("message").value = "";
  $("quote").open = false;
  const empty = node("div", null, "empty");
  empty.append(node("strong", "在这里试试 " + s.bot.name + " 的反应"), node("span", "发送一条消息，实时查看纯原话回复与四阶段完整决策 Trace。"));
  $("chat").replaceChildren(empty);
}

function messageRow(s, mine) {
  const row = node("div", null, "message" + (mine ? " me" : ""));
  const body = node("div", null, "body");
  row.append(node("span", mine ? "我" : first(s.bot.name), "avatar"), body);
  $("chat").append(row);
  return body;
}

async function simulate(s) {
  const text = $("message").value.trim();
  if (!text || s.sending) return;
  const quote = $("quote").open && $("quotedText").value.trim()
    ? [$("quotedBy").value.trim() || "群友", $("quotedText").value.trim()] : null;
  const body = {
    message: text,
    direct: $("direct").checked,
    use_model: $("useModel").checked,
    history: s.history.slice(-24),
    quoted_message: quote,
  };
  const turn = ++s.turn;
  const valid = () => current(s) && turn === s.turn;
  s.sending = $("send").disabled = true;
  const chat = $("chat");
  chat.querySelector(".empty")?.remove();
  const bubble = node("div", null, "bubble");
  if (quote) bubble.append(node("blockquote", quote.join(" · ")));
  bubble.append(node("span", text));
  messageRow(s, true).append(bubble);
  const reply = messageRow(s, false);
  reply.append(node("small", "正在执行规划与检索…"));
  $("message").value = $("quotedText").value = "";
  chat.scrollTop = chat.scrollHeight;

  try {
    const result = await botApi(s, "/simulate", body);
    if (!valid()) return;
    reply.replaceChildren();
    const act = result.action || {};
    const lines = act.bubbles || [];
    if (act.action === "sticker" && act.id) {
      const label = s.saved.stickers.find((a) => a.id === act.id)?.text || "表情包";
      reply.append(thumbnail(s, act.id, label), node("small", label));
    } else if (lines.length) {
      for (const line of lines) reply.append(node("div", line, "bubble"));
    } else {
      reply.append(node("small", "本次保持沉默"));
    }
    if (result.trace) {
      const det = node("details", null, "diag");
      det.open = true;
      det.append(node("summary", `查看本轮完整决策 Trace · ${result.trace.elapsed_ms || 0} ms`), renderTraceStages(result.trace));
      reply.append(det);
    }
    s.history.push(["本人", text], ...lines.map((line) => ["机器人", line]));
    s.history = s.history.slice(-24);
  } catch (e) {
    if (!valid()) return;
    reply.replaceChildren(node("p", e.message, "notice err"));
    if (!$("message").value) $("message").value = text;
    if (quote && !$("quotedText").value) $("quotedText").value = quote[1];
  } finally {
    if (valid()) {
      s.sending = $("send").disabled = false;
      chat.scrollTop = chat.scrollHeight;
    }
  }
}

export function initChat(s) {
  clearChat(s);
  $("clearChat").onclick = () => clearChat(s);
  $("useModel").onchange = () => {
    if (s.history.length || s.sending) {
      clearChat(s);
      toast("已切换试聊方式，之前的上下文已清空");
    }
    chatHint(s);
  };
  onSubmit("chatForm", () => simulate(s));
  chatHint(s);
}
