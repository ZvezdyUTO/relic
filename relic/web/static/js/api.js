import { $, dataUrl, feedback, toast } from "./dom.js";

export const tokenKey = "relic.admin";
let authPending = null;
export let authCancelled = false;
export function resetAuthCancelled() { authCancelled = false; }

let activeSession = null;
let panelLoadSeq = 0;

export function setActiveSession(s) {
  activeSession = s;
}
export function getActiveSession() {
  return activeSession;
}
export function nextSeq() {
  return ++panelLoadSeq;
}
export const current = (s) => s === activeSession && s.seq === panelLoadSeq;

export function check(s) {
  if (s && !current(s)) throw new DOMException("视图已切换", "AbortError");
}

export function authenticate() {
  if (authPending) return authPending;
  authPending = new Promise((resolve) => {
    const dialog = $("auth");
    $("adminToken").value = "";
    feedback("authError");
    dialog.onclose = () => {
      const ok = dialog.returnValue === "verified";
      authCancelled = !ok;
      $("adminToken").value = "";
      authPending = null;
      resolve(ok);
    };
    dialog.returnValue = "";
    dialog.showModal();
  });
  return authPending;
}

export function initAuthDialog() {
  $("cancelAuth").onclick = () => $("auth").close();
  $("auth").oncancel = (e) => { if ($("authForm").inert) e.preventDefault(); };
  $("authForm").onsubmit = async (e) => {
    e.preventDefault();
    const token = $("adminToken").value.trim();
    if (!token) return;
    $("authForm").inert = true;
    try {
      const res = await fetch("/api/overview", {
        headers: { "X-Admin-Token": token }, cache: "no-store", redirect: "error",
      });
      if (!res.ok) throw Error(res.status === 401 ? "令牌不正确，请重试。" : "验证失败，请检查服务状态。");
      sessionStorage.setItem(tokenKey, token);
      $("auth").close("verified");
    } catch (err) {
      feedback("authError", err.message, "err");
    } finally {
      $("authForm").inert = false;
    }
  };
}

export async function request(path, { body, method, scope, image = false, onHeaders, promptAuth = true } = {}) {
  check(scope);
  const headers = {};
  const token = sessionStorage.getItem(tokenKey);
  if (token) headers["X-Admin-Token"] = token;
  const options = {
    method: method || (body === undefined ? "GET" : "POST"),
    headers,
    cache: "no-store",
    redirect: "error",
    signal: scope?.controller.signal,
  };
  if (options.method !== "GET") {
    headers["X-Relic"] = "1";
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body ?? {});
  }
  let res = await fetch("/api/" + path, options);
  if (res.status === 401 && promptAuth) {
    check(scope);
    if (sessionStorage.getItem(tokenKey) === token && !(await authenticate())) {
      throw Error("需要管理令牌才能访问控制台");
    }
    check(scope);
    headers["X-Admin-Token"] = sessionStorage.getItem(tokenKey) || "";
    res = await fetch("/api/" + path, options);
  }
  onHeaders?.(res.headers);
  const data = image && res.ok ? await dataUrl(await res.blob()) : await res.json().catch(() => null);
  check(scope);
  if (!res.ok || !data) {
    throw Object.assign(Error(data?.error || data?.detail || "请求失败 · HTTP " + res.status), { status: res.status });
  }
  return data;
}

export function botApi(s, endpoint, body, method) {
  return request(s.path + endpoint, { scope: s, body, method });
}

export async function run(s, control, output, fn) {
  if (!current(s) || control?.inert) return;
  if (control) control.inert = true;
  if (output) feedback(output);
  try {
    await fn();
  } catch (e) {
    if (current(s)) output ? feedback(output, e.message, "err") : toast(e.message);
  } finally {
    if (control) control.inert = false;
  }
}
