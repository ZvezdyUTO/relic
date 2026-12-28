export const napOnline = data => Boolean(data.online || data.state === "online");

export function nextNapPollDelay({ data, action = "status", popoverOpen = false, runtimeOnline = false, awaitingLogin = false }) {
  if (action === "quick-login" || ["waiting_confirm", "initializing", "reconnecting"].includes(data.login_phase)) return 700;
  if (!data.configured) return 5000;
  const online = napOnline(data);
  if (popoverOpen && (!online || !runtimeOnline)) return 700;
  if (data.state === "waiting_qr" || awaitingLogin) return 1200;
  if (online && runtimeOnline) return 5000;
  return 1500;
}

export function nextOverviewPollDelay(fastUntil, now = Date.now()) {
  return fastUntil > now ? 600 : 4000;
}
