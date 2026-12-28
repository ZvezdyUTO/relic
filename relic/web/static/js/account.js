import { botApi, current } from "./api.js";
import { confirmAction } from "./controls.js";
import { $, feedback, toast } from "./dom.js";

const isQQ = bot => bot.platform === "onebot_v11";
const unbindLabel = bot => isQQ(bot) ? "解绑 QQ" : "解绑账号";
const paused = bot => typeof bot.account_unbound === "boolean"
  ? bot.account_unbound : (!bot.active && !bot.self_id && bot.status === "已解绑账号");

export function showGatewayAccount(s, data) {
  s.gatewayUin = data?.online && data.uin ? String(data.uin) : "";
  paintUnboundHint(s);
}

function paintUnboundHint(s) {
  if (!paused(s.bot)) return;
  const hint = !isQQ(s.bot)
    ? "配置好新账号的 Webhook 推送后点击重新连接即可重新绑定。"
    : s.gatewayUin
      ? `网关当前在线账号为 ${s.gatewayUin}，如需换号请先在网关切换或退出原账号。确认目标账号无误后点击重新连接即可绑定。`
      : "重启本机网关扫码或切换外部网关账号后，点击重新连接即可绑定新账号。";
  $("napUnboundText").textContent = "角色已解绑并暂停连接。" + hint;
}

function paintAccount(s) {
  const bound = Boolean(s.bot.self_id);
  for (const id of ["unbindAccount", "napUnbind"]) {
    $(id).hidden = !bound;
    $(id).textContent = unbindLabel(s.bot);
  }
  $("editForm").elements.self_id.readOnly = bound;
  $("napUnbound").hidden = $("unboundConnHint").hidden = !paused(s.bot);
  $("autoConnHint").hidden = paused(s.bot);
  paintUnboundHint(s);
}

// 连接草稿始终沿用填表时的版本，轮询只能纠正已变更的绑定账号。
export function applyBotPatch(s, patch) {
  const { self_id, active, account_unbound, status, config_rev } = s.bot;
  Object.assign(s.bot, patch);
  if (self_id !== s.bot.self_id || config_rev !== s.bot.config_rev) {
    if (!s.connectionDirty) s.fillConnection();
    else if (self_id !== s.bot.self_id) $("editForm").elements.self_id.value = s.bot.self_id || "";
  }
  if (self_id === s.bot.self_id && Boolean(active) === Boolean(s.bot.active)
      && account_unbound === s.bot.account_unbound && status === s.bot.status) return;
  if (!s.bot.active) feedback("groupSync");
  for (const id of ["napError", "editMsg"]) {
    if (!$(id).classList.contains("err")) feedback(id);
  }
  paintAccount(s);
}

function unboundMessage(bot, res) {
  let next;
  if (!isQQ(bot)) next = "请配置新账号的 Webhook 推送后再重连。";
  else if (res.napcat?.local && res.napcat.stopped) next = "本机网关已停止，请重启网关扫码后再重连。";
  else if (res.napcat?.local) next = "请检查本机网关是否已退出原账号。如使用外部网关，请先切号再重连。";
  else next = "请先在外部网关切换或退出原账号，再重新连接。";
  return [`已${unbindLabel(bot)}，全局保险已开启。`, res.napcat_warning, next].filter(Boolean).join(" ");
}

function notifyAccount(message, tone) {
  feedback("editMsg", message, tone);
  feedback("napError", message, tone);
  toast(message);
}

export function initAccount(s, { patchRole, overview, refreshNap }) {
  paintAccount(s);

  function busy() {
    if (!s.saving && !s.groupSaving && !s.napBusy && !$("editForm").inert && !$("webForm").inert) return false;
    toast("正在保存或操作网关，请稍候");
    return true;
  }

  async function changeAccount(unbind) {
    if (!current(s) || busy()) return;
    const expected = s.bot.self_id;
    if (unbind) {
      if (!expected) return;
      const label = unbindLabel(s.bot);
      const message = [
        `将从角色「${s.bot.name}」${label} ${expected}。角色本身、语料、人格、记忆、表情包与所有群聊和私聊规则都会完整保留。`,
        "将立即断开连接并自动开启全局保险，防止换绑新账号前误发消息。",
        isQQ(s.bot) && "若使用本机 NapCat，还会清除自动登录配置并停止该角色的本机网关进程。",
      ].filter(Boolean).join("\n\n");
      if (!await confirmAction(message, {
        title: label + "，保留角色",
        confirmLabel: "确认解绑", signal: s.controller.signal,
      }) || !current(s) || busy()) return;
      if (s.bot.self_id !== expected) return toast("绑定账号已变更，请刷新后重试");
    } else if (!paused(s.bot)) return;

    feedback("napError");
    feedback("editMsg");
    // 使操作开始前的网关查询失效，避免旧响应提前释放 napBusy。
    clearTimeout(s.napTimer);
    s.napSeq++;
    s.saving = s.napBusy = $("botView").inert = $("roleActions").inert = true;
    try {
      const res = unbind
        ? await botApi(s, "/unbind", { expected_self_id: expected })
        : await botApi(s, "/connect", {});
      if (!current(s)) return;
      const revision = typeof res.config_rev === "number" ? { config_rev: res.config_rev } : {};
      if (unbind) {
        if (res.napcat?.stopped) s.gatewayUin = "";
        patchRole(s, {
          account_unbound: true,
          self_id: "", active: false, connected: false, online: false, status: "已解绑账号", live_reply: false,
        });
        let synced;
        try {
          synced = await s.syncAfterAccountChange?.();
        } catch {
          // 解绑已生效。保留旧 rev 与旧 connectionConfigRev，让下次保存仍能发现其他页面的修改。
        }
        if (!current(s)) return;
        if (!synced) {
          s.saved.live_reply = s.state.live_reply = false;
          s.refreshSafety();
        }
      } else {
        patchRole(s, { ...revision, account_unbound: Boolean(res.account_unbound), active: true, status: res.status });
      }
      const message = unbind ? unboundMessage(s.bot, res) : "正在重新连接，请确认目标账号。";
      notifyAccount(message, res.napcat_warning ? "warn" : "good");
    } catch (error) {
      if (current(s)) notifyAccount(error.message, "err");
    } finally {
      if (current(s)) {
        s.saving = s.napBusy = $("botView").inert = $("roleActions").inert = false;
        s.updateDraft();
        refreshNap(s);
        overview();
      }
    }
  }

  $("unbindAccount").onclick = $("napUnbind").onclick = () => changeAccount(true);
  $("reconnectRole").onclick = () => changeAccount(false);
}
