import { botApi, current, request, run } from "../api.js";
import { $, button, feedback, formData, onSubmit, toast, validRoomId, validUserId } from "../dom.js";
import { lastRoom, rememberRoom } from "../navigation.js";
import { initRoomRail } from "./room-rail.js";
import { initTuning, MAX_INTERVAL } from "./tuning.js";

const validInterval = value => Number.isInteger(value) && (value === 0 || (value >= 30 && value <= MAX_INTERVAL));

export function syncPlatformFieldGroups(formEl) {
  const plat = formEl.elements.platform?.value || "onebot_v11";
  for (const group of formEl.querySelectorAll("[data-platform-fields]")) {
    group.hidden = group.dataset.platformFields !== plat;
  }
}

export function buildBotPayloadFromForm(raw) {
  const platform = raw.platform || "onebot_v11";
  const body = {
    bot_id: raw.bot_id,
    name: raw.name,
    platform,
    self_id: raw.self_id || "",
    owner: raw.owner || "",
  };
  if (platform === "onebot_v11") {
    Object.assign(body, {
      ws_url: raw.ws_url || "",
      http_url: raw.http_url || "",
      access_token: raw.access_token || "",
      webui_url: raw.webui_url || "",
      webui_token: raw.webui_token || "",
    });
  } else {
    body.platform_config = {
      inbound_secret: raw.inbound_secret || "",
      callback_url: raw.callback_url || "",
      outbound_token: raw.outbound_token || "",
    };
  }
  return body;
}

export function validateConnectionForm(raw) {
  if (!/^[a-z0-9][a-z0-9_-]{1,47}$/i.test(raw.bot_id)) {
    throw Error("角色 ID 须以字母或数字开头，长度为 2–48 位。");
  }
  if (!raw.name) throw Error("请填写角色名称。");
  const platform = raw.platform || "onebot_v11";
  if (platform === "onebot_v11") {
    if (!raw.ws_url) throw Error("请填写 NapCat WebSocket 地址。");
    if (raw.webui_token && !raw.webui_url) throw Error("请一并填写 WebUI 地址。");
  }
}

const DEFAULT_REPLY_POLICY = {
  bubble_range: [2, 5],
  bubble_delay_range: [10, 20],
  direct_reply_prob: 1.0,
  hourly_chat_turns: 15,
  hourly_proactive_turns: 6,
  hourly_global_turns: 60,
  hourly_chat_bubbles: 45,
  hourly_direct_exempt: false,
  rate_limit_notice: "",
  mention_suppress_enabled: true,
  mention_suppress_window_min: 60,
  mention_suppress_threshold: 3,
  mention_suppress_strength: 0.5,
};

function ensurePolicy(st) {
  st.reply_policy = { ...DEFAULT_REPLY_POLICY, ...(st.reply_policy || {}) };
  for (const key of ["bubble_range", "bubble_delay_range"]) {
    if (!Array.isArray(st.reply_policy[key]) || st.reply_policy[key].length !== 2) {
      st.reply_policy[key] = [...DEFAULT_REPLY_POLICY[key]];
    }
  }
  if (!st.group_policies || typeof st.group_policies !== "object") {
    st.group_policies = {};
  }
  return st.reply_policy;
}

function validDelayRange(range) {
  return Array.isArray(range) && range.length === 2 && range.every(Number.isFinite)
    && range[0] >= 0 && range[0] <= range[1] && range[1] <= 60;
}

function ensurePrivateChat(st) {
  const raw = st.private_chat && typeof st.private_chat === "object" ? st.private_chat : {};
  st.private_chat = {
    enabled: Boolean(raw.enabled),
    whitelist: Array.isArray(raw.whitelist) ? [...raw.whitelist] : [],
  };
  return st.private_chat;
}

function ensureBotPeers(st) {
  const raw = st.bot_peers && typeof st.bot_peers === "object" ? st.bot_peers : {};
  const hl = Number.isInteger(raw.hourly_limit) ? raw.hourly_limit : 3;
  const cd = Number.isInteger(raw.cooldown_sec) ? raw.cooldown_sec : 300;
  st.bot_peers = {
    accounts: Array.isArray(raw.accounts) ? [...raw.accounts] : [],
    hourly_limit: hl,
    cooldown_sec: cd,
  };
  return st.bot_peers;
}

export function initRules(s, { patchRole, refreshNap, navigate, overview, getBots = () => [], paintStickers, chatHint }) {
  const supportsPolicy = !!s.saved.reply_policy;
  $("tuning").hidden = $("replyPolicyCard").hidden = !supportsPolicy;
  ensurePolicy(s.saved);
  ensurePrivateChat(s.saved);
  ensureBotPeers(s.saved);
  const platform = () => s.bot.platform || "onebot_v11";

  function policyError() {
    const pol = ensurePolicy(s.state);
    if (pol.rate_limit_notice.length > 200) return "限流提示不能超过 200 字";
    const [bMin, bMax] = pol.bubble_range;
    if (!Number.isInteger(bMin) || !Number.isInteger(bMax) || bMin < 1 || bMax > 8 || bMin > bMax) {
      return "连发条数需为 1–8 的整数，且最小值不大于最大值";
    }
    const delayError = "连发句间间隔需在 0–60 秒之间，且最短间隔不大于最长间隔";
    if (!validDelayRange(pol.bubble_delay_range)) return delayError;
    const prob = Number(pol.direct_reply_prob);
    if (!Number.isFinite(prob) || prob < 0 || prob > 1) {
      return "被 @ 回复概率需在 0%–100% 之间";
    }
    const limits = [
      [pol.hourly_chat_turns, 1000, "单群每小时回复轮数"],
      [pol.hourly_proactive_turns, 1000, "单群每小时主动插话轮数"],
      [pol.hourly_global_turns, 5000, "全角色每小时回复轮数"],
      [pol.hourly_chat_bubbles, 3000, "单群每小时消息条数"],
    ];
    for (const [val, hi, label] of limits) {
      if (!Number.isInteger(val) || val < 0 || val > hi) return `${label}需为 0–${hi} 的整数`;
    }
    if (!Number.isInteger(pol.mention_suppress_window_min) || pol.mention_suppress_window_min < 5 || pol.mention_suppress_window_min > 360) {
      return "动态抑频统计窗口需为 5–360 分钟";
    }
    if (!Number.isInteger(pol.mention_suppress_threshold) || pol.mention_suppress_threshold < 1 || pol.mention_suppress_threshold > 50) {
      return "动态抑频触发阈值需为 1–50 次";
    }
    const str = Number(pol.mention_suppress_strength);
    if (!Number.isFinite(str) || str < 0.1 || str > 3.0) {
      return "动态抑频强度需在 0.1–3.0 之间";
    }
    for (const [gid, ov] of Object.entries(s.state.group_policies || {})) {
      if (ov.rate_limit_notice?.length > 200) return `群 ${gid} 限流提示不能超过 200 字`;
      if (ov.proactive_interval !== undefined && !validInterval(ov.proactive_interval)) {
        return `群 ${gid} 主动插话间隔需为 0 或 30–${MAX_INTERVAL} 秒`;
      }
      if (ov.bubble_range !== undefined) {
        const [lo, hi] = ov.bubble_range;
        if (!Number.isInteger(lo) || !Number.isInteger(hi) || lo < 1 || hi > 8 || lo > hi) {
          return `群 ${gid} 连发条数需为 1–8 且最小值不大于最大值`;
        }
      }
      if (ov.bubble_delay_range !== undefined && !validDelayRange(ov.bubble_delay_range)) {
        return `群 ${gid} ${delayError}`;
      }
      if (ov.direct_reply_prob !== undefined) {
        const p = Number(ov.direct_reply_prob);
        if (!Number.isFinite(p) || p < 0 || p > 1) return `群 ${gid} 被 @ 回复概率需在 0%–100%`;
      }
      for (const [k, hi, lbl] of [
        ["hourly_chat_turns", 1000, "每小时回复轮数"],
        ["hourly_proactive_turns", 1000, "每小时主动轮数"],
        ["hourly_chat_bubbles", 3000, "每小时消息条数"],
      ]) {
        if (ov[k] !== undefined && (!Number.isInteger(ov[k]) || ov[k] < 0 || ov[k] > hi)) {
          return `群 ${gid} ${lbl}需为 0–${hi} 的整数`;
        }
      }
    }
    return "";
  }

  function paintSafety() {
    const silent = s.safetyStale ? !s.bot.live_reply : !s.saved.live_reply;
    rail.updateVoiceTitle();
    const control = $("replySafety");
    control.setAttribute("aria-checked", silent);
    control.disabled = !!s.safetyStale;
    $("safetyLabel").textContent = silent ? "已开启" : "已解除";
    if (s.safetyStale) {
      $("releaseSafety").close();
      control.title = "其他页面修改了保险，请刷新后操作";
      return feedback("modeHint", control.title, "warn");
    }
    control.title = silent ? "已开启，群聊和私聊全部静默。点击解除保险" : "已解除。点击立即暂停当前角色的群聊和私聊回复";
    feedback("modeHint", !silent ? "保险已解除。只有开启回复的群和已授权的私聊可以收到回复。"
      : s.state.dry_run_in_observe ? "全部静默。试跑模型决策并写入实时追踪。"
      : "全部静默。只记录授权会话，不执行回复推理。", silent ? "good" : "");
  }

  s.refreshSafety = () => {
    if (s.saving || typeof s.bot.live_reply !== "boolean") return;
    const stale = s.bot.live_reply !== s.saved.live_reply;
    if (Boolean(s.safetyStale) === stale) return;
    s.safetyStale = stale;
    paintSafety();
    tuning.refreshStatus();
  };

  async function setSafety(silent) {
    if (await persist(state => { state.live_reply = !silent; }, true)) {
      toast(silent ? "全局保险已开启，当前角色全部静默" : "全局保险已解除，仅在已授权的会话中回复");
    }
  }

  $("replySafety").onclick = () => {
    if (s.saved.live_reply) return setSafety(true);
    const privateScope = s.saved.private_chat.enabled ? "私聊将按已保存的权限回复。"
      : s.bot.owner ? "仍允许管理员私聊。" : "私聊未开启。";
    $("releaseInfo").textContent = "「" + s.bot.name + "」将允许在已启用的 " + s.saved.enabled_groups.length
      + " 个群回复。未开启的群仍然禁止回复。" + privateScope + (s.dirty ? "未保存的更改不会一起生效。" : "");
    $("releaseSafety").showModal();
  };
  $("keepSilent").onclick = () => $("releaseSafety").close();
  $("allowReply").onclick = () => {
    $("releaseSafety").close();
    setSafety(false);
  };

  function targetError() {
    const targets = s.state.auto_collect.targets;
    if (targets.length > 20) return "最多添加 20 个不同的目标账号";
    if (targets.some((id) => !validUserId(id, platform()))) {
      return platform() === "onebot_v11" ? "QQ 号应为 5–15 位数字，首位不能为 0" : "目标账号 ID 格式无效";
    }
    return "";
  }

  function privateChatError() {
    const { whitelist } = ensurePrivateChat(s.state);
    if (whitelist.length > 500) return "私聊白名单最多添加 500 个账号";
    if (whitelist.some((id) => !validUserId(id, platform()))) {
      return platform() === "onebot_v11" ? "私聊白名单 QQ 号应为 5–15 位数字，首位不能为 0" : "私聊白名单账号 ID 格式无效";
    }
    return "";
  }

  function botPeersError() {
    const bp = ensureBotPeers(s.state);
    if (bp.accounts.length > 100) return "标注的机器人账号最多添加 100 个";
    if (bp.accounts.some((id) => !validUserId(id, platform()))) {
      return platform() === "onebot_v11" ? "机器人 QQ 号应为 5–15 位数字，首位不能为 0" : "机器人账号 ID 格式无效";
    }
    if (!Number.isInteger(bp.hourly_limit) || bp.hourly_limit < 0 || bp.hourly_limit > 60) {
      return "机器人每小时回复上限应为 0–60 的整数";
    }
    if (!Number.isInteger(bp.cooldown_sec) || bp.cooldown_sec < 0 || bp.cooldown_sec > 3600) {
      return "机器人冷却间隔应为 0–3600 秒的整数";
    }
    return "";
  }

  function updateDraft() {
    const pace = s.state.proactive_interval;
    const polErr = policyError();
    const error = targetError() || privateChatError() || botPeersError() || polErr || (validInterval(pace)
      ? "" : `请输入 0 或 30–${MAX_INTERVAL} 的整数秒数`);
    feedback("policyMsg", polErr, polErr ? "err" : "");
    s.dirty = JSON.stringify(s.saved) !== JSON.stringify(s.state);
    $("savebar").hidden = !s.dirty;
    $("save").disabled = !!error || !!s.saving || !!s.uploading;
    $("discard").disabled = !!s.uploading;
    $("saveHint").textContent = error || (s.uploading ? "正在上传表情包…" : "保存后应用到 " + s.bot.name);
    $("groupCount").textContent = "已启用 " + s.state.enabled_groups.length + " / " + s.rooms.size;
    $("personaLength").textContent = s.state.persona.length + " / 600";
    chatHint(s);
  }
  s.updateDraft = updateDraft;

  function paintPrivateChat() {
    const pc = ensurePrivateChat(s.state);
    const error = privateChatError();
    $("privateChatEnabled").checked = pc.enabled;
    $("privateWhitelistCount").textContent = pc.whitelist.length ? pc.whitelist.length + " / 500" : "不限";
    $("privateWhitelistList").hidden = !pc.whitelist.length;
    $("privateWhitelistList").replaceChildren(...pc.whitelist.slice(0, 50).map((id) => {
      const item = button(id + " ×", () => {
        s.state.private_chat.whitelist = pc.whitelist.filter((u) => u !== id);
        $("privateWhitelist").value = s.state.private_chat.whitelist.join(", ");
        paintPrivateChat();
      }, "chip");
      item.setAttribute("aria-label", "移除私聊白名单 " + id);
      return item;
    }));
    if (error) {
      feedback("privateChatMsg", error, "err");
    } else if (pc.enabled) {
      feedback(
        "privateChatMsg",
        pc.whitelist.length
          ? "已开启：仅回复白名单内的 " + pc.whitelist.length + " 个账号（管理员始终可用）。"
          : "已开启：允许所有人私聊回复（不限流、不主动发言）。",
        "good",
      );
    } else {
      feedback("privateChatMsg", "已关闭：仅管理员私聊可用，普通私聊不会记录或回复。", "");
    }
    updateDraft();
  }

  function siblingAccounts() {
    const accounts = new Set();
    for (const bot of getBots()) {
      if (bot.bot_id === s.id || (bot.platform || "onebot_v11") !== platform()) continue;
      const id = String(bot.self_id ?? "").trim();
      if (id !== String(s.bot.self_id) && validUserId(id, platform())) accounts.add(id);
    }
    return [...accounts];
  }

  s.refreshPeerShortcut = () => {
    const siblings = siblingAccounts();
    $("fillBotPeers").hidden = !siblings.length;
    $("fillBotPeers").disabled = siblings.every(id => s.state.bot_peers.accounts.includes(id));
  };

  function paintBotPeers() {
    const bp = ensureBotPeers(s.state);
    const error = botPeersError();
    s.refreshPeerShortcut();
    $("botPeerCount").textContent = bp.accounts.length + " / 100";
    $("botPeerList").hidden = !bp.accounts.length;
    $("botPeerList").replaceChildren(...bp.accounts.slice(0, 50).map((id) => {
      const item = button(id + " ×", () => {
        s.state.bot_peers.accounts = bp.accounts.filter((u) => u !== id);
        $("botPeerAccounts").value = s.state.bot_peers.accounts.join(", ");
        paintBotPeers();
      }, "chip");
      item.setAttribute("aria-label", "移除机器人账号 " + id);
      return item;
    }));
    if (error) {
      feedback("botPeerMsg", error, "err");
    } else if (!bp.accounts.length) {
      feedback("botPeerMsg");
    } else if (bp.hourly_limit === 0) {
      feedback("botPeerMsg", "不回复群内已标注的机器人账号。", "good");
    } else {
      feedback(
        "botPeerMsg",
        "每群每小时合计最多回复 " + bp.hourly_limit + " 次" +
          (bp.cooldown_sec > 0 ? "，间隔至少 " + bp.cooldown_sec + " 秒。" : "，不限间隔。"),
        "good",
      );
    }
    updateDraft();
  }

  function paintTargets() {
    const { targets, enabled } = s.state.auto_collect;
    const error = targetError();
    $("collect").checked = enabled;
    $("targetCount").textContent = targets.length + " / 20";
    $("targetList").hidden = !targets.length;
    $("targetList").replaceChildren(...targets.slice(0, 20).map((id) => {
      const item = button(id + " ×", () => {
        s.state.auto_collect.targets = targets.filter((t) => t !== id);
        $("targets").value = s.state.auto_collect.targets.join(", ");
        paintTargets();
      }, "chip");
      item.setAttribute("aria-label", "移除目标 " + id);
      return item;
    }));
    feedback("targetMsg", error || (enabled && !targets.length ? "请添加目标账号，否则不会收集发言。" : ""), error ? "err" : "warn");
    updateDraft();
  }

  function changeGroup(id, enable) {
    const selected = new Set(s.state.enabled_groups);
    if (enable && !selected.has(id) && selected.size >= 500) {
      feedback("groupMsg", "最多启用 500 个会话。", "err");
      return false;
    }
    if (enable) selected.add(id);
    else selected.delete(id);
    s.state.enabled_groups = [...selected];
    updateDraft();
    return true;
  }

  function paintSuppression() {
    const pol = s.state.reply_policy;
    const validSuppression = ["mentionSuppressWindow", "mentionSuppressThreshold", "mentionSuppressStrength"]
      .every(id => $(id).value && $(id).validity.valid);
    if (!validSuppression) {
      $("mentionSuppressPreview").textContent = "请检查统计窗口、触发阈值和抑频强度。";
    } else if (pol.mention_suppress_enabled) {
      const w = pol.mention_suppress_window_min;
      const th = pol.mention_suppress_threshold;
      const st = Number(pol.mention_suppress_strength);
      const m1 = Math.min(8, +(1 + st).toFixed(2));
      const m2 = Math.min(8, +(1 + 2 * st).toFixed(2));
      const p1 = Math.round(100 / m1);
      const p2 = Math.round(100 / m2);
      $("mentionSuppressPreview").textContent =
        `近 ${w} 分钟被 @ 达 ${th} 次起：第 ${th} 次主动间隔 ×${m1}（通过率 ${p1}%），第 ${th + 1} 次 ×${m2}（${p2}%），上限 ×8。`;
    } else {
      $("mentionSuppressPreview").textContent = "已关闭：被 @ 频率不会影响主动插话节奏。";
    }
  }

  const tuning = initTuning(s, {
    changed() {
      updateDraft();
      rail.refreshMarkers();
    },
    savePolicy(edit) {
      if (JSON.stringify(s.state.group_policies) !== JSON.stringify(s.saved.group_policies)) {
        toast("请先保存或放弃单群参数修改，再应用全局设置");
        return false;
      }
      return persist(edit);
    },
  });
  const rail = initRoomRail(s, {
    initialRoom: lastRoom(s.id),
    rememberRoom: id => rememberRoom(s.id, id),
    changeGroup,
    select(id) {
      $("defaultSettings").hidden = !!id;
      tuning.paint(id);
    },
  });
  s.revealRoom = () => rail.reveal();

  let nextSync = 0, syncing = false;
  s.refreshRooms = async () => {
    if (document.hidden || syncing || s.saving || Date.now() < nextSync) return;
    syncing = true;
    const rev = s.rev;
    nextSync = Date.now() + 60000;
    try {
      const { groups } = await botApi(s, "/groups/sync", {});
      feedback("groupSync");
      if (rev !== s.rev || s.saving || JSON.stringify(groups) === JSON.stringify(s.groups)) return;
      s.groups = groups;
      for (const [id, name] of Object.entries(groups)) s.rooms.set(id, name);
      rail.paint();
      if ($("roomPicker").open) rail.paintGroups();
      tuning.refreshStatus();
    } catch {
      if (current(s)) feedback("groupSync", "本次同步失败，正在显示已知群聊。稍后自动重试。", "warn");
    } finally {
      syncing = false;
    }
  };

  const advanced = {
    hourlyGlobalTurns: "hourly_global_turns",
    mentionSuppressWindow: "mention_suppress_window_min",
    mentionSuppressThreshold: "mention_suppress_threshold",
    mentionSuppressStrength: "mention_suppress_strength",
  };
  function paintRules() {
    const st = s.state;
    ensurePolicy(st);
    ensurePrivateChat(st);
    ensureBotPeers(st);
    for (const id of [...st.enabled_groups, ...Object.keys(st.group_policies)]) if (!s.rooms.has(id)) s.rooms.set(id, id);
    $("dryRunObserve").checked = !!st.dry_run_in_observe;
    [$("startHour").value, $("endHour").value] = st.quiet_hours;
    $("persona").value = st.persona;
    $("privateWhitelist").value = st.private_chat.whitelist.join(", ");
    $("botPeerAccounts").value = st.bot_peers.accounts.join(", ");
    $("botPeerHourlyLimit").value = st.bot_peers.hourly_limit;
    $("botPeerCooldownSec").value = st.bot_peers.cooldown_sec;
    $("targets").value = st.auto_collect.targets.join(", ");
    for (const [id, key] of Object.entries(advanced)) $(id).value = st.reply_policy[key];
    paintSuppression();
    const previous = rail.selectedRoom;
    rail.paint();
    if (previous === rail.selectedRoom) tuning.paint(previous);
    paintPrivateChat();
    paintBotPeers();
    paintTargets();
    paintSafety();
  }

  function fillConnection() {
    const form = $("editForm");
    const fields = form.elements;
    const plat = s.bot.platform || "onebot_v11";
    fields.platform.value = plat;
    fields.platform.disabled = true;
    syncPlatformFieldGroups(form);
    for (const key of ["bot_id", "name", "ws_url", "http_url", "self_id", "owner", "webui_url"]) {
      if (fields[key]) fields[key].value = s.bot[key] || "";
    }
    if (fields.callback_url) fields.callback_url.value = s.bot.platform_config?.callback_url || s.bot.http_url || "";
    fields.bot_id.readOnly = true;
    fields.self_id.readOnly = !!s.bot.self_id;
    for (const sec of ["webui_token", "access_token", "inbound_secret", "outbound_token"]) {
      if (fields[sec]) fields[sec].value = "";
    }
    if (fields.access_token) fields.access_token.placeholder = s.bot.has_token ? "已设置，留空保留" : "选填";
    if (fields.webui_token) fields.webui_token.placeholder = s.bot.has_webui_token ? "已设置，留空保留" : "选填";
    if (fields.inbound_secret) fields.inbound_secret.placeholder = s.bot.platform_config?.has_inbound_secret ? "已设置，留空保留" : "必填签名密钥";
    if (fields.outbound_token) fields.outbound_token.placeholder = s.bot.platform_config?.has_outbound_token ? "已设置，留空保留" : "选填";
    s.connectionDirty = false;
  }
  s.fillConnection = fillConnection;

  $("editFields").append($("connectionFields").content.cloneNode(true));
  fillConnection();
  $("discardConnection").onclick = () => { fillConnection(); feedback("editMsg"); };
  $("editForm").oninput = () => { s.connectionDirty = true; };

  $("toggleBot").disabled = false;
  $("toggleBot").onclick = () => run(s, $("toggleBot"), null, async () => {
    const enabled = !s.bot.active;
    await botApi(s, "/switch", { enabled });
    patchRole(s, { active: enabled, connected: false, status: enabled ? "连接中" : "已暂停" });
    toast(enabled ? "已启动连接" : "连接已暂停");
    refreshNap(s);
  });

  onSubmit("editForm", () => run(s, $("editForm"), "editMsg", async () => {
    const raw = formData("editForm");
    raw.platform = s.bot.platform || "onebot_v11";
    validateConnectionForm(raw);
    if (s.webDirty) throw Error("顶部 WebUI 设置还有草稿，请先保存或放弃。");
    if (raw.platform === "onebot_v11" && s.bot.webui_url && !raw.webui_url) {
      throw Error("如需移除 WebUI，请在顶部 WebUI 设置中清空地址并保存。");
    }
    if (s.bot.owner && !raw.owner && !confirm("保存后将清除管理员账号，继续吗？")) return;
    await request("bots", { body: buildBotPayloadFromForm(raw), scope: s });
    const { bot } = await botApi(s, "/state");
    patchRole(s, bot);
    fillConnection();
    s.fillWeb?.();
    refreshNap(s);
    feedback("editMsg", "连接配置已更新，正在重新连接。", "good");
  }));

  $("deleteRole").onclick = () => {
    if (!confirm(`删除角色「${s.bot.name}」并停止连接？本地语料目录仍会保留。`)) return;
    run(s, $("editForm"), "editMsg", async () => {
      await botApi(s, "", {}, "DELETE");
      navigate("empty");
      await overview();
    });
  };

  for (const id of ["startHour", "endHour"]) {
    for (let i = 0; i <= 24; i++) $(id).append(new Option(String(i).padStart(2, "0") + ":00", i));
    $(id).onchange = () => {
      s.state.quiet_hours = [Number($("startHour").value), Number($("endHour").value)];
      updateDraft();
    };
  }
  $("dryRunObserve").onchange = () => {
    s.state.dry_run_in_observe = $("dryRunObserve").checked;
    paintSafety();
    updateDraft();
  };
  $("persona").oninput = () => { s.state.persona = $("persona").value; updateDraft(); };

  for (const [id, key] of Object.entries(advanced)) {
    $(id).oninput = () => {
      s.state.reply_policy[key] = $(id).valueAsNumber;
      paintSuppression();
      updateDraft();
    };
  }
  $("privateChatEnabled").onchange = () => {
    ensurePrivateChat(s.state).enabled = $("privateChatEnabled").checked;
    paintPrivateChat();
  };
  $("privateWhitelist").oninput = () => {
    ensurePrivateChat(s.state).whitelist = [...new Set($("privateWhitelist").value.split(/[,，\r\n]+/).map((v) => v.trim()).filter(Boolean))];
    paintPrivateChat();
  };
  $("privateWhitelist").onblur = () => {
    $("privateWhitelist").value = ensurePrivateChat(s.state).whitelist.join(", ");
  };
  $("fillBotPeers").onclick = () => {
    const accounts = [...new Set([...s.state.bot_peers.accounts, ...siblingAccounts()])];
    if (accounts.length > 100) return toast("合并后超过 100 个账号，请手动添加。");
    s.state.bot_peers.accounts = accounts;
    $("botPeerAccounts").value = accounts.join(", ");
    paintBotPeers();
  };
  $("botPeerAccounts").oninput = () => {
    ensureBotPeers(s.state).accounts = [...new Set($("botPeerAccounts").value.split(/[,，\s\r\n]+/).map((v) => v.trim()).filter(Boolean))];
    paintBotPeers();
  };
  $("botPeerAccounts").onblur = () => {
    $("botPeerAccounts").value = ensureBotPeers(s.state).accounts.join(", ");
  };
  $("botPeerHourlyLimit").oninput = () => {
    const raw = $("botPeerHourlyLimit").value.trim();
    ensureBotPeers(s.state).hourly_limit = /^\d+$/.test(raw) ? Number(raw) : NaN;
    paintBotPeers();
  };
  $("botPeerCooldownSec").oninput = () => {
    const raw = $("botPeerCooldownSec").value.trim();
    ensureBotPeers(s.state).cooldown_sec = /^\d+$/.test(raw) ? Number(raw) : NaN;
    paintBotPeers();
  };
  $("collect").onchange = () => { s.state.auto_collect.enabled = $("collect").checked; paintTargets(); };
  $("targets").oninput = () => {
    s.state.auto_collect.targets = [...new Set($("targets").value.split(/[,，\r\n]+/).map((v) => v.trim()).filter(Boolean))];
    paintTargets();
  };
  $("targets").onblur = () => { $("targets").value = s.state.auto_collect.targets.join(", "); };

  onSubmit("groupTools", () => {
    const id = $("gid").value.trim();
    if (!validRoomId(id, platform())) {
      return feedback("groupMsg", platform() === "onebot_v11" ? "请输入 5–15 位 QQ 群号，首位不能为 0。" : "会话 ID 格式无效。", "err");
    }
    if (!changeGroup(id, true)) return;
    if (!s.rooms.has(id)) s.rooms.set(id, id);
    $("gid").value = $("groupSearch").value = "";
    rail.paint();
    rail.selectRoom(id);
    $("roomPicker").close();
    toast("已添加会话 " + id + "，保存后生效");
  });

  $("discard").onclick = () => {
    s.state = structuredClone(s.saved);
    s.rooms = new Map(Object.entries(s.groups));
    feedback("groupMsg");
    rail.resetOrder();
    tuning.resetUndo();
    paintRules();
    paintStickers(s);
    toast("已恢复上次保存的设置");
  };

  $("save").onclick = () => {
    if (s.dirty && !$("save").disabled) persist();
  };

  // 即时操作只提交已保存的状态和本次改动，不能顺带发布其他页的草稿。
  async function persist(edit, safetyOnly = false) {
    if (s.saving || s.uploading) {
      toast("请等待当前保存或上传完成");
      return false;
    }
    let ok = false;
    s.saving = true;
    $("save").textContent = "保存中…";
    $("savebar").inert = $("roleActions").inert = true;
    await run(s, $("botView"), null, async () => {
      const draft = structuredClone(edit ? s.saved : s.state);
      if (edit) edit(draft);
      else draft.persona = draft.persona.trim();
      const payload = { ...draft };
      if (!supportsPolicy) {
        delete payload.reply_policy;
        delete payload.group_policies;
      }
      const result = await botApi(s, "/save", { rev: s.rev, state: payload });
      s.rev = result.rev;
      s.groups = result.groups;
      if (edit) edit(s.state);
      else {
        s.rooms = new Map(Object.entries(result.groups));
        s.state.persona = draft.persona;
      }
      s.saved = draft;
      patchRole(s, {
        enabled_group_count: draft.enabled_groups.length,
        live_reply: draft.live_reply,
        dry_run_in_observe: draft.dry_run_in_observe,
      });
      tuning.resetUndo();
      if (safetyOnly) {
        paintSafety();
        tuning.refreshStatus();
      } else if (edit) {
        rail.refreshMarkers();
        paintSuppression();
      } else {
        feedback("groupMsg");
        paintRules();
        toast("设置已保存");
      }
      ok = true;
    });
    if (!current(s)) return false;
    s.saving = $("savebar").inert = $("roleActions").inert = false;
    $("save").textContent = "保存更改";
    updateDraft();
    return ok;
  }

  paintRules();
}
