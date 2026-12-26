import { button, icon, node } from "./dom.js";

let pending = false;
export async function confirmAction(message, {
  title = "确认操作", confirmLabel = "确认", cancelLabel = "取消", signal, content,
} = {}) {
  if (pending || signal?.aborted) return false;
  const dialog = node("dialog", null, "action-dialog");
  const opener = document.activeElement;
  const heading = node("div", null, "action-head");
  const body = node("div", null, "action-body");
  const actions = node("div", null, "action-actions");
  const close = button(null, () => dialog.close(), "bare");
  close.setAttribute("aria-label", "关闭");
  close.append(icon("x"));
  heading.append(node("h2", title), close);
  if (content) body.append(content);
  if (message) {
    const text = node("p", message);
    text.id = "actionMessage";
    body.append(text);
    dialog.setAttribute("aria-describedby", text.id);
  }
  dialog.setAttribute("aria-label", title);
  const cancel = button(cancelLabel, () => dialog.close());
  cancel.autofocus = true;
  actions.append(cancel, button(confirmLabel, () => dialog.close("accept"), "primary"));
  dialog.append(heading, body, actions);
  document.body.append(dialog);
  const abort = () => dialog.close();
  pending = true;
  try {
    const closed = new Promise(resolve => { dialog.onclose = resolve; });
    signal?.addEventListener("abort", abort, { once: true });
    dialog.showModal();
    await closed;
    return dialog.returnValue === "accept" && !signal?.aborted;
  } finally {
    signal?.removeEventListener("abort", abort);
    dialog.remove();
    pending = false;
    // run() 在请求期间会把触发控件设为 inert，取消时等待该状态解除再补回焦点。
    if (opener?.isConnected && !signal?.aborted && document.activeElement === document.body) {
      requestAnimationFrame(() => {
        if (opener.isConnected && document.activeElement === document.body) opener.focus({ preventScroll: true });
      });
    }
  }
}

// 支持自定义原生选择器的浏览器由 CSS 绘制菜单，保留系统键盘、触摸与无障碍行为。
// 其余浏览器和可手输的模型名复用一个列表，原表单控件始终是值和事件的唯一来源。
export function initControls() {
  const native = CSS.supports("appearance", "base-select") && CSS.supports("selector(::picker(select))");
  let owner, list, active, options, observer, resize, prefix = "", typedAt = 0;
  function editable(el) {
    return el instanceof HTMLInputElement && (el.list || el.dataset.suggestions);
  }
  function source(el) {
    return el instanceof HTMLSelectElement ? el : document.getElementById(el.dataset.suggestions);
  }
  function canOpen(el) {
    return ((!native && el instanceof HTMLSelectElement && !el.multiple && el.size <= 1) ||
      (editable(el) && !el.readOnly)) && !el.matches(":disabled");
  }
  function prepare(el) {
    if (!editable(el) || !el.list) return;
    el.dataset.suggestions = el.list.id;
    el.removeAttribute("list");
    el.setAttribute("role", "combobox");
    el.setAttribute("aria-autocomplete", "list");
    el.setAttribute("aria-expanded", "false");
  }
  function close() {
    if (!owner) return;
    observer.disconnect();
    resize.disconnect();
    owner.removeAttribute("aria-controls");
    owner.removeAttribute("aria-activedescendant");
    owner.setAttribute("aria-expanded", "false");
    list.remove();
    owner = list = options = observer = resize = active = null;
    prefix = "";
  }
  function position() {
    if (!owner) return;
    if (!owner.isConnected || !owner.getClientRects().length || owner.matches(":disabled") || owner.closest("[inert]")) return close();
    const rect = owner.getBoundingClientRect(), view = window.visualViewport;
    const x = view?.offsetLeft || 0, y = view?.offsetTop || 0;
    const width = view?.width || innerWidth, height = view?.height || innerHeight;
    const above = rect.top - y, below = height + y - rect.bottom;
    const up = below < Math.min(300, list.scrollHeight + 20) && above > below;
    const w = Math.min(width - 24, Math.max(rect.width, 224));
    const left = Math.max(x + 10, Math.min(rect.left, width + x - w - 14));
    list.style.width = w + "px";
    list.style.maxHeight = Math.max(36, Math.min(340, (up ? above : below) - 18)) + "px";
    list.style.left = left + "px";
    list.style.top = (up ? rect.top - list.offsetHeight - 5 : rect.bottom + 5) + "px";
  }
  function highlight(i) {
    if (i < 0 || i >= options.length || options[i].matches(":disabled")) return;
    list.children[active]?.classList.remove("highlight");
    const row = list.children[i];
    active = i;
    row.classList.add("highlight");
    owner.setAttribute("aria-activedescendant", row.id);
    if (row.offsetTop < list.scrollTop) list.scrollTop = row.offsetTop;
    else if (row.offsetTop + row.offsetHeight > list.scrollTop + list.clientHeight) {
      list.scrollTop = row.offsetTop + row.offsetHeight - list.clientHeight;
    }
  }
  function commit(i) {
    const field = owner, option = options[i];
    if (!option || option.matches(":disabled")) return;
    close();
    if (!field.isConnected || !canOpen(field) || !source(field)?.contains(option)) return;
    if (editable(field)) {
      if (field.value === option.value) return;
      field.value = option.value;
    } else {
      if (field.selectedIndex === option.index) return;
      field.selectedIndex = option.index;
    }
    field.dispatchEvent(new Event("input", { bubbles: true }));
    field.dispatchEvent(new Event("change", { bubbles: true }));
  }
  function open(field, filter = false) {
    close();
    prepare(field);
    const data = source(field);
    if (!data) return;
    const query = filter ? field.value.toLowerCase() : "";
    options = [...data.options].filter(o => !o.hidden && !o.parentElement.hidden &&
      (!query || [o.value, o.label].some(v => v.toLowerCase().includes(query))));
    if (!options.length) return;
    owner = field;
    list = node("div", null, "control-options");
    list.id = "controlOptions";
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", field.getAttribute("aria-label") || field.labels?.[0]?.firstChild?.textContent?.trim() || "选项");
    owner.setAttribute("aria-expanded", "true");
    owner.setAttribute("aria-controls", list.id);
    const input = editable(field);
    const selected = options.findIndex(o => input ? o.value === field.value : o.selected);
    active = -1;
    options.forEach((o, i) => {
      const label = input && o.label && o.label !== o.value ? o.label + " · " + o.value : o.label || o.value;
      const row = node("div", label);
      row.id = "controlOption" + i;
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", i === selected);
      if (o.matches(":disabled")) row.setAttribute("aria-disabled", "true");
      row.onclick = () => commit(i);
      list.append(row);
    });
    list.onmousedown = e => e.preventDefault();
    if ("popover" in list) list.popover = "manual";
    (field.closest("dialog,[popover]") || document.body).append(list);
    list.showPopover?.();
    observer = new MutationObserver(close);
    observer.observe(data, { subtree: true, childList: true, attributes: true, attributeFilter: ["value", "disabled", "hidden", "label"] });
    resize = new ResizeObserver(position);
    resize.observe(owner);
    position();
    if (owner && !input) highlight(selected);
  }
  document.addEventListener("focusin", e => prepare(e.target));
  document.addEventListener("focusout", e => { if (owner === e.target) close(); });
  document.addEventListener("pointerdown", e => {
    if (owner && !list.contains(e.target) && owner !== e.target) close();
    prepare(e.target);
  }, true);
  document.addEventListener("mousedown", e => {
    if (e.button === 0 && canOpen(e.target) && !editable(e.target)) {
      e.preventDefault();
      e.target.focus({ preventScroll: true });
    }
  }, true);
  document.addEventListener("click", e => {
    if (!canOpen(e.target)) return;
    if (!editable(e.target)) e.preventDefault();
    if (owner === e.target) return close();
    open(e.target);
  });
  document.addEventListener("input", e => {
    if (e.isTrusted && !e.isComposing && editable(e.target) && canOpen(e.target)) open(e.target, true);
  });
  document.addEventListener("keydown", e => {
    const field = e.target;
    if (!canOpen(field) || e.isComposing || e.ctrlKey || e.metaKey) return;
    const input = editable(field);
    const key = e.key;
    if (key === "Tab") return close();
    if (input && !["ArrowDown", "ArrowUp", "Escape", "Enter"].includes(key)) return;
    if (input && key === "Enter" && (!owner || active < 0)) return close();
    if (key.length !== 1 && !["Enter", "ArrowDown", "ArrowUp", "Escape", "Home", "End", "PageUp", "PageDown", "F4"].includes(key)) return;
    if (!owner && key === "Escape") return;
    e.preventDefault();
    e.stopPropagation();
    if (key === "Escape" || (owner && key === "F4")) return close();
    if (!owner) {
      open(field);
      if (!owner || ["Enter", " ", "F4"].includes(key) || e.altKey) return;
    }
    if (key === "Enter" || key === " ") return active < 0 ? close() : commit(active);
    if (key.length === 1) {
      const now = performance.now();
      prefix = (now - typedAt > 800 ? "" : prefix) + key.toLowerCase();
      typedAt = now;
      return highlight(options.findIndex(o => !o.matches(":disabled") && o.label.toLowerCase().startsWith(prefix)));
    }
    const enabled = options.map((o, i) => o.matches(":disabled") ? -1 : i).filter(i => i >= 0);
    const at = enabled.indexOf(active);
    const next = { Home: 0, End: enabled.length - 1, PageDown: at + 7, PageUp: at - 7,
      ArrowDown: at + 1, ArrowUp: at < 0 ? enabled.length - 1 : at - 1 }[key];
    if (enabled.length) highlight(enabled[Math.max(0, Math.min(enabled.length - 1, next))]);
  }, true);
  document.addEventListener("scroll", e => { if (owner && e.target !== list) position(); }, true);
  window.addEventListener("resize", position);
  window.visualViewport?.addEventListener("resize", position);
  window.addEventListener("pagehide", close);
}
