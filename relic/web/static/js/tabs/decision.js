import { button, format, icon, node, timeShort } from "../dom.js";
import { batchInfo } from "../graph.js";
import { decisionNodes } from "../decision-nodes.js";
import { isDirectAI } from "../policy.js";
import { messageImages } from "./messageMedia.js";

function arrow(path) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "i");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const line = document.createElementNS(svg.namespaceURI, "path");
  line.setAttribute("d", path);
  svg.append(line);
  return svg;
}

// Each connector occupies only the gap between rows. Equal columns keep the ports
// aligned at any panel width, without measuring the DOM on every stream update.
function wire(from, to) {
  const gap = node("div", null, "dg-wire");
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("viewBox", "0 0 100 32");
  svg.setAttribute("preserveAspectRatio", "none");
  const ports = n => n > 2 ? [50] : Array.from({ length: n }, (_, i) => (i + 0.5) * 100 / n);
  const top = ports(from), bottom = ports(to);
  const line = document.createElementNS(svg.namespaceURI, "path");
  const d = top.map(x => "M" + x + " 0 V14");
  d.push("M" + Math.min(...top, ...bottom) + " 14 H" + Math.max(...top, ...bottom));
  for (const x of bottom) d.push("M" + x + " 14 V29 m-1.25 -4 1.25 4 1.25 -4");
  line.setAttribute("d", d.join(" "));
  line.setAttribute("vector-effect", "non-scaling-stroke");
  svg.append(line);
  gap.append(svg);
  return gap;
}

function section(title, tag) {
  const h = node("h4", title, "dg-section");
  if (tag) h.append(node("span", tag));
  return h;
}

function fieldList(fields) {
  const list = node("dl", null, "dg-fields");
  for (const [key, value] of Object.entries(fields || {})) {
    if (value == null || value === "" || value?.length === 0) continue;
    const row = node("div");
    const text = Array.isArray(value) ? value.join("\n") : typeof value === "number" ? format(value) : value;
    row.append(node("dt", key), node("dd", text));
    list.append(row);
  }
  return list;
}

function messages(pane, session, trace, onMessage) {
  const batch = trace.stages.batch;
  const { messages, preview } = batchInfo(batch);
  const list = node("div", null, "dg-inbox");
  const trigger = trace.trigger_mid || trace.message_id;
  const images = messageImages(session, trace, trace.trigger_text || messages.at(-1) || "");
  for (let i = messages.length - 1; i >= 0; i--) {
    const mid = batch.message_ids?.[i];
    const event = mid && session.events?.find(e => e.kind === "received" && e.chat_key === trace.chat_key && e.message_id === mid);
    const text = String(messages[i]), split = text.indexOf(": ");
    const row = mid && onMessage ? button(null, () => onMessage(mid), "dg-msg") : node("div", null, "dg-msg");
    const body = node("span");
    body.append(node("strong", event?.sender_name || (split >= 0 ? text.slice(0, split) : "消息")));
    if (event?.created_at) body.append(node("time", timeShort(event.created_at)));
    body.append(node("span", split >= 0 ? text.slice(split + 2) : text));
    row.append(body);
    if (row.type === "button") {
      row.title = "查看这条消息的入队记录";
      row.append(arrow("M9 6l6 6-6 6"));
    }
    list.append(row);
    if (images && mid && trigger === mid) list.append(images);
  }
  if (messages.length) pane.append(section("本包消息", [preview, "最新在前"].filter(Boolean).join(" · ")), list);
  else if (trace.trigger_text) pane.append(node("p", trace.trigger_text));
  if (images && !list.contains(images)) pane.append(images);
}

function evidence(pane, step, options) {
  const { session, trace, onMessage, origin, log } = options;
  if (step.error || step.note) pane.append(node("p", step.error || step.note, "dg-note" + (step.error || step.id === "batch" || step.id === "verify" ? " warn" : "")));
  if (step.stats?.length) {
    const stats = node("div", null, "dg-stats");
    for (const [label, value] of step.stats) {
      const cell = node("div");
      cell.append(node("strong", value), node("span", label));
      stats.append(cell);
    }
    pane.append(stats);
  }
  if (step.id === "batch") messages(pane, session, trace, onMessage);
  if (step.id === "context") pane.append(origin(session, trace));
  if (step.replies?.length) {
    const heading = section(step.preview ? "试跑预览" : "实际回复", step.replies.length + " 条");
    if (!isDirectAI(trace) && session.saved?.reply_mode !== "ai") {
      heading.append(button("查看语料", () => {
        document.querySelector('[data-tab="memory"]').click();
        document.getElementById("corpusCard")?.scrollIntoView({ block: "center" });
      }, "bare dg-corpus"));
    }
    pane.append(heading);
    for (const { text, id, receipt } of step.replies) {
      const card = node("div", null, "dg-reply");
      const meta = [step.preview ? "未发送" : "已发送", id && "#" + id, receipt && "回执 " + receipt].filter(Boolean);
      card.append(node("p", text), node("small", meta.join(" · ")));
      pane.append(card);
    }
  }
  for (const group of step.sections || []) {
    const fields = fieldList(group.fields);
    if (!fields.childElementCount) continue;
    if (group.title) pane.append(section(group.title, group.tag));
    pane.append(fields);
  }
  if (step.candidates?.length) {
    pane.append(section("候选预览", "共 " + format(step.candidates.length) + " 个"));
    for (const c of step.candidates) {
      const item = node("div", null, "dg-candidate" + (c.chosen ? " chosen" : ""));
      item.append(node("b", c.label));
      if (c.trigger) item.append(node("small", c.trigger));
      item.append(node("p", c.reply));
      pane.append(item);
    }
  }
  if (step.points?.length) {
    const rows = log(step.points, step.active);
    if (rows.childElementCount) pane.append(section("执行明细", "相对开始时间"), rows);
  }
}

function rawSection(title, data, raw, state) {
  const fold = node("details", null, "pp-source dg-source");
  fold.append(node("summary", title));
  // Trace payloads may contain hundreds of samples. Only format expanded data.
  function fill() {
    if (fold.childElementCount === 1) fold.append(raw(data));
  }
  if (state.open.has(title)) {
    fold.open = true;
    fill();
  }
  fold.ontoggle = () => {
    if (!fold.isConnected) return;
    if (fold.open) {
      const restoring = state.open.has(title);
      fill();
      state.open.add(title);
      if (!restoring) fold.scrollIntoView({ block: "nearest" });
    } else state.open.delete(title);
  };
  return fold;
}

function nav(label, d, action, disabled) {
  const el = button(null, action, "dg-nav");
  el.title = label;
  el.setAttribute("aria-label", label);
  el.append(arrow(d));
  el.disabled = disabled;
  return el;
}

export function renderDecision(options) {
  const { session, trace, eventKind, head, foot, raw, tick } = options;
  const layers = decisionNodes(trace).filter(row => row.length);
  const all = layers.flat();
  const root = node("section", null, "dg progress-pane");
  const batch = trace.stages.batch;
  root.classList.toggle("dg-batch", !!batch);
  const content = node("div", null, "dg-body");
  const path = node("div", null, "dg-path");
  path.classList.toggle("long", layers.length > 6);
  const pane = node("section", null, "dg-pane");
  pane.id = "decisionDetails";
  pane.setAttribute("aria-label", "节点详情");
  content.append(path, pane);
  root.append(head, content);
  if (foot) root.append(foot);
  const key = trace.trace_id || trace.id;
  if (!key || session.decisionView?.key !== key) {
    session.decisionView = { key, open: new Set(), top: 0, graphTop: 0 };
  }
  const state = session.decisionView;
  // The same trace can be opened from its batch or from its final reply.
  // Keep explicit choices through SSE updates, but focus the requested event on a switch.
  if (eventKind && state.eventKind && state.eventKind !== eventKind) {
    state.selected = null;
    state.reading = false;
    state.open.clear();
    state.top = state.graphTop = 0;
  }
  if (eventKind) state.eventKind = eventKind;
  root.classList.toggle("dg-reading", !!state.reading);
  const buttons = new Map(), wires = new Map();
  const digits = value => String(value).padStart(2, "0");

  function inspect(step, navigate = false) {
    const i = all.indexOf(step);
    if (navigate) {
      state.selected = step.id;
      state.open.clear();
      state.top = 0;
      state.reading = true;
      root.classList.add("dg-reading");
    }
    for (const [item, b] of buttons) b.setAttribute("aria-pressed", String(item === step));
    for (const [layer, gap] of wires) gap.classList.toggle("active", layer.includes(step));
    const back = button("返回决策图", () => {
      state.reading = false;
      root.classList.remove("dg-reading");
      path.scrollTop = state.graphTop;
      buttons.get(step).focus({ preventScroll: true });
      buttons.get(step).scrollIntoView({ block: "nearest" });
    }, "dg-back");
    back.prepend(arrow("M20 12H4m6-6-6 6 6 6"));
    const controls = node("div", null, "dg-inspect");
    controls.append(node("span", "节点详情"), node("b", digits(i + 1) + " / " + digits(all.length)),
      nav("上一个节点", "M6 15l6-6 6 6", () => inspect(all[i - 1], true), !i),
      nav("下一个节点", "M6 9l6 6 6-6", () => inspect(all[i + 1], true), i === all.length - 1));
    const title = node("h3", step.title, "dg-h3");
    title.setAttribute("aria-live", "polite");
    pane.replaceChildren(back, controls, title);
    evidence(pane, step, options);
    if (step.data) pane.append(rawSection("节点原始数据", step.data, raw, state));
    pane.append(rawSection("完整追踪记录", trace, raw, state));
    tick(root);
    if (navigate) {
      pane.scrollTop = 0;
      if (!path.offsetWidth) {
        back.focus({ preventScroll: true });
        root.parentElement.scrollTop = 0;
        if (matchMedia("(max-width:760px)").matches) root.parentElement.scrollIntoView({ block: "start" });
      } else buttons.get(step).scrollIntoView({ block: "nearest" });
    }
  }

  for (const [index, layer] of layers.entries()) {
    if (index) {
      const gap = wire(layers[index - 1].length, layer.length);
      wires.set(layer, gap);
      path.append(gap);
    }
    const row = node("div", null, "dg-layer" + (layer.length > 2 ? " dg-parallel" : layer.length === 2 ? " dg-pair" : ""));
    for (const step of layer) {
      const b = button(null, () => inspect(step, true), "dg-node");
      b.dataset.step = step.id;
      b.classList.toggle("warn", !!step.error);
      b.classList.toggle("active", !!step.active);
      b.setAttribute("aria-controls", pane.id);
      const line = node("span", null, "dg-title");
      line.append(icon(step.icon || "pulse"), node("strong", step.title));
      if (step.badge) line.append(node("b", step.badge));
      b.append(line);
      if (step.summary) b.append(node("span", step.summary, "dg-sub"));
      if (step.extra) b.append(node("span", step.extra, "dg-minor"));
      b.title = [step.title, step.badge, step.summary, step.extra].filter(Boolean).join(" · ");
      b.onkeydown = e => {
        const i = all.indexOf(step);
        const j = { ArrowUp: i - 1, ArrowLeft: i - 1, ArrowRight: i + 1, ArrowDown: i + 1, Home: 0, End: all.length - 1 }[e.key];
        if (!all[j]) return;
        e.preventDefault();
        inspect(all[j], true);
        if (path.offsetWidth) buttons.get(all[j]).focus();
      };
      buttons.set(step, b);
      row.append(b);
    }
    path.append(row);
  }
  const byId = id => all.find(n => n.id === id);
  const initial = byId(state.selected) || all.find(n => n.active) || ((batch?.skipped || eventKind === "batch") && byId("batch")) ||
    (["sent", "dry_run", "skipped"].includes(trace.outcome) && byId("delivery")) ||
    all.find(n => n.error) || byId("verify") || byId("select") || byId("gate") || byId("batch") || all.at(-1);
  if (initial) inspect(initial);
  // A live worker is repainted on new progress. Preserve the reader's position
  // and any explicitly selected node, otherwise follow the current stage.
  pane.onscroll = () => { if (pane.isConnected) state.top = pane.scrollTop; };
  path.onscroll = () => { if (path.isConnected && path.offsetWidth) state.graphTop = path.scrollTop; };
  requestAnimationFrame(() => {
    if (!root.isConnected) return;
    pane.scrollTop = state.top;
    path.scrollTop = state.graphTop;
    if (initial && !state.selected && path.offsetWidth) {
      const bottom = buttons.get(initial).getBoundingClientRect().bottom;
      path.scrollTop += Math.max(0, bottom - path.getBoundingClientRect().bottom + 10);
    }
  });
  return root;
}
