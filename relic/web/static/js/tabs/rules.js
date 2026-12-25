import { botApi, current, request, run } from "../api.js";
import { $, button, feedback, formData, node, onSubmit, toast, toggle, validRoomId, validUserId } from "../dom.js";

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

export function initRules(s, { patchRole, refreshNap, refreshJob, navigate, overview, paintStickers, chatHint }) {
  const platform = () => s.bot.platform || "onebot_v11";

  function setMode(live) {
    s.state.live_reply = live;
    $("live").setAttribute("aria-pressed", live);
    $("observe").setAttribute("aria-pressed", !live);
    const pending = s.saved.live_reply !== live;
    const dry = s.state.dry_run_in_observe;
    const text = pending
      ? (live ? "保存后才会正式开口。目前仍在观察。" : "保存后才会停止在会话发言。目前仍允许回复。")
      : (live
          ? "正式开口 · 只在已启用白名单的会话中回复和收集。"
          : (dry
              ? "观察模式（已开启试跑 Trace）· 不外发任何消息，但会执行完整推理并写入「实时追踪」。"
              : "观察模式 · 零消息外发、零推理消耗，仅在白名单会话记录历史与自动收集。"));
    feedback("modeHint", text, live || pending ? "warn" : "good");
    updateDraft();
  }

  function targetError() {
    const targets = s.state.auto_collect.targets;
    if (targets.length > 20) return "最多添加 20 个不同的目标账号";
    if (targets.some((id) => !validUserId(id, platform()))) {
      return platform() === "onebot_v11" ? "QQ 号应为 5–15 位数字，首位不能为 0" : "目标账号 ID 格式无效";
    }
    return "";
  }

  function updateDraft() {
    const pace = s.state.proactive_interval;
    const error = targetError() || (Number.isInteger(pace) && (pace === 0 || (pace >= 30 && pace <= 86400))
      ? "" : "请输入 0 或 30–86400 的整数秒数");
    s.dirty = JSON.stringify(s.saved) !== JSON.stringify(s.state);
    $("savebar").hidden = !s.dirty;
    $("save").disabled = !!error || !!s.saving || !!s.uploading;
    $("discard").disabled = !!s.uploading;
    $("saveHint").textContent = error || (s.uploading ? "正在上传表情包…" : s.saved.live_reply !== s.state.live_reply
      ? s.state.live_reply ? "保存后正式开口" : "保存后进入观察模式" : "保存后应用到 " + s.bot.name);
    $("groupCount").textContent = "已启用 " + s.state.enabled_groups.length + " / " + s.rooms.size;
    $("personaLength").textContent = " · " + s.state.persona.length + " / 600";
    chatHint(s);
  }
  s.updateDraft = updateDraft;

  function paintTargets() {
    const { targets, enabled } = s.state.auto_collect;
    const error = targetError();
    $("collect").checked = enabled;
    $("targetCount").textContent = " · " + targets.length + " / 20";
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

  function paintGroups() {
    const query = $("groupSearch").value.trim().toLowerCase();
    const list = $("groups");
    list.replaceChildren();
    const enabled = new Set(s.state.enabled_groups);
    const rooms = [...s.rooms].sort(([a], [b]) => Number(enabled.has(b)) - Number(enabled.has(a)));
    for (const [id, name] of rooms) {
      if (query && !(id + " " + name).toLowerCase().includes(query)) continue;
      const row = node("div", null, "row item");
      const info = node("div", null, "grow");
      info.append(node("strong", name && name !== id ? name : "会话 " + id), node("small", id));
      const tag = node("span");
      const mark = (on) => {
        tag.className = on ? "tag good" : "tag";
        tag.textContent = on ? "已启用" : "已关闭";
      };
      mark(enabled.has(id));
      const control = toggle("启用会话 " + id, enabled.has(id), (on) => {
        if (!changeGroup(id, on)) control.checked = !on;
        mark(control.checked);
      });
      row.append(info, tag, control);
      list.append(row);
    }
    if (!list.childElementCount) {
      const empty = node("div", null, "empty");
      empty.append(node("strong", query ? "没有匹配的会话" : "暂无会话"),
        node("span", query ? "试试其他名称或 ID" : "连接通道后同步列表，或手动输入群号/会话 ID。"));
      list.append(empty);
    }
    updateDraft();
  }

  function paintRules() {
    const st = s.state;
    for (const id of st.enabled_groups) if (!s.rooms.has(id)) s.rooms.set(id, id);
    $("dryRunObserve").checked = !!st.dry_run_in_observe;
    $("pace").value = [0, 75, 180, 600].includes(st.proactive_interval) ? String(st.proactive_interval) : "custom";
    $("customPace").hidden = $("pace").value !== "custom";
    $("interval").value = st.proactive_interval;
    [$("startHour").value, $("endHour").value] = st.quiet_hours;
    $("persona").value = st.persona;
    $("targets").value = st.auto_collect.targets.join(", ");
    paintTargets();
    paintGroups();
    setMode(st.live_reply);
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
    refreshJob(s);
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
  $("live").onclick = () => setMode(true);
  $("observe").onclick = () => setMode(false);
  $("dryRunObserve").onchange = () => {
    s.state.dry_run_in_observe = $("dryRunObserve").checked;
    setMode(s.state.live_reply);
  };
  $("pace").onchange = () => {
    const custom = $("pace").value === "custom";
    $("customPace").hidden = !custom;
    if (!custom) $("interval").value = $("pace").value;
    $("interval").oninput();
    if (custom) $("interval").focus();
  };
  $("interval").oninput = () => { s.state.proactive_interval = $("interval").valueAsNumber; updateDraft(); };
  $("persona").oninput = () => { s.state.persona = $("persona").value; updateDraft(); };
  $("collect").onchange = () => { s.state.auto_collect.enabled = $("collect").checked; paintTargets(); };
  $("targets").oninput = () => {
    s.state.auto_collect.targets = [...new Set($("targets").value.split(/[,，\r\n]+/).map((v) => v.trim()).filter(Boolean))];
    paintTargets();
  };
  $("targets").onblur = () => { $("targets").value = s.state.auto_collect.targets.join(", "); };
  $("groupSearch").oninput = () => paintGroups();

  onSubmit("groupTools", () => {
    const id = $("gid").value.trim();
    if (!validRoomId(id, platform())) {
      return feedback("groupMsg", platform() === "onebot_v11" ? "请输入 5–15 位 QQ 群号，首位不能为 0。" : "会话 ID 格式无效。", "err");
    }
    if (!changeGroup(id, true)) return;
    if (!s.rooms.has(id)) s.rooms.set(id, id);
    $("gid").value = $("groupSearch").value = "";
    paintGroups();
    $("groups").scrollTop = 0;
    feedback("groupMsg", "已将会话 " + id + " 加入白名单。", "good");
  });

  $("syncGroups").onclick = () => run(s, $("syncGroups"), "groupMsg", async () => {
    feedback("groupMsg", "正在同步会话列表…");
    const data = await botApi(s, "/groups/sync", {});
    for (const [id, name] of Object.entries(data.groups)) s.rooms.set(id, name);
    s.groups = data.groups;
    paintGroups();
    feedback("groupMsg", "已同步 " + data.synced + " 个会话，未更改白名单。", "good");
  });

  $("discard").onclick = () => {
    s.state = structuredClone(s.saved);
    s.rooms = new Map(Object.entries(s.groups));
    feedback("groupMsg");
    paintRules();
    paintStickers(s);
    toast("已恢复上次保存的设置");
  };

  $("save").onclick = async () => {
    if (s.saving || !s.dirty || $("save").disabled) return;
    s.saving = true;
    $("save").textContent = "保存中…";
    $("savebar").inert = $("roleActions").inert = true;
    await run(s, $("botView"), null, async () => {
      const draft = structuredClone(s.state);
      draft.persona = draft.persona.trim();
      const result = await botApi(s, "/save", { rev: s.rev, state: draft });
      s.rev = result.rev;
      s.groups = result.groups;
      s.rooms = new Map(Object.entries(result.groups));
      s.saved = draft;
      s.state.persona = draft.persona;
      patchRole(s, {
        enabled_group_count: draft.enabled_groups.length,
        live_reply: draft.live_reply,
        dry_run_in_observe: draft.dry_run_in_observe,
      });
      feedback("groupMsg");
      paintRules();
      toast("设置已保存");
    });
    if (!current(s)) return;
    s.saving = $("savebar").inert = $("roleActions").inert = false;
    $("save").textContent = "保存更改";
    updateDraft();
  };

  paintRules();
}
