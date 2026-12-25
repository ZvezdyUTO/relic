"""NapCat WebUI status probe, QR-code login, and quick-login client."""

import asyncio
import base64
import hashlib
import io
import re
import time
from urllib.parse import urlsplit

import httpx
import qrcode
import qrcode.image.svg

QQ_RE = re.compile(r"^[1-9][0-9]{4,14}$")
SAFE_DATA_IMAGE_RE = re.compile(r"^data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")


def render_qr_data_uri(content):
    """Render a QQ login QR URL into a safe data:image/svg+xml;base64 URI for <img>."""
    if not isinstance(content, str):
        return ""
    text = content.strip()
    if not text or len(text) > 2048:
        return ""
    if text.startswith("data:image/"):
        return text if SAFE_DATA_IMAGE_RE.fullmatch(text) else ""
    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


def _safe_error(prefix, exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status:
        return f"{prefix}: HTTP {status}"
    if isinstance(exc, RuntimeError):
        msg = str(exc).strip()[:120]
        return f"{prefix}: {msg}" if msg else f"{prefix}: RuntimeError"
    return f"{prefix}: {type(exc).__name__}"


def _check_http_url(url):
    if not isinstance(url, str) or not url.strip():
        return ""
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("地址格式无效")
    return url.strip().rstrip("/")


class NapCatWebUIClient:
    """Client for NapCat WebUI (status + QR login) and OneBot HTTP status probe."""

    def __init__(self):
        self._creds = {}  # (base_url, token_sha256) -> bearer credential

    async def _onebot_call(self, http_url, access_token, action, timeout=5.0):
        base = _check_http_url(http_url)
        headers = {"Content-Type": "application/json"}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        async with httpx.AsyncClient(
            timeout=timeout, trust_env=False, follow_redirects=False
        ) as client:
            resp = await client.post(f"{base}/{action.lstrip('/')}", json={}, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
        if not isinstance(payload, dict):
            raise RuntimeError("返回格式异常")
        status = payload.get("status")
        retcode = payload.get("retcode")
        if status not in ("ok", "async") or (retcode is not None and retcode not in (0, 1)):
            raise RuntimeError(str(payload.get("message") or payload.get("wording") or "调用失败")[:80])
        return payload.get("data") or {}

    async def _webui_auth(self, base, token, *, force=False):
        if not token:
            return ""
        cache_key = (base, hashlib.sha256(token.encode("utf-8")).hexdigest())
        if not force and cache_key in self._creds:
            return self._creds[cache_key]
        hashed = hashlib.sha256(f"{token}.napcat".encode("utf-8")).hexdigest()
        async with httpx.AsyncClient(
            timeout=8.0, trust_env=False, follow_redirects=False
        ) as client:
            resp = await client.post(f"{base}/api/auth/login", json={"hash": hashed})
            resp.raise_for_status()
            payload = resp.json()
        if not isinstance(payload, dict) or payload.get("code") not in (0, None):
            raise RuntimeError("WebUI Token 校验失败")
        cred = str((payload.get("data") or {}).get("Credential") or "")
        if not cred:
            raise RuntimeError("WebUI 未返回登录凭据")
        self._creds[cache_key] = cred
        return cred

    async def _webui_post(self, webui_url, webui_token, path, body=None):
        base = _check_http_url(webui_url)
        token = (webui_token or "").strip()
        cred = await self._webui_auth(base, token, force=False)
        headers = {"Content-Type": "application/json"}
        if cred:
            headers["Authorization"] = f"Bearer {cred}"
        async with httpx.AsyncClient(
            timeout=8.0, trust_env=False, follow_redirects=False
        ) as client:
            resp = await client.post(
                f"{base}/api/{path.lstrip('/')}", json=body or {}, headers=headers
            )
            data = None
            need_reauth = resp.status_code == 401
            if not need_reauth and resp.status_code == 200:
                data = resp.json()
                # NapCat also reports expired credentials in an HTTP 200 response.
                if isinstance(data, dict) and data.get("code") == -1:
                    message = str(data.get("message", "")).strip().lower()
                    need_reauth = message == "unauthorized" or "token" in message
            if need_reauth and token:
                cred = await self._webui_auth(base, token, force=True)
                headers["Authorization"] = f"Bearer {cred}"
                resp = await client.post(
                    f"{base}/api/{path.lstrip('/')}", json=body or {}, headers=headers
                )
                data = None
            resp.raise_for_status()
            payload = data if data is not None else resp.json()
        if not isinstance(payload, dict):
            raise RuntimeError("WebUI 返回格式异常")
        if payload.get("code") not in (0, None):
            raise RuntimeError(str(payload.get("message") or f"code={payload.get('code')}")[:100])
        return payload.get("data")

    async def probe_status(
        self,
        *,
        webui_url="",
        webui_token="",
        http_url="",
        access_token="",
        cached_self_id="",
    ):
        has_webui = bool((webui_url or "").strip())
        has_http = bool((http_url or "").strip())
        result = {
            "configured": has_webui or has_http,
            "has_webui": has_webui,
            "state": "unconfigured" if not (has_webui or has_http) else "unreachable",
            "online": False,
            "uin": str(cached_self_id or ""),
            "nickname": "",
            "onebot_ok": False,
            "webui_ok": False,
            "qrcode_data_uri": "",
            "has_qrcode": False,
            "login_error": "",
            "quick_accounts": [],
            "checked_at": time.time(),
            "errors": [],
        }
        if not result["configured"]:
            return result

        # 1. Probe OneBot 11 HTTP API if configured (usually only listening after QQ login).
        if has_http:
            try:
                st = await self._onebot_call(http_url, access_token, "get_status", timeout=4.0)
                result["onebot_ok"] = True
                if isinstance(st, dict) and st.get("online"):
                    result["online"] = True
                    result["state"] = "online"
                else:
                    result["state"] = "offline"
                try:
                    info = await self._onebot_call(
                        http_url, access_token, "get_login_info", timeout=4.0
                    )
                    if isinstance(info, dict):
                        if info.get("user_id"):
                            result["uin"] = str(info["user_id"])
                        if info.get("nickname"):
                            result["nickname"] = str(info["nickname"])[:40]
                except Exception:
                    pass
            except Exception as exc:
                result["errors"].append(_safe_error("OneBot", exc))

        # 2. Probe NapCat WebUI for authoritative login state, QR code, and quick-login accounts.
        if has_webui:
            try:
                ws = await self._webui_post(webui_url, webui_token, "QQLogin/CheckLoginStatus") or {}
                result["webui_ok"] = True
                is_login = bool(ws.get("isLogin"))
                is_offline = bool(ws.get("isOffline"))
                qr_raw = str(ws.get("qrcodeurl") or ws.get("qrcode") or "").strip()
                result["login_error"] = str(ws.get("loginError") or "")[:160]
                if is_login and not is_offline:
                    result["online"] = True
                    result["state"] = "online"
                else:
                    result["online"] = False
                    # OneBot ports normally start only after QQ logs in; suppress expected OneBot errors.
                    result["errors"] = [e for e in result["errors"] if not e.startswith("OneBot:")]
                    if not qr_raw:
                        try:
                            qr_data = (
                                await self._webui_post(
                                    webui_url, webui_token, "QQLogin/GetQQLoginQrcode"
                                )
                                or {}
                            )
                            qr_raw = str(
                                qr_data.get("qrcode") or qr_data.get("qrcodeurl") or ""
                            ).strip()
                        except Exception:
                            pass
                    data_uri = render_qr_data_uri(qr_raw)
                    if data_uri:
                        result["qrcode_data_uri"] = data_uri
                        result["has_qrcode"] = True
                        result["state"] = "waiting_qr"
                    else:
                        result["state"] = "offline"
                    try:
                        qlist = await self._webui_post(
                            webui_url, webui_token, "QQLogin/GetQuickLoginListNew"
                        )
                        if isinstance(qlist, list):
                            result["quick_accounts"] = [
                                {
                                    "uin": str(item.get("uin") or "").strip(),
                                    "nickName": str(item.get("nickName") or "").strip()[:40],
                                }
                                for item in qlist[:8]
                                if isinstance(item, dict)
                                and QQ_RE.fullmatch(str(item.get("uin") or "").strip())
                            ]
                    except Exception:
                        pass
            except Exception as exc:
                result["errors"].append(_safe_error("WebUI", exc))

        return result

    async def refresh_qrcode(
        self,
        *,
        webui_url="",
        webui_token="",
        http_url="",
        access_token="",
        cached_self_id="",
    ):
        if not (webui_url or "").strip():
            raise ValueError("未配置 NapCat WebUI 地址")
        try:
            await self._webui_post(webui_url, webui_token, "QQLogin/RefreshQRcode")
            await asyncio.sleep(0.35)
        except Exception:
            pass
        return await self.probe_status(
            webui_url=webui_url,
            webui_token=webui_token,
            http_url=http_url,
            access_token=access_token,
            cached_self_id=cached_self_id,
        )

    async def quick_login(self, *, webui_url="", webui_token="", uin=""):
        if not (webui_url or "").strip():
            raise ValueError("未配置 NapCat WebUI 地址")
        uin = str(uin or "").strip()
        if not QQ_RE.fullmatch(uin):
            raise ValueError("QQ 号格式不正确")
        await self._webui_post(webui_url, webui_token, "QQLogin/SetQuickLogin", {"uin": uin})
        return {"ok": True, "uin": uin}
