// 标签页各自恢复位置。新标签页没有历史时，沿用浏览器上次的位置。
const prefix = "relic.nav.";
function read(key) {
  for (const store of ["sessionStorage", "localStorage"]) {
    try {
      const value = window[store].getItem(prefix + key);
      if (value !== null) return value;
    } catch { /* 存储不可用时仍可操作控制台。 */ }
  }
}

function write(key, value) {
  for (const store of ["sessionStorage", "localStorage"]) {
    try { window[store].setItem(prefix + key, value); } catch { /* 浏览器可能禁止持久化。 */ }
  }
}

export function roleOnline(bot) {
  if (bot.connected === false || bot.active === false || bot.active === 0) return false;
  if (bot.platform === "onebot_v11") return bot.online === true;
  return Boolean(bot.online ?? bot.connected);
}

export function onlineFirst(bots) {
  return [...bots].sort((a, b) => Number(roleOnline(b)) - Number(roleOnline(a)));
}

export function lastView(bots) {
  const view = read("view");
  if (view === "api") return { view };
  const bot = bots.find(b => "role:" + b.bot_id === view) || bots[0];
  return bot ? { view: "role", id: bot.bot_id } : { view: "empty" };
}

export function lastTab(id, tabs) {
  const tab = read("tab." + id);
  return tabs.includes(tab) ? tab : "monitor";
}

export function rememberTab(id, tab) {
  write("view", "role:" + id);
  write("tab." + id, tab);
}

export const rememberApi = () => write("view", "api");
export const lastRoom = id => read("room." + id);
export const rememberRoom = (id, room) => write("room." + id, room);

// 保留追踪详情原有的语料入口，实际面板和持久化位置使用 aria-controls。
export const panelId = b => b.getAttribute("aria-controls") || b.dataset.tab;
