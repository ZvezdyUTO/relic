import { current, request } from "./api.js";
import { first, node, qqRe } from "./dom.js";

const MAX_ACTIVE = 4;
const CACHE_SIZE = 64;

// The picker and the horizontal list can display the same group at once.
function createLoader(s) {
  const cache = new Map(), visible = new Set();
  let active = 0;
  const observer = new IntersectionObserver(entries => {
    for (const { target, isIntersecting } of entries) {
      if (isIntersecting && target.isConnected) visible.add(target);
      else visible.delete(target);
    }
    drain();
  });

  function drain() {
    if (!current(s)) return;
    for (const el of visible) {
      const id = el.dataset.group;
      let entry = cache.get(id);
      if (!entry || entry.expires <= Date.now()) {
        if (active >= MAX_ACTIVE) continue;
        active++;
        entry = { expires: Infinity };
        cache.set(id, entry);
        entry.result = request(s.path + "/platform/group-avatar/" + id, {
          scope: s, image: true, promptAuth: false,
        }).catch(() => null).then(src => {
          entry.expires = Date.now() + (src ? 300000 : 30000);
          active--;
          if (cache.size > CACHE_SIZE) {
            for (const [key, value] of cache) {
              if (value.expires !== Infinity) { cache.delete(key); break; }
            }
          }
          drain();
          return src;
        });
      }
      visible.delete(el);
      observer.unobserve(el);
      entry.result.then(src => {
        if (!src || !current(s) || !el.isConnected) return;
        const img = node("img");
        img.alt = "";
        img.draggable = false;
        img.onload = () => { if (current(s) && el.isConnected) el.replaceChildren(img); };
        img.src = src;
      });
    }
  }

  s.controller.signal.addEventListener("abort", () => {
    observer.disconnect();
    visible.clear();
    cache.clear();
  }, { once: true });
  return {
    observe: el => observer.observe(el),
    remove(el) { observer.unobserve(el); visible.delete(el); },
  };
}

// Filtering can remove an offscreen row before its first intersection.
customElements.define("relic-room-avatar", class extends HTMLElement {
  connectedCallback() { this.loader?.observe(this); }
  disconnectedCallback() { this.loader?.remove(this); }
});

export function roomAvatar(s, id, name) {
  const el = node("relic-room-avatar", first(name || id), "room-avatar");
  el.setAttribute("aria-hidden", "true");
  if (s.bot.platform === "onebot_v11" && qqRe.test(id) && Object.hasOwn(s.groups, id)) {
    el.dataset.group = id;
    el.loader = s.roomAvatars ??= createLoader(s);
  }
  return el;
}
