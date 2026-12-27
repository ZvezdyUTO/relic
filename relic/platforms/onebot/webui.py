"""NapCat WebUI login controller (QR SVG rendering, quick login) and OneBot HTTP status prober."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
import qrcode
import qrcode.image.svg

from relic.domain.settings import QQ_ID_RE

SAFE_DATA_IMAGE_RE = re.compile(r"^data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")


def render_qr_data_uri(content: Any) -> str:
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
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _safe_error(prefix: str, exc: BaseException) -> str:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status:
        return f"{prefix}: HTTP {status}"
    if isinstance(exc, RuntimeError):
        msg = str(exc).strip()[:120]
        return f"{prefix}: {msg}" if msg else f"{prefix}: RuntimeError"
    return f"{prefix}: {type(exc).__name__}"


def _check_http_url(url: Any) -> str:
    if not isinstance(url, str) or not url.strip():
        return ""
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("地址格式无效")
    return url.strip().rstrip("/")


class NapCatWebUIClient:
    """Client for NapCat WebUI (status + QR login + quick login) and OneBot HTTP status probe."""

    def __init__(self) -> None:
        self._creds: dict[tuple[str, str], str] = {}

    async def _onebot_call(
        self,
        http_url: str,
        access_token: str,
        action: str,
        timeout: float = 5.0,
    ) -> Any:
        base = _check_http_url(http_url)
        headers = {"Content-Type": "application/json"}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            resp = await client.post(f"{base}/{action.lstrip('/')}", json={}, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
        if not isinstance(payload, dict):
            raise RuntimeError("返回格式异常")
        status = payload.get("status")
        retcode = payload.get("retcode")
        if status not in ("ok", "async") or (retcode is not None and retcode not in (0, 1)):
            raise RuntimeError(f"OneBot retcode={retcode}")
        return payload.get("data") or {}

    async def _webui_auth(self, base: str, token: str, *, force: bool = False) -> str:
        if not token:
            return ""
        cache_key = (base, hashlib.sha256(token.encode("utf-8")).hexdigest())
        if not force and cache_key in self._creds:
            return self._creds[cache_key]
        hashed = hashlib.sha256(f"{token}.napcat".encode("utf-8")).hexdigest()
        async with httpx.AsyncClient(timeout=8.0, trust_env=False, follow_redirects=False) as client:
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

    async def _webui_post(
        self,
        webui_url: str,
        webui_token: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> Any:
        base = _check_http_url(webui_url)
        token = (webui_token or "").strip()
        cred = await self._webui_auth(base, token, force=False)
        headers = {"Content-Type": "application/json"}
        if cred:
            headers["Authorization"] = f"Bearer {cred}"
        async with httpx.AsyncClient(timeout=8.0, trust_env=False, follow_redirects=False) as client:
            resp = await client.post(f"{base}/api/{path.lstrip('/')}", json=body or {}, headers=headers)
            data = None
            need_reauth = resp.status_code == 401
            if not need_reauth and resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and data.get("code") == -1:
                    msg = str(data.get("message", "")).strip().lower()
                    need_reauth = msg == "unauthorized" or "token" in msg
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
            raise RuntimeError(f"WebUI code={payload.get('code')}")
        return payload.get("data")

    async def probe_status(
        self,
        *,
        webui_url: str = "",
        webui_token: str = "",
        http_url: str = "",
        access_token: str = "",
        cached_self_id: str = "",
    ) -> dict[str, Any]:
        has_webui = bool((webui_url or "").strip())
        has_http = bool((http_url or "").strip())
        result: dict[str, Any] = {
            "platform": "onebot_v11",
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
            "can_login": False,
            "login_error": "",
            "quick_accounts": [],
            "checked_at": time.time(),
            "errors": [],
        }
        if not result["configured"]:
            return result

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
                    info = await self._onebot_call(http_url, access_token, "get_login_info", timeout=4.0)
                    if isinstance(info, dict):
                        if info.get("user_id"):
                            result["uin"] = str(info["user_id"])
                        if info.get("nickname"):
                            result["nickname"] = str(info["nickname"])[:40]
                except Exception:
                    pass
            except Exception as exc:
                result["errors"].append(_safe_error("OneBot", exc))

        if has_webui:
            try:
                ws = await self._webui_post(webui_url, webui_token, "QQLogin/CheckLoginStatus") or {}
                result["webui_ok"] = True
                is_login = bool(ws.get("isLogin"))
                is_offline = bool(ws.get("isOffline"))
                phase = str(ws.get("loginPhase") or "").strip()
                result["login_error"] = str(ws.get("loginError") or "")[:160]
                if is_login and not is_offline:
                    result["online"] = True
                    result["state"] = "online"
                else:
                    result["online"] = False
                    result["errors"] = [e for e in result["errors"] if not e.startswith("OneBot:")]
                    result["state"] = "offline"
                    # CheckLoginStatus retains the last QR even after login or disconnection.
                    # Only the QR phase (or an older WebUI with no phase) accepts a new login.
                    if is_offline:
                        result["login_error"] = "QQ 登录已离线，请等待网关恢复连接。"
                        return result
                    if phase and phase != "waiting_qrcode":
                        if not result["login_error"]:
                            result["login_error"] = "QQ 正在确认登录状态，请稍候。"
                        return result
                    result["can_login"] = True
                    qr_raw = str(ws.get("qrcodeurl") or ws.get("qrcode") or "").strip()
                    if not qr_raw:
                        try:
                            qr_data = (
                                await self._webui_post(webui_url, webui_token, "QQLogin/GetQQLoginQrcode")
                                or {}
                            )
                            qr_raw = str(qr_data.get("qrcode") or qr_data.get("qrcodeurl") or "").strip()
                        except Exception:
                            pass
                    data_uri = render_qr_data_uri(qr_raw)
                    if data_uri:
                        result["qrcode_data_uri"] = data_uri
                        result["has_qrcode"] = True
                        result["state"] = "waiting_qr"
                    try:
                        qlist = await self._webui_post(webui_url, webui_token, "QQLogin/GetQuickLoginListNew")
                        if isinstance(qlist, list):
                            result["quick_accounts"] = [
                                {
                                    "uin": str(item.get("uin") or "").strip(),
                                    "nickName": str(item.get("nickName") or "").strip()[:40],
                                }
                                for item in qlist[:8]
                                if isinstance(item, dict)
                                and QQ_ID_RE.fullmatch(str(item.get("uin") or "").strip())
                            ]
                    except Exception:
                        pass
            except Exception as exc:
                result["errors"].append(_safe_error("WebUI", exc))

        return result

    async def stalled_login(self, url: str, token: str, uid: str) -> bool:
        if not uid or await self._webui_post(url, token, "QQLogin/GetQuickLoginQQ") != uid:
            return False
        status = await self._webui_post(url, token, "QQLogin/CheckLoginStatus")
        return (
            isinstance(status, dict) and status.get("loginPhase") == "ready"
            and status.get("isOffline") is True and status.get("isLogin") is False
        )

    async def restart_login_worker(self, url: str, token: str) -> None:
        await self._webui_post(url, token, "QQLogin/RestartNapCat")

    async def refresh_qrcode(
        self,
        *,
        webui_url: str = "",
        webui_token: str = "",
        http_url: str = "",
        access_token: str = "",
        cached_self_id: str = "",
    ) -> dict[str, Any]:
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

    async def quick_login(
        self,
        *,
        webui_url: str = "",
        webui_token: str = "",
        uin: str = "",
    ) -> dict[str, Any]:
        if not (webui_url or "").strip():
            raise ValueError("未配置 NapCat WebUI 地址")
        uin_clean = str(uin or "").strip()
        if not QQ_ID_RE.fullmatch(uin_clean):
            raise ValueError("QQ 号格式不正确")
        await self._webui_post(webui_url, webui_token, "QQLogin/SetQuickLogin", {"uin": uin_clean})
        return {"ok": True, "uin": uin_clean}

    async def fetch_group_list(
        self,
        *,
        http_url: str = "",
        access_token: str = "",
        expected_self_id: str = "",
    ) -> list[tuple[str, str]]:
        if not (http_url or "").strip():
            return []
        if expected_self_id:
            info = await self._onebot_call(http_url, access_token, "get_login_info", timeout=5.0)
            uid = str(info.get("user_id") or "") if isinstance(info, dict) else ""
            if not uid or uid != str(expected_self_id):
                raise PermissionError("OneBot HTTP 账号与角色绑定不一致")
        data = await self._onebot_call(http_url, access_token, "get_group_list", timeout=6.0)
        if not isinstance(data, list):
            return []
        rooms: list[tuple[str, str]] = []
        for item in data:
            if isinstance(item, dict) and item.get("group_id") is not None:
                gid = str(item["group_id"])
                name = str(item.get("group_name") or gid).strip() or gid
                rooms.append((gid, name))
        return rooms
