"""OneBot v11 / NapCat protocol bridge (forward WS client, reverse WS server, API calls, media)."""

import asyncio
import base64
import hmac
import html
import ipaddress
import json
import os
import re
import socket
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
import websockets
from websockets.asyncio.client import connect as ws_client_connect
from websockets.exceptions import SecurityError

from engine import FACE_TO_EMOJI, QQ_EMOJI
from media import MAX_IMAGE_BYTES
from registry import is_loopback_host, url_origin

DEFAULT_MEDIA_HOST_SUFFIXES = (
    "qpic.cn",
    "qq.com.cn",
    "gtimg.cn",
    "qlogo.cn",
)


class _SameOriginWSConnect(ws_client_connect):
    """WebSocket client connector that blocks cross-origin redirects to protect bearer tokens."""

    def process_redirect(self, exc):
        res = super().process_redirect(exc)
        if isinstance(res, str):
            if url_origin(res) != url_origin(self.uri):
                return SecurityError("cross-origin WebSocket redirect blocked")
        return res


def _allowed_media_suffixes():
    extra = os.getenv("TUNER_MEDIA_HOSTS", "")
    parts = [s.strip().lower().lstrip(".") for s in re.split(r"[,;\s]+", extra) if s.strip()]
    return DEFAULT_MEDIA_HOST_SUFFIXES + tuple(parts)


async def validate_media_url(url, allowed_http_origin=None):
    """Verify media download URL points to a trusted QQ media host (or configured NapCat HTTP origin)
    and resolves strictly to public IPs unless matching the explicitly configured NapCat HTTP origin.
    """
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("unsupported media URL scheme")
    host = parsed.hostname.lower()
    if allowed_http_origin and url_origin(url) == allowed_http_origin:
        return True
    suffixes = _allowed_media_suffixes()
    if not any(host == suf or host.endswith("." + suf) for suf in suffixes):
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

CQ_SEG_RE = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]")


def _unescape_cq(s):
    return (
        html.unescape(s)
        .replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def cq_to_segments(raw):
    """Fallback parser converting a CQ-code string into OneBot v11 segment dicts."""
    if not isinstance(raw, str):
        return []
    segs = []
    pos = 0
    for m in CQ_SEG_RE.finditer(raw):
        if m.start() > pos:
            segs.append({"type": "text", "data": {"text": _unescape_cq(raw[pos : m.start()])}})
        stype = m.group(1)
        data = {}
        if m.group(2):
            for kv in m.group(2).split(","):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    data[k.strip()] = _unescape_cq(v)
        segs.append({"type": stype, "data": data})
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
    """Parse OneBot v11 message (array segments or CQ string) into normalized fields."""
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
    return ParsedMessage(
        text=text,
        mentioned_me=mentioned_me,
        other_mention=mentioned_other and not mentioned_me,
        reply_id=reply_id,
        files=files,
        is_card_share=is_card_share,
        has_media=has_media,
    )


def parse_emoji_like_notice(event):
    """Parse NapCat group_msg_emoji_like notice into (group_id, user_id, message_id, emoji_key, added)."""
    if event.get("post_type") != "notice" or event.get("notice_type") != "group_msg_emoji_like":
        return None
    group_id = str(event.get("group_id") or "")
    user_id = str(event.get("user_id") or "")
    mid = str(event.get("message_id") or "")
    likes = event.get("likes") or []
    is_add = event.get("is_add", True)
    if not (group_id and user_id and mid and likes and isinstance(likes, list)):
        return None
    first = likes[0] if isinstance(likes[0], dict) else {}
    face_id = str(first.get("emoji_id") or "")
    emoji_key = FACE_TO_EMOJI.get(face_id)
    if not emoji_key:
        return None
    return group_id, user_id, mid, emoji_key, bool(is_add)


class OneBotBridge:
    """Manages one active OneBot v11 WebSocket connection (forward client or reverse server) + RPC."""

    def __init__(
        self,
        mode,
        ws_url,
        *,
        http_url="",
        access_token="",
        on_event=None,
        on_status=None,
        on_connected=None,
        verify_connection=None,
    ):
        self.mode = mode
        self.ws_url = ws_url
        self.http_url = http_url.rstrip("/") if http_url else ""
        self.access_token = access_token or ""
        self.on_event = on_event
        self.on_status = on_status
        self.on_connected = on_connected
        self.verify_connection = verify_connection
        self._ws = None
        self._conn_pending = {}  # ws -> {echo: Future}
        self._stop = asyncio.Event()
        self._loop = None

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
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        pending[echo] = fut
        try:
            await ws.send(json.dumps({"action": action, "params": params or {}, "echo": echo}))
            resp = await asyncio.wait_for(fut, timeout=timeout)
            if isinstance(resp, dict) and resp.get("status") in ("ok", "async"):
                return resp.get("data")
            retcode = resp.get("retcode") if isinstance(resp, dict) else None
            msg = resp.get("message") or resp.get("wording") if isinstance(resp, dict) else ""
            raise RuntimeError(f"OneBot API {action} failed ({retcode}): {msg}")
        finally:
            pending.pop(echo, None)

    async def _call_http(self, action, params=None, timeout=15):
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            r = await client.post(
                f"{self.http_url}/{action}",
                json=params or {},
                headers=self._headers(),
            )
            r.raise_for_status()
            resp = r.json()
            if isinstance(resp, dict) and resp.get("status") in ("ok", "async"):
                return resp.get("data")
            raise RuntimeError(f"OneBot HTTP API {action} failed: {resp}")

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
                    raise PermissionError("OneBot HTTP fallback QQ 账号校验失败")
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
            # Retire previous socket BEFORE enabling immediate dispatch so buffered
            # and newly arriving events preserve strict FIFO ordering.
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
                if self._stop.is_set():
                    break
                if verified and self._ws is not ws:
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

    async def _run_client(self):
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

    def _check_reverse_auth(self, ws, require_token):
        req = getattr(ws, "request", None)
        headers = getattr(req, "headers", {}) if req else {}
        # Reject browser-originated WebSocket handshakes to protect loopback/LAN listeners.
        if headers.get("Origin"):
            return False
        if not self.access_token:
            return not require_token
        auth = headers.get("Authorization", "")
        for prefix in ("Bearer ", "Token "):
            if auth.startswith(prefix) and hmac.compare_digest(
                auth[len(prefix) :], self.access_token
            ):
                return True
        path = getattr(req, "path", "") if req else ""
        qs = parse_qs(urlsplit(path).query)
        for candidate in qs.get("access_token", []):
            if hmac.compare_digest(candidate, self.access_token):
                return True
        return False

    async def _run_server(self):
        parsed = urlsplit(self.ws_url)
        if parsed.scheme != "ws":
            raise ValueError("Reverse WS server only supports ws:// (terminate TLS via reverse proxy)")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 18786
        expected_path = parsed.path.rstrip("/") or ""
        non_loopback = not is_loopback_host(host)
        if non_loopback and len(self.access_token) < 8:
            raise ValueError("Refusing to bind non-loopback reverse WS without >=8-char token")

        async def handler(ws):
            if self._stop.is_set():
                await ws.close(1001, "stopping")
                return
            req = getattr(ws, "request", None)
            req_path = urlsplit(getattr(req, "path", "") or "").path.rstrip("/")
            if expected_path and req_path != expected_path:
                await ws.close(1008, "invalid path")
                return
            if not self._check_reverse_auth(ws, require_token=non_loopback):
                await ws.close(1008, "unauthorized")
                return
            try:
                await self._handle_ws(ws)
            except websockets.ConnectionClosed:
                pass
            finally:
                if not self._stop.is_set() and self._ws is None:
                    self._set_status("等待 NapCat 反向连接")

        self._set_status("等待 NapCat 反向连接")
        async with websockets.serve(
            handler, host, port, ping_interval=20, ping_timeout=20, max_size=16 * 1024 * 1024
        ):
            await self._stop.wait()
            ws = self._ws
            if ws is not None:
                try:
                    await ws.close(1000, "stopping")
                except Exception:
                    pass

    async def run(self):
        self._loop = asyncio.get_running_loop()
        if self.mode == "ws_server":
            await self._run_server()
        else:
            await self._run_client()

    def stop(self):
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(ws.close(1000, "stopping"))
            except RuntimeError:
                if self._loop and self._loop.is_running():
                    asyncio.run_coroutine_threadsafe(ws.close(1000, "stopping"), self._loop)


class OneBotSender:
    """High-level QQ actions backed by OneBotBridge + local sticker storage."""

    def __init__(self, bridge, stickers_dir):
        self.bridge = bridge
        self.stickers_dir = Path(stickers_dir)
        self.stickers = {}

    async def __call__(self, chat_type, chat_id, action, line=None, index=0):
        kind = action["action"]
        if kind == "react":
            face_id = QQ_EMOJI[action["emoji"]][0]
            try:
                await self.bridge.call_api(
                    "set_msg_emoji_like",
                    {"message_id": int(action["target"]), "emoji_id": str(face_id), "set": True},
                )
            except ValueError:
                await self.bridge.call_api(
                    "set_msg_emoji_like",
                    {"message_id": str(action["target"]), "emoji_id": str(face_id), "set": True},
                )
            return f"react:{action['target']}:{face_id}"

        segments = []
        if kind == "sticker":
            ref = self.stickers.get(action["id"], "")
            if not ref:
                raise ValueError("sticker asset missing")
            local_file = self.stickers_dir / ref
            if local_file.is_file():
                b64 = base64.b64encode(local_file.read_bytes()).decode("ascii")
                file_arg = "base64://" + b64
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

    async def get_login_info(self):
        data = await self.bridge.call_api("get_login_info")
        if isinstance(data, dict) and data.get("user_id"):
            return str(data["user_id"]), str(data.get("nickname") or "")
        return "", ""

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

    async def lookup(self, chat, mid):
        try:
            arg = int(mid)
        except (TypeError, ValueError):
            arg = str(mid)
        data = await self.bridge.call_api("get_msg", {"message_id": arg})
        if not isinstance(data, dict):
            return []
        # Verify the remotely fetched message actually belongs to the requesting conversation.
        chat_str = str(chat or "")
        msg_type = data.get("message_type")
        if chat_str.startswith("private:"):
            peer = chat_str.split(":", 1)[1]
            uid = str(data.get("user_id") or "")
            tid = str(data.get("target_id") or "")
            if msg_type != "private" or peer not in (uid, tid):
                return []
        else:
            gid = str(data.get("group_id") or "")
            if msg_type != "group" or gid != chat_str:
                return []
        parsed = parse_onebot_message(data.get("message") or data.get("raw_message") or "")
        return parsed.files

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
