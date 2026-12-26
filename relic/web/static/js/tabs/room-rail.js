import { ruleOverrideCount } from "./tuning.js";
import { $, button, feedback, node, toast, toggle } from "../dom.js";
import { roomAvatar } from "../room-avatar.js";

function replyIcon(on) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "i");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(svg.namespaceURI, "path");
  path.setAttribute("d", on
    ? "M21 11a9 9 0 0 1-9 9H9l-6 2 1.8-5A9 9 0 1 1 21 11M8 11l3 3 5-5"
    : "M9 3.5a9 9 0 0 1 11.5 11.7M6 5.2A9 9 0 0 0 4.6 17L3 22l5.8-2a9 9 0 0 0 8.8-1.5M2.5 2.5l19 19");
  svg.append(path);
  return svg;
}

const motion = () => matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth";
const status = on => on ? "开启回复" : "禁止回复";

export function initRoomRail(s, { select, changeGroup, rememberRoom, initialRoom }) {
  const tabs = $("roomTabs"), prev = $("roomsPrev"), next = $("roomsNext");
  const picker = $("roomPicker"), search = $("groupSearch"), list = $("groups");
  const signal = s.controller.signal;
  const items = new Map();
  const roomName = id => s.rooms.get(id) || id;
  const overrides = id => ruleOverrideCount(s.state.group_policies?.[id]);
  let selectedRoom, enabled, order = [];
  const voice = button(null, () => {
    if (!change(selectedRoom, !enabled.has(selectedRoom))) toast($("groupMsg").textContent);
  }, "room-voice");
  voice.setAttribute("role", "switch");

  const vertical = () => getComputedStyle(tabs).flexDirection === "column";

  function updateArrows() {
    prev.disabled = tabs.scrollLeft <= 1;
    next.disabled = tabs.scrollLeft + tabs.clientWidth >= tabs.scrollWidth - 1;
    tabs.classList.toggle("can-prev", !prev.disabled);
    tabs.classList.toggle("can-next", !next.disabled);
    const locate = $("locateRoom");
    if (!locate) return;
    const label = items.get(selectedRoom)?.label.getBoundingClientRect();
    const frame = tabs.getBoundingClientRect();
    locate.hidden = !label || !frame.width || (vertical()
      ? label.top >= frame.top - 1 && label.bottom <= frame.bottom + 1
      : label.left >= frame.left - 1 && label.right <= frame.right + 1);
    if (!locate.hidden) {
      const label = "定位当前群 · " + roomName(selectedRoom);
      if (locate.textContent !== label) locate.textContent = label;
      locate.onclick = () => reveal(motion());
    }
  }

  function reveal(behavior = "instant") {
    const item = items.get(selectedRoom)?.unit;
    if (item && tabs.clientWidth) {
      const frame = tabs.getBoundingClientRect(), rect = item.getBoundingClientRect();
      if (vertical()) {
        const top = rect.top < frame.top ? rect.top - frame.top : Math.max(0, rect.bottom - frame.bottom);
        if (top) tabs.scrollBy({ top, behavior });
        return updateArrows();
      }
      const left = rect.left < frame.left + 3 ? rect.left - frame.left - 7
        : rect.right > frame.right - 3 ? rect.right - frame.right + 7 : 0;
      if (left) tabs.scrollBy({ left, behavior });
    }
    updateArrows();
  }

  function refreshMarkers() {
    for (const [id, { tab }] of items) {
      const count = overrides(id);
      const title = [roomName(id), id, status(enabled.has(id)), count ? count + " 项单独设置" : ""]
        .filter(Boolean).join(" · ");
      if (title === tab.title) continue;
      tab.classList.toggle("custom", count > 0);
      tab.title = title;
      tab.setAttribute("aria-label", title);
    }
    updateArrows();
  }

  function updateVoiceTitle() {
    const live = s.safetyStale ? s.bot.live_reply : s.saved.live_reply;
    voice.title = (live ? "" : "保险已开启，当前不会回复。")
      + (enabled.has(selectedRoom) ? "点击禁止本群回复" : "点击允许本群回复");
  }

  function selectRoom(id) {
    if (id !== "" && !items.has(id)) id = order[0] || "";
    const previous = selectedRoom;
    selectedRoom = id;
    $("roleDefaults").setAttribute("aria-current", !id);
    const old = items.get(previous), current = items.get(id);
    if (old && old !== current) {
      old.unit.classList.remove("picked");
      old.tab.setAttribute("aria-current", "false");
    }
    if (current) {
      const on = enabled.has(id);
      current.unit.classList.add("picked");
      current.tab.setAttribute("aria-current", "true");
      voice.setAttribute("aria-checked", on);
      voice.setAttribute("aria-label", roomName(id) + "的回复开关");
      updateVoiceTitle();
      voice.replaceChildren(replyIcon(on));
      if (voice.parentNode !== current.unit) current.unit.append(voice);
    } else {
      voice.remove();
    }
    if (previous !== id) {
      select(id);
      rememberRoom(id);
    }
    reveal(previous == null ? "instant" : motion());
  }

  function makeItem(id) {
    const name = roomName(id);
    const unit = node("div", null, "room-unit");
    const tab = button(null, () => selectRoom(id), "room-tab");
    tab.dataset.room = id;
    const label = node("span", name, "room-name");
    tab.append(node("i", null, "room-dot"), roomAvatar(s, id, name), label);
    unit.append(tab);
    return { unit, tab, label, known: Object.hasOwn(s.groups, id) };
  }

  function resetOrder() {
    enabled = undefined;
    order = [];
  }

  function paint() {
    const active = new Set(s.state.enabled_groups);
    // Preserve the relative order of untouched rooms, including across background list refreshes.
    const prior = new Set(order);
    const ids = [...order.filter(id => s.rooms.has(id)), ...[...s.rooms.keys()].filter(id => !prior.has(id))];
    const rank = id => active.has(id) ? (enabled && !enabled.has(id) ? 0 : 1) : (enabled?.has(id) ? 3 : 2);
    order = ids.sort((a, b) => rank(a) - rank(b));
    enabled = active;
    const focused = document.activeElement;
    for (const [id, item] of items) {
      if (!s.rooms.has(id) || item.label.textContent !== roomName(id) || item.known !== Object.hasOwn(s.groups, id)) {
        item.unit.remove();
        items.delete(id);
      }
    }
    if (!items.size) tabs.replaceChildren();
    for (const [index, id] of order.entries()) {
      if (!items.has(id)) items.set(id, makeItem(id));
      const { unit } = items.get(id);
      unit.classList.toggle("room-on", enabled.has(id));
      if (unit !== tabs.children[index]) tabs.insertBefore(unit, tabs.children[index] || null);
    }
    if (!order.length) tabs.append(button("添加群聊", openPicker, "bare"));
    refreshMarkers();
    selectRoom(selectedRoom ?? initialRoom);
    if (focused && tabs.contains(focused) && focused !== document.activeElement) focused.focus({ preventScroll: true });
  }

  function change(id, on) {
    if (!changeGroup(id, on)) return false;
    feedback("groupMsg");
    paint();
    if (picker.open) paintGroups(id);
    return true;
  }

  function paintGroups(focusId) {
    let focus;
    const query = search.value.trim().toLowerCase();
    const rows = document.createDocumentFragment();
    $("groupCount").textContent = "已启用 " + s.state.enabled_groups.length + " / " + s.rooms.size;
    for (const id of order) {
      const name = roomName(id), on = enabled.has(id);
      if (query && !(name + " " + id).toLowerCase().includes(query)) continue;
      const row = node("div", null, "row item" + (on ? " room-on" : ""));
      const jump = button(null, () => {
        picker.close();
        selectRoom(id);
        items.get(id).tab.focus({ preventScroll: true });
      }, "bare room-jump");
      const info = node("span", name === id ? "会话 " + id : name);
      info.append(node("small", id));
      jump.append(roomAvatar(s, id, name), info);
      if (overrides(id)) jump.classList.add("custom");
      const control = toggle("启用会话 " + id, on, value => {
        if (!change(id, value)) control.checked = on;
      });
      if (id === focusId) focus = control;
      row.append(jump, node("span", status(on), "room-status"), control);
      rows.append(row);
    }
    if (!rows.childElementCount) {
      const empty = node("div", null, "empty");
      empty.append(node("strong", query ? "没有匹配的群聊" : "暂无群聊"),
        node("span", query ? "试试其他名称或 ID" : "输入群号或会话 ID 即可手动添加。"));
      rows.append(empty);
    }
    list.replaceChildren(rows);
    focus?.focus({ preventScroll: true });
  }

  $("roleDefaults").onclick = () => selectRoom("");
  function openPicker() {
    search.value = "";
    feedback("groupMsg");
    paintGroups();
    picker.showModal();
    search.focus();
  }
  document.addEventListener("keydown", event => {
    if (s.tab !== "rules" || event.key.toLowerCase() !== "k" || !(event.ctrlKey || event.metaKey)
        || event.altKey || event.shiftKey || event.isComposing || document.querySelector("dialog[open]")) return;
    event.preventDefault();
    openPicker();
  }, { signal });
  $("closePicker").onclick = () => picker.close();
  search.oninput = () => paintGroups();
  prev.onclick = () => tabs.scrollBy({ left: -tabs.clientWidth * .8, behavior: motion() });
  next.onclick = () => tabs.scrollBy({ left: tabs.clientWidth * .8, behavior: motion() });
  tabs.onscroll = updateArrows;
  tabs.onwheel = event => {
    if (vertical() || event.ctrlKey || event.metaKey || Math.abs(event.deltaX) >= Math.abs(event.deltaY)) return;
    const before = tabs.scrollLeft;
    tabs.scrollLeft += event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? tabs.clientWidth : 1);
    if (tabs.scrollLeft !== before) event.preventDefault();
  };
  tabs.onkeydown = event => {
    const unit = event.target.closest(".room-unit");
    if (!unit) return;
    const dest = { [vertical() ? "ArrowUp" : "ArrowLeft"]: unit.previousElementSibling,
      [vertical() ? "ArrowDown" : "ArrowRight"]: unit.nextElementSibling,
      Home: tabs.firstElementChild, End: tabs.lastElementChild }[event.key]?.querySelector(".room-tab");
    if (!dest) return;
    event.preventDefault();
    dest.focus({ preventScroll: true });
    dest.click();
  };

  let drag, dragged = false;
  tabs.onpointerdown = event => {
    dragged = false;
    if (!vertical() && event.pointerType === "mouse" && !event.button) drag = { id: event.pointerId, start: event.clientX, left: tabs.scrollLeft };
  };
  tabs.onpointermove = event => {
    if (!drag || drag.id !== event.pointerId || !(event.buttons & 1)) return;
    const dx = event.clientX - drag.start;
    if (!dragged && Math.abs(dx) < 5) return;
    if (!dragged) {
      tabs.setPointerCapture(drag.id);
      tabs.classList.add("dragging");
      dragged = true;
    }
    tabs.scrollLeft = drag.left - dx;
  };
  tabs.onpointerup = tabs.onpointercancel = tabs.onlostpointercapture = () => {
    drag = null;
    tabs.classList.remove("dragging");
  };
  tabs.addEventListener("click", event => {
    if (dragged && event.detail) {
      event.stopPropagation();
      event.preventDefault();
      dragged = false;
    }
  }, { capture: true, signal });
  const header = document.querySelector("main header");
  const nav = document.querySelector(".role-nav");
  const resize = new ResizeObserver(() => {
    $("rules").style.setProperty("--rules-header", header.offsetHeight + "px");
    $("rules").style.setProperty("--rules-top", (header.offsetHeight + nav.offsetHeight) + "px");
    reveal();
  });
  resize.observe(header);
  resize.observe(nav);
  resize.observe(tabs);
  signal.addEventListener("abort", () => {
    resize.disconnect();
    picker.close();
    list.replaceChildren();
  }, { once: true });

  return { paint, selectRoom, paintGroups, refreshMarkers, updateVoiceTitle, reveal, resetOrder, get selectedRoom() { return selectedRoom; } };
}
