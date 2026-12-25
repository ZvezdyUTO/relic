"""Unified NapCat / OneBot v11 protocol client, message parser, media downloader, and WebUI QR login."""

import asyncio
import base64
import hashlib
import html
import io
import ipaddress
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
import qrcode
import qrcode.image.svg
from websockets.asyncio.client import connect as ws_client_connect
from websockets.exceptions import SecurityError

from media import MAX_IMAGE_BYTES
from registry import QQ_RE, url_origin

DEFAULT_MEDIA_HOST_SUFFIXES = (
    "qpic.cn",
    "qq.com.cn",
    "gtimg.cn",
    "qlogo.cn",
)
CQ_SEG_RE = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]")
SAFE_DATA_IMAGE_RE = re.compile(r"^data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")


class _SameOriginWSConnect(ws_client_connect):
    """Block cross-origin WebSocket redirects so bearer tokens never leak."""

    def process_redirect(self, exc):
        res = super().process_redirect(exc)
        if isinstance(res, str) and url_origin(res) != url_origin(self.uri):
            return SecurityError("cross-origin WebSocket redirect blocked")
        return res


def _allowed_media_suffixes():
    extra = os.getenv("RELIC_MEDIA_HOSTS") or os.getenv("TUNER_MEDIA_HOSTS") or ""
    parts = [s.strip().lower().lstrip(".") for s in re.split(r"[,;\s]+", extra) if s.strip()]
    return DEFAULT_MEDIA_HOST_SUFFIXES + tuple(parts)


async def validate_media_url(url, allowed_http_origin=None):
    """Allow only trusted QQ media hosts (resolving to global IPs) or the configured NapCat HTTP origin."""
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("unsupported media URL scheme")
    host = parsed.hostname.lower()
    if allowed_http_origin and url_origin(url) == allowed_http_origin:
        return True
    if not any(host == suf or host.endswith("." + suf) for suf in _allowed_media_suffixes()):
        raise ValueError(f"untrusted media host: {host}")
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    if not infos:
        raise ValueError("media host resolution failed")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError(f"non-public media IP rejected: {ip}")
    return True


def _unescape_cq(s):
    return (
        html.unescape(s)
        .replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def cq_to_segments(raw):
    """Convert a CQ-code string into OneBot v11 segment dicts."""
    if not isinstance(raw, str):
        return []
    segs = []
    pos = 0
    for m in CQ_SEG_RE.finditer(raw):
        if m.start() > pos:
            segs.append({"type": "text", "data": {"text": _unescape_cq(raw[pos : m.start()])}})
        data = {}
        if m.group(2):
            for kv in m.group(2).split(","):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    data[k.strip()] = _unescape_cq(v)
        segs.append({"type": m.group(1), "data": data})
        pos = m.end()
    if pos < len(raw):
        segs.append({"type": "text", "data": {"text": _unescape_cq(raw[pos:])}})
    return segs


@dataclass
class ParsedMessage:
    text: str
    mentioned_me: bool = False
    other_mention: bool = False
    reply_id: str | None = None
    files: list[tuple[str, str]] = field(default_factory=list)
    is_card_share: bool = False
    has_media: bool = False


def parse_onebot_message(message, self_id="", bot_name="机器人"):
    """Normalize an OneBot v11 message (array segments or CQ string)."""
    if isinstance(message, list):
        segs = message
    elif isinstance(message, str):
        segs = cq_to_segments(message)
    else:
        segs = []

    parts = []
    files = []
    mentioned_me = False
    mentioned_other = False
    reply_id = None
    is_card_share = False
    has_media = False
    self_str = str(self_id or "")

    for seg in segs:
        if not isinstance(seg, dict):
            continue
        stype = seg.get("type")
        data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
        if stype == "text":
            parts.append(str(data.get("text") or ""))
        elif stype == "at":
            qq = str(data.get("qq") or "")
            if qq == "all":
                parts.append(" @全体成员 ")
            elif self_str and qq == self_str:
                mentioned_me = True
                parts.append(f" {bot_name} ")
            else:
                mentioned_other = True
                label = str(data.get("name") or qq or "群友")
                parts.append(f" @{label} ")
        elif stype == "reply":
            rid = data.get("id")
            if rid is not None and str(rid).strip():
                reply_id = str(rid).strip()
        elif stype == "image":
            has_media = True
            sub_type = str(data.get("subType") or data.get("sub_type") or "")
            kind = "sticker" if sub_type == "1" else "image"
            ref = str(data.get("url") or data.get("file") or "").strip()
            if ref and len(files) < 3:
                files.append((kind, ref))
            parts.append("[表情包]" if kind == "sticker" else "[图片]")
        elif stype == "mface":
            has_media = True
            ref = str(data.get("url") or "").strip()
            if ref and len(files) < 3:
                files.append(("sticker", ref))
            summary = str(data.get("summary") or "").strip()
            parts.append(summary if summary else "[表情包]")
        elif stype == "face":
            has_media = True
            fid = str(data.get("id") or "")
            parts.append(f"[QQ表情{fid}]" if fid else "[表情]")
        elif stype in ("json", "xml", "share", "music"):
            is_card_share = True
            has_media = True
            parts.append("[卡片分享]")
        elif stype == "forward":
            has_media = True
            parts.append("[转发聊天记录]")
        elif stype == "record":
            has_media = True
            parts.append("[语音]")
        elif stype == "video":
            has_media = True
            parts.append("[视频]")
        elif stype == "file":
            has_media = True
            parts.append("[文件]")
        else:
            has_media = True

    text = " ".join("".join(parts).split()).strip()[:2000]
    if not text and mentioned_me:
        text = bot_name or "[@你]"
    return ParsedMessage(
        text=text,
        mentioned_me=mentioned_me,
        other_mention=mentioned_other and not mentioned_me,
        reply_id=reply_id,
        files=files,
        is_card_share=is_card_share,
        has_media=has_media,
    )


class OneBotBridge:
    """Forward OneBot v11 WebSocket client + HTTP fallback RPC."""

    def __init__(
        self,
        ws_url,
        *,
        http_url="",
        access_token="",
        on_event=None,
        on_status=None,
        on_connected=None,
        verify_connection=None,
    ):
        self.ws_url = ws_url
        self.http_url = http_url.rstrip("/") if http_url else ""
        self.access_token = access_token or ""
        self.on_event = on_event
        self.on_status = on_status
        self.on_connected = on_connected
        self.verify_connection = verify_connection
        self._ws = None
        self._conn_pending = {}
        self._stop = asyncio.Event()
        self._loop = None

    @property
    def connected(self):
        return self._ws is not None

    def _set_status(self, text):
        if self.on_status:
            try:
                self.on_status(text)
            except Exception:
                pass

    def _headers(self):
        return {"Authorization": f"Bearer {self.access_token}"} if self.access_token else {}

    async def _call_on_ws(self, ws, pending, action, params=None, timeout=15):
        echo = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        pending[echo] = fut
        try:
            await ws.send(json.dumps({"action": action, "params": params or {}, "echo": echo}))
            resp = await asyncio.wait_for(fut, timeout=timeout)
            if isinstance(resp, dict) and resp.get("status") in ("ok", "async"):
                return resp.get("data")
            retcode = resp.get("retcode") if isinstance(resp, dict) else None
            raise RuntimeError(f"OneBot API {action} failed ({retcode})")
        finally:
            pending.pop(echo, None)

    async def _call_http(self, action, params=None, timeout=15):
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            r = await client.post(
                f"{self.http_url}/{action}",
                json=params or {},
                headers=self._headers(),
            )
            r.raise_for_status()
            resp = r.json()
            if isinstance(resp, dict) and resp.get("status") in ("ok", "async"):
                return resp.get("data")
            retcode = resp.get("retcode") if isinstance(resp, dict) else None
            raise RuntimeError(f"OneBot HTTP API {action} failed ({retcode})")

    async def call_api(self, action, params=None, timeout=15):
        params = params or {}
        ws = self._ws
        if ws is not None:
            pending = self._conn_pending.get(ws)
            if pending is not None:
                return await self._call_on_ws(ws, pending, action, params, timeout=timeout)
        if self.http_url:
            if self.verify_connection is not None and action != "get_login_info":
                ok = await self.verify_connection(self._call_http)
                if not ok:
                    raise PermissionError("OneBot HTTP QQ 账号校验失败")
            return await self._call_http(action, params, timeout=timeout)
        raise ConnectionError("OneBot WebSocket 尚未连接")

    async def _handle_ws(self, ws):
        pending = {}
        self._conn_pending[ws] = pending
        verified = self.verify_connection is None
        buffered_events = []

        async def _run_verify():
            nonlocal verified

            async def probe(action, params=None, timeout=10):
                return await self._call_on_ws(ws, pending, action, params, timeout=timeout)

            try:
                ok = await self.verify_connection(probe)
            except Exception as exc:
                print("connection verification error:", type(exc).__name__)
                ok = False
            if not ok or self._stop.is_set():
                try:
                    await ws.close(1008, "identity mismatch")
                except Exception:
                    pass
                return
            prev = self._ws
            self._ws = ws
            if prev is not None and prev is not ws:
                try:
                    await prev.close(1000, "replaced")
                except Exception:
                    pass
            if self._ws is not ws or self._stop.is_set():
                return
            self._set_status("已连接")
            if self.on_connected and not self._stop.is_set():
                asyncio.create_task(self._safe_on_connected())
            if self.on_event and not self._stop.is_set():
                while buffered_events:
                    if self._ws is not ws or self._stop.is_set():
                        break
                    ev = buffered_events.pop(0)
                    try:
                        self.on_event(ev)
                    except Exception as exc:
                        print("event handler error:", type(exc).__name__)
            buffered_events.clear()
            verified = True

        if verified:
            prev = self._ws
            self._ws = ws
            if prev is not None and prev is not ws:
                try:
                    await prev.close(1000, "replaced")
                except Exception:
                    pass
            self._set_status("已连接")
            if self.on_connected and not self._stop.is_set():
                asyncio.create_task(self._safe_on_connected())
            verify_task = None
        else:
            verify_task = asyncio.create_task(_run_verify())

        try:
            async for raw in ws:
                if self._stop.is_set() or (verified and self._ws is not ws):
                    break
                if not isinstance(raw, str):
                    continue
                try:
                    data = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                echo = data.get("echo")
                if echo and echo in pending:
                    fut = pending.get(echo)
                    if fut and not fut.done():
                        fut.set_result(data)
                    continue
                if data.get("post_type") and self.on_event and not self._stop.is_set():
                    if not verified:
                        if len(buffered_events) < 32:
                            buffered_events.append(data)
                        continue
                    try:
                        self.on_event(data)
                    except Exception as exc:
                        print("event handler error:", type(exc).__name__)
        finally:
            if verify_task and not verify_task.done():
                verify_task.cancel()
            buffered_events.clear()
            self._conn_pending.pop(ws, None)
            if self._ws is ws:
                self._ws = None
            for fut in list(pending.values()):
                if not fut.done():
                    fut.set_exception(ConnectionError("WebSocket disconnected"))
            pending.clear()

    async def _safe_on_connected(self):
        try:
            await self.on_connected()
        except Exception as exc:
            print("on_connected error:", type(exc).__name__)

    async def run(self):
        self._loop = asyncio.get_running_loop()
        backoff = 1.5
        while not self._stop.is_set():
            try:
                self._set_status("连接中")
                async with _SameOriginWSConnect(
                    self.ws_url,
                    additional_headers=self._headers(),
                    proxy=None,
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=16 * 1024 * 1024,
                ) as ws:
                    backoff = 1.5
                    if self._stop.is_set():
                        await ws.close(1000, "stopping")
                        break
                    await self._handle_ws(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._stop.is_set():
                    print("OneBot WS connect error:", type(exc).__name__)
            if not self._stop.is_set():
                self._set_status("重连中")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                except TimeoutError:
                    pass
                backoff = min(backoff * 1.8, 30.0)

    def stop(self):
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                asyncio.get_running_loop().create_task(ws.close(1000, "stopping"))
            except RuntimeError:
                if self._loop and self._loop.is_running():
                    asyncio.run_coroutine_threadsafe(ws.close(1000, "stopping"), self._loop)


class OneBotSender:
    """High-level QQ actions backed by OneBotBridge + local sticker files."""

    def __init__(self, bridge, stickers_dir):
        self.bridge = bridge
        self.stickers_dir = Path(stickers_dir)
        self.stickers = {}

    async def __call__(self, chat_type, chat_id, action, line=None, index=0):
        kind = action["action"]
        segments = []
        if kind == "sticker":
            ref = self.stickers.get(action["id"], "")
            if not ref:
                raise ValueError("sticker asset missing")
            local_file = self.stickers_dir / ref
            if local_file.is_file():
                file_arg = "base64://" + base64.b64encode(local_file.read_bytes()).decode("ascii")
            else:
                file_arg = ref
            segments.append({"type": "image", "data": {"file": file_arg, "subType": 1}})
        else:
            if kind == "quote_reply" and index == 0 and action.get("target"):
                segments.append({"type": "reply", "data": {"id": str(action["target"])}})
            segments.append({"type": "text", "data": {"text": line or ""}})

        if chat_type == "private":
            data = await self.bridge.call_api(
                "send_private_msg", {"user_id": int(chat_id), "message": segments}
            )
        else:
            data = await self.bridge.call_api(
                "send_group_msg", {"group_id": int(chat_id), "message": segments}
            )
        mid = data.get("message_id") if isinstance(data, dict) else None
        return str(mid) if mid is not None else f"sent:{uuid.uuid4().hex[:12]}"

    async def get_group_list(self):
        data = await self.bridge.call_api("get_group_list")
        if not isinstance(data, list):
            return []
        rooms = []
        for item in data:
            if isinstance(item, dict) and item.get("group_id") is not None:
                gid = str(item["group_id"])
                name = str(item.get("group_name") or gid).strip() or gid
                rooms.append((gid, name))
        return rooms

    async def lookup_message(self, chat, mid, *, self_id="", bot_name="机器人", owner=None):
        """Fetch a quoted message via NapCat get_msg and verify it belongs to this conversation."""
        try:
            arg = int(mid)
        except (TypeError, ValueError):
            arg = str(mid)
        data = await self.bridge.call_api("get_msg", {"message_id": arg}, timeout=5)
        if not isinstance(data, dict):
            return None
        chat_str = str(chat or "")
        msg_type = data.get("message_type")
        if chat_str.startswith("private:"):
            peer = chat_str.split(":", 1)[1]
            uid = str(data.get("user_id") or "")
            tid = str(data.get("target_id") or "")
            if msg_type != "private" or peer not in (uid, tid):
                return None
        else:
            gid = str(data.get("group_id") or "")
            if msg_type != "group" or gid != chat_str:
                return None
        uid = str(data.get("user_id") or "")
        sender = data.get("sender") if isinstance(data.get("sender"), dict) else {}
        if self_id and uid == str(self_id):
            speaker = "机器人"
        elif owner and uid == str(owner):
            speaker = "本人"
        else:
            nick = str(sender.get("card") or sender.get("nickname") or "").strip()[:16]
            if not nick or nick in ("机器人", "本人") or nick.startswith(("机器人", "本人")):
                speaker = ("群友" + uid[-4:]) if uid else "群友"
            else:
                speaker = nick
        parsed = parse_onebot_message(
            data.get("message") if data.get("message") is not None else data.get("raw_message"),
            self_id=self_id,
            bot_name=bot_name,
        )
        return {
            "mid": str(data.get("message_id") or mid),
            "uid": uid,
            "speaker": speaker,
            "text": parsed.text,
            "files": parsed.files,
            "ts": int(data.get("time") or 0),
        }

    async def lookup(self, chat, mid):
        info = await self.lookup_message(chat, mid)
        return info["files"] if info else []

    async def download(self, mid, kind, resource):
        if not isinstance(resource, str) or not resource:
            return b""
        url = resource
        if not url.startswith(("http://", "https://")):
            try:
                info = await self.bridge.call_api("get_image", {"file": resource})
                if isinstance(info, dict):
                    url = str(info.get("url") or info.get("file") or "")
            except Exception:
                return b""
        if not url.startswith(("http://", "https://")):
            return b""
        allowed_http_origin = url_origin(self.bridge.http_url) if self.bridge.http_url else None
        async with httpx.AsyncClient(timeout=12, follow_redirects=False, trust_env=False) as client:
            cur_url = url
            for _ in range(4):
                await validate_media_url(cur_url, allowed_http_origin=allowed_http_origin)
                async with client.stream("GET", cur_url) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location")
                        if not loc:
                            raise ValueError("redirect missing location")
                        cur_url = urljoin(cur_url, loc)
                        continue
                    resp.raise_for_status()
                    chunks = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_IMAGE_BYTES:
                            raise ValueError("image exceeds size limit")
                        chunks.append(chunk)
                    return b"".join(chunks)
            raise ValueError("too many media redirects")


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
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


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
    """Client for NapCat WebUI (status + QR login + quick login) and OneBot HTTP status probe."""

    def __init__(self):
        self._creds = {}

    async def _onebot_call(self, http_url, access_token, action, timeout=5.0):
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

    async def _webui_auth(self, base, token, *, force=False):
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

    async def _webui_post(self, webui_url, webui_token, path, body=None):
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
                qr_raw = str(ws.get("qrcodeurl") or ws.get("qrcode") or "").strip()
                result["login_error"] = str(ws.get("loginError") or "")[:160]
                if is_login and not is_offline:
                    result["online"] = True
                    result["state"] = "online"
                else:
                    result["online"] = False
                    result["errors"] = [e for e in result["errors"] if not e.startswith("OneBot:")]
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
                    else:
                        result["state"] = "offline"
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
                                and QQ_RE.fullmatch(str(item.get("uin") or "").strip())
                            ]
                    except Exception:
                        pass
            except Exception as exc:
                result["errors"].append(_safe_error("WebUI", exc))

        return result

    async def refresh_qrcode(self, *, webui_url="", webui_token="", http_url="", access_token="", cached_self_id=""):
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

    async def fetch_group_list(self, *, http_url="", access_token="", expected_self_id=""):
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
        rooms = []
        for item in data:
            if isinstance(item, dict) and item.get("group_id") is not None:
                gid = str(item["group_id"])
                name = str(item.get("group_name") or gid).strip() or gid
                rooms.append((gid, name))
        return rooms
