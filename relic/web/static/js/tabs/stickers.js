import { botApi, current, request, run } from "../api.js";
import { $, MAX_STICKERS, badge, button, dataUrl, feedback, node, onSubmit, toast, toggle } from "../dom.js";

export function thumbnail(s, id, label) {
  const img = node("img", null, "thumb");
  img.alt = label;
  img.dataset.key = id;
  s.observer.observe(img);
  return img;
}

async function loadThumbnail(s, img) {
  const id = img.dataset.key;
  if (!s.images.has(id)) {
    s.images.set(id, request(s.path + "/asset/" + encodeURIComponent(id), { scope: s, image: true }));
  }
  try {
    const src = await s.images.get(id);
    if (current(s) && img.isConnected) img.src = src;
  } catch {
    s.images.delete(id);
    if (current(s)) img.alt = "缩略图暂不可用";
  }
}

function stickerLabel(s, label) {
  const text = label.trim();
  if (!text || [...text].length > 60) throw Error("请填写 1–60 字的含义标签。");
  if (/[<>@＠{}\x00-\x1f]|https?:\/\//i.test(text)) throw Error("标签不能含链接、@、尖括号、花括号或控制字符。");
  if (s.state.stickers.length >= MAX_STICKERS) throw Error(`最多添加 ${MAX_STICKERS} 张表情包。`);
  if (s.state.stickers.some((item) => item.text === text)) throw Error("该含义标签已存在。");
  return text;
}

function addSticker(s, id, label) {
  const text = stickerLabel(s, label);
  if (s.state.stickers.some((item) => item.id === id)) throw Error("该图片已在角色表情包中。");
  s.state.stickers.unshift({ id, text, on: true });
  s.names.delete(id);
  paintStickers(s);
  s.updateDraft?.();
}

function paintCached(s) {
  const list = $("cachedList");
  const ids = new Set(s.state.stickers.map((item) => item.id));
  const unused = s.assets.filter((a) => !ids.has(a.id));
  badge("cacheCount", unused.length);
  list.replaceChildren();
  if (!$("cached").open) return;
  if (!unused.length) list.append(node("small", "暂无可添加的缓存图片。"));
  for (const { id } of unused) {
    const row = node("div", null, "flex item");
    const input = node("input", null, "grow");
    input.placeholder = "输入含义标签";
    input.maxLength = 60;
    input.setAttribute("aria-label", "缓存图片含义");
    input.value = s.names.get(id) || "";
    input.oninput = () => s.names.set(id, input.value);
    const add = button("添加", () => {
      try { addSticker(s, id, input.value); }
      catch (e) { toast(e.message); }
    });
    row.append(thumbnail(s, id, "缓存图片"), input, add);
    list.append(row);
  }
}

function stickerHint(s) {
  const enabled = s.state.stickers_enabled;
  $("allowStickers").checked = enabled;
  const text = s.saved.reply_mode === "ai" ? "文字回复由 AI 按人格生成。" : "文字回复只使用历史原话。";
  feedback("stickerHint", (enabled ? "可使用已启用的表情包。" : "已关闭表情包。") + text, enabled ? "good" : "");
}

export function paintStickers(s) {
  stickerHint(s);
  const list = $("stickerList"), items = s.state.stickers;
  list.replaceChildren();
  $("noStickers").hidden = !!items.length;
  badge("stickerCount", "已启用 " + items.filter((i) => i.on).length + " / " + items.length);
  for (const item of items) {
    const tile = node("article", null, "tile");
    const actions = node("div", null, "row");
    actions.append(toggle("启用 " + item.text, item.on, (value) => {
      item.on = value;
      badge("stickerCount", "已启用 " + items.filter((i) => i.on).length + " / " + items.length);
      s.updateDraft?.();
    }), button("移除", () => {
      items.splice(items.indexOf(item), 1);
      paintStickers(s);
      s.updateDraft?.();
    }, "danger"));
    tile.append(thumbnail(s, item.id, item.text), node("strong", item.text), actions);
    list.append(tile);
  }
  paintCached(s);
}

export function initStickers(s) {
  s.observer = new IntersectionObserver((entries, observer) => {
    for (const item of entries) {
      if (!item.isIntersecting) continue;
      observer.unobserve(item.target);
      if (current(s)) loadThumbnail(s, item.target);
    }
  }, { rootMargin: "360px" });
  $("allowStickers").onchange = () => {
    s.state.stickers_enabled = $("allowStickers").checked;
    stickerHint(s);
    s.updateDraft?.();
  };
  $("cached").ontoggle = () => { if (current(s)) paintCached(s); };
  onSubmit("upload", () => run(s, $("upload"), "uploadMsg", async () => {
    const file = $("imageFile").files[0];
    if (!file || file.size > 16 * 1024 * 1024) throw Error("请选择 16 MB 以内的图片。");
    const label = stickerLabel(s, $("imageLabel").value);
    feedback("uploadMsg", "正在上传…");
    s.uploading = true;
    s.updateDraft?.();
    try {
      const data_base64 = await dataUrl(file);
      const { id } = await botApi(s, "/sticker/upload", { data_base64 });
      if (!s.assets.some((a) => a.id === id)) s.assets.unshift({ id });
      addSticker(s, id, label);
      $("upload").reset();
      feedback("uploadMsg", "已添加，保存更改后生效。", "good");
    } finally {
      s.uploading = false;
      if (current(s)) s.updateDraft?.();
    }
  }));
}
