import { current, request } from "../api.js";
import { button, node, qqRe } from "../dom.js";

// Keep the same image nodes while SSE repaints a running turn.
export function senderAvatar(s, uid) {
  if (s.bot.platform !== "onebot_v11" || !qqRe.test(uid)) return null;
  const avatars = s.avatars ??= new Map();
  const cached = avatars.get(uid);
  if (cached && Date.now() < cached.expires) return cached.img;
  const img = node("img", null, "pp-avatar");
  img.alt = "";
  img.hidden = true;
  const entry = { img, expires: Date.now() + 300000 };
  if (avatars.size >= 32) avatars.delete(avatars.keys().next().value);
  avatars.set(uid, entry);
  img.onload = () => { img.hidden = false; };
  img.onerror = () => { entry.expires = Date.now() + 30000; };
  request(s.path + "/platform/avatar/" + uid, { scope: s, image: true })
    .then(src => { img.src = src; })
    .catch(() => { entry.expires = Date.now() + 30000; });
  return img;
}

function enlarge(s, image) {
  const dialog = node("dialog", null, "pp-viewer");
  dialog.setAttribute("aria-label", "消息图片预览");
  const close = () => dialog.close();
  const dismiss = button("关闭", close, "thin");
  dialog.append(image.cloneNode(), dismiss);
  dialog.onclick = e => { if (e.target === dialog) close(); };
  const signal = s.controller.signal;
  signal.addEventListener("abort", close);
  dialog.onclose = () => {
    signal.removeEventListener("abort", close);
    dialog.remove();
  };
  document.body.append(dialog);
  dialog.showModal();
}

export function messageImages(s, turn, text) {
  const chat = turn.chat_key, mid = turn.trigger_mid || turn.message_id;
  if (s.bot.platform !== "onebot_v11" || !chat || !mid) return null;
  // A caption can be truncated before the first image marker.
  const hasMedia = turn.has_media ?? s.events?.find(e => e.message_id === mid && e.chat_key === chat)?.has_media;
  if (!(hasMedia ?? /\[(?:图片|表情包)\]/.test(text))) return null;
  const params = new URLSearchParams({ chat_key: chat, mid }).toString();
  if (s.messageImages?.params === params) return s.messageImages.box;
  const box = node("div", null, "pp-images flex wrap");
  s.messageImages = { params, box };

  function ensure(count) {
    while (box.childElementCount < Math.min(count, 3)) {
      const index = box.childElementCount;
      const slot = node("div");
      box.append(slot);
      load(slot, index);
    }
  }

  async function load(slot, index) {
    slot.replaceChildren(node("small", "正在加载图片…"));
    try {
      const src = await request(s.path + "/message-image?" + params + "&index=" + index, {
        scope: s, image: true,
        onHeaders: headers => {
          if (!index && current(s) && s.messageImages?.box === box) ensure(Number(headers.get("X-Image-Count")));
        },
      });
      const img = node("img");
      img.alt = "消息图片 " + (index + 1);
      img.src = src;
      await img.decode();
      const open = button(null, () => enlarge(s, img), "pp-thumb");
      open.title = "查看大图";
      open.append(img);
      slot.replaceChildren(open);
    } catch {
      if (current(s)) slot.replaceChildren(button("图片不可用 · 重试", () => load(slot, index), "thin"));
    }
  }
  ensure(1);
  return box;
}
