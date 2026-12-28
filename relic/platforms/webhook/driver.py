"""Generic HTTP Webhook platform driver supporting signed/Bearer inbound webhooks and HTTP callback replies."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable

import httpx

from relic.domain.events import IncomingEvent, LoginStatus
from relic.domain.models import BOT_SPEAKER, OWNER_SPEAKER
from relic.domain.settings import GENERIC_USER_ID_RE, _room_id_valid
from relic.storage.registry_repo import validate_http_url


def _extract_pcfg(entry: dict[str, Any]) -> dict[str, Any]:
    raw_dict = entry.get("platform_config_dict")
    if isinstance(raw_dict, dict):
        return raw_dict
    raw_cfg = entry.get("platform_config")
    if isinstance(raw_cfg, dict):
        return raw_cfg
    if isinstance(raw_cfg, str) and raw_cfg.strip():
        try:
            parsed = json.loads(raw_cfg)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def verify_webhook_signature(
    raw_body: bytes,
    *,
    secret: str,
    signature_header: str = "",
    auth_header: str = "",
) -> bool:
    """Verify inbound webhook authenticity using HMAC-SHA256 or Bearer secret (UTF-8 byte safe)."""
    clean_secret = (secret or "").strip()
    if not clean_secret:
        return False
    sig = (signature_header or "").strip()
    if sig:
        prefix = "sha256=" if sig.lower().startswith("sha256=") else ""
        supplied = sig[len(prefix) :]
        expected = hmac.new(clean_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(
            supplied.lower().encode("utf-8"),
            expected.lower().encode("utf-8"),
        )
    auth = (auth_header or "").strip()
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        return hmac.compare_digest(token.encode("utf-8"), clean_secret.encode("utf-8"))
    return False


def webhook_event_to_incoming(
    event: dict[str, Any],
    *,
    bound_self_id: str = "",
    bot_name: str = "机器人",
) -> IncomingEvent | None:
    """Normalize a Generic Webhook JSON payload into IncomingEvent."""
    if not isinstance(event, dict):
        return None
    ev_type = str(event.get("event_type", "message") or "message").strip().lower()
    if ev_type not in ("message", "poke"):
        return None
    event_self = str(event.get("self_id") or "")
    if bound_self_id and event_self != bound_self_id:
        return None

    chat_type = str(event.get("chat_type") or "group").strip().lower()
    if chat_type not in ("group", "private"):
        return None
    sender_id = str(event.get("sender_id") or event.get("user_id") or "").strip()
    mid = str(event.get("message_id") or "").strip()
    if not sender_id or not mid or not GENERIC_USER_ID_RE.fullmatch(sender_id):
        return None
    if event_self and not GENERIC_USER_ID_RE.fullmatch(event_self):
        return None
    effective_self = bound_self_id or event_self
    if effective_self and sender_id == effective_self:
        return None

    target_id = str(event.get("target_id") or "").strip()
    if ev_type == "poke":
        if target_id and effective_self and target_id != effective_self:
            return None
        if not target_id:
            target_id = effective_self

    if chat_type == "private":
        chat_id = sender_id
        chat_key = f"private:{sender_id}"
    else:
        chat_id = str(event.get("chat_id") or event.get("group_id") or "").strip()
        if not chat_id or not _room_id_valid(chat_id, "generic_webhook"):
            return None
        chat_key = chat_id

    if ev_type == "poke":
        text = str(event.get("text") or "[戳了戳你]").strip()[:200] or "[戳了戳你]"
        mentioned_bot = True
    else:
        text = str(event.get("text") or "").strip()[:2000]
        mentioned_bot = bool(event.get("mentioned_bot") or event.get("mentioned"))
        if not text and mentioned_bot:
            text = bot_name or "[@你]"
        if not text:
            return None

    raw_files = event.get("files") if isinstance(event.get("files"), list) else []
    files: list[tuple[str, str]] = []
    for f in raw_files[:3]:
        if isinstance(f, (list, tuple)) and len(f) == 2:
            files.append((str(f[0]), str(f[1])))
        elif isinstance(f, dict) and f.get("url"):
            files.append((str(f.get("kind") or "image"), str(f["url"])))

    reply_to = str(event.get("reply_to_id") or "").strip() or None
    ts_raw = event.get("timestamp") if event.get("timestamp") is not None else event.get("time")
    ts: float | None = None
    if ts_raw is not None and ts_raw != "":
        if type(ts_raw) is bool:
            return None
        try:
            ts_val = float(ts_raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(ts_val) or ts_val <= 0:
            return None
        ts = ts_val

    return IncomingEvent(
        platform="generic_webhook",
        self_id=event_self,
        chat_type=chat_type,
        chat_id=chat_id,
        chat_key=chat_key,
        chat_name=str(event.get("chat_name") or "").strip(),
        message_id=mid,
        sender_id=sender_id,
        sender_name=str(event.get("sender_name") or "").strip(),
        text=text,
        event_type=ev_type,
        target_id=target_id,
        mentioned_bot=mentioned_bot,
        mentions_other=bool(event.get("mentions_other", False)),
        reply_to_id=reply_to,
        files=files,
        is_card_share=bool(event.get("is_card_share", False)),
        has_media=bool(files or event.get("has_media", False)),
        timestamp=ts,
        raw=event,
    )


class PassiveWebhookConnection:
    """Connection lifecycle holder for push/webhook-driven platforms."""

    def __init__(
        self,
        *,
        on_status: Callable[[str], None] | None = None,
        on_connected: Callable[[], Any] | None = None,
    ) -> None:
        self._stop = asyncio.Event()
        self._active = True
        self.on_status = on_status
        self.on_connected = on_connected

    @property
    def connected(self) -> bool:
        return self._active and not self._stop.is_set()

    async def run(self) -> None:
        self._active = True
        if self.on_status:
            self.on_status("Webhook 就绪")
        if self.on_connected:
            try:
                await self.on_connected()
            except Exception:
                pass
        await self._stop.wait()
        self._active = False

    def stop(self) -> None:
        self._active = False
        self._stop.set()


class WebhookSender:
    """Outbound HTTP callback sender for Generic Webhook platform bots."""

    MAX_OUTBOX = 200

    def __init__(
        self,
        *,
        bot_id: str,
        callback_url: str,
        outbound_token: str,
        stickers_dir: Path,
        allow_local_outbox: bool = True,
    ) -> None:
        self.bot_id = bot_id
        self.callback_url = (callback_url or "").strip().rstrip("/")
        self.outbound_token = (outbound_token or "").strip()
        self.stickers_dir = Path(stickers_dir)
        self.allow_local_outbox = bool(allow_local_outbox)
        self.stickers: dict[str, str] = {}
        self.outbox: deque[dict[str, Any]] = deque(maxlen=self.MAX_OUTBOX)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.outbound_token:
            headers["Authorization"] = f"Bearer {self.outbound_token}"
        return headers

    async def __call__(
        self,
        chat_type: str,
        chat_id: str,
        action: dict[str, Any],
        line: str | None = None,
        index: int = 0,
    ) -> str:
        kind = action["action"]
        payload: dict[str, Any] = {
            "bot_id": self.bot_id,
            "chat_type": chat_type,
            "chat_id": chat_id,
            "action": kind,
            "index": index,
        }
        if kind == "poke":
            target_uid = str(action.get("user_id") or (chat_id if chat_type == "private" else "")).strip()
            if not target_uid or not GENERIC_USER_ID_RE.fullmatch(target_uid):
                raise ValueError("invalid poke target user_id")
            payload["user_id"] = target_uid
        elif kind == "sticker":
            ref = self.stickers.get(action["id"], "")
            if not ref:
                raise ValueError("sticker asset missing")
            stickers_root = self.stickers_dir.resolve()
            local_file = (stickers_root / ref).resolve()
            payload["sticker_id"] = action["id"]
            if stickers_root in local_file.parents and local_file.is_file():
                payload["sticker_base64"] = base64.b64encode(local_file.read_bytes()).decode("ascii")
            elif not Path(ref).is_absolute() and ".." not in Path(ref).parts:
                payload["sticker_ref"] = ref
            else:
                raise ValueError("unsafe sticker asset path")
        else:
            payload["text"] = line or ""
            if kind == "quote_reply" and index == 0 and action.get("target"):
                payload["reply_to_id"] = str(action["target"])

        if not self.callback_url:
            if not self.allow_local_outbox:
                raise RuntimeError("Webhook 回调地址未配置，无法外发正式回复")
            mid = f"wh_local:{uuid.uuid4().hex[:12]}"
            self.outbox.append({**payload, "message_id": mid, "delivery_status": "queued_local"})
            return mid

        async with httpx.AsyncClient(timeout=12.0, trust_env=False, follow_redirects=False) as client:
            resp = await client.post(self.callback_url, json=payload, headers=self._headers())
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
        mid = data.get("message_id") if isinstance(data, dict) else None
        return str(mid) if mid else f"wh_sent:{uuid.uuid4().hex[:12]}"

    async def get_group_list(self) -> list[tuple[str, str]]:
        if not self.callback_url:
            return []
        try:
            async with httpx.AsyncClient(timeout=6.0, trust_env=False, follow_redirects=False) as client:
                resp = await client.get(f"{self.callback_url}/rooms", headers=self._headers())
                if resp.status_code != 200:
                    return []
                data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("rooms"), list):
                return [
                    (str(r["id"]), str(r.get("name") or r["id"]))
                    for r in data["rooms"]
                    if isinstance(r, dict) and r.get("id")
                ]
        except Exception:
            return []
        return []

    async def lookup_message(
        self,
        chat: str,
        mid: str,
        *,
        self_id: str = "",
        bot_name: str = "机器人",
        owner: str | None = None,
    ) -> dict[str, Any] | None:
        _ = bot_name
        if not self.callback_url:
            return None
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False, follow_redirects=False) as client:
                resp = await client.get(
                    f"{self.callback_url}/messages/{mid}",
                    params={"chat": chat},
                    headers=self._headers(),
                )
                if resp.status_code != 200:
                    return None
                data = resp.json()
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        returned_mid = str(data.get("message_id") if data.get("message_id") is not None else "")
        if returned_mid and returned_mid != str(mid):
            return None
        chat_str = str(chat or "")
        ret_chat = str(data.get("chat_key") or data.get("chat_id") or "")
        uid = str(data.get("sender_id") or "")
        tid = str(data.get("target_id") or "")
        if chat_str.startswith("private:"):
            peer = chat_str.split(":", 1)[1]
            if ret_chat not in (chat_str, peer) or peer not in (uid, tid):
                return None
            if self_id and str(self_id) not in (uid, tid) and uid != peer:
                return None
        else:
            if ret_chat != chat_str or ret_chat.lower().startswith("private:"):
                return None
        if self_id and uid == str(self_id):
            speaker = BOT_SPEAKER
        elif owner and uid == str(owner):
            speaker = OWNER_SPEAKER
        else:
            nick = str(data.get("sender_name") or "").strip()[:16]
            if (
                not nick
                or nick in (BOT_SPEAKER, OWNER_SPEAKER)
                or nick.startswith((BOT_SPEAKER, OWNER_SPEAKER))
            ):
                speaker = ("成员" + uid[-4:]) if uid else "成员"
            else:
                speaker = nick
        return {
            "mid": str(mid),
            "uid": uid,
            "speaker": speaker,
            "text": str(data.get("text") or "")[:2000],
            "files": [],
            "ts": int(data.get("timestamp") or 0),
        }

    async def lookup(self, chat: str, mid: str) -> list[tuple[str, str]]:
        _ = (chat, mid)
        return []

    async def download(self, mid: str, kind: str, resource: str) -> bytes:
        _ = (mid, kind, resource)
        return b""


class GenericWebhookDriver:
    platform_id = "generic_webhook"
    display_name = "通用 HTTP Webhook 通道"
    supports_webui_login = False
    supports_webhook_ingress = True

    def validate_config(self, entry: dict[str, Any]) -> None:
        pcfg = _extract_pcfg(entry)
        callback_url = str(pcfg.get("callback_url") or entry.get("http_url") or "").strip()
        if callback_url and not validate_http_url(callback_url):
            raise ValueError("Webhook 回调地址需以 http:// 或 https:// 开头")
        if len(callback_url) > 300:
            raise ValueError("Webhook 回调地址过长")
        inbound_secret = str(pcfg.get("inbound_secret") or "")
        if len(inbound_secret) > 256:
            raise ValueError("Webhook 签名密钥过长")

    def parse_raw_event(
        self,
        raw_event: dict[str, Any],
        *,
        bound_self_id: str = "",
        bot_name: str = "机器人",
    ) -> IncomingEvent | None:
        return webhook_event_to_incoming(
            raw_event,
            bound_self_id=bound_self_id,
            bot_name=bot_name,
        )

    def create_runtime_transport(
        self,
        *,
        entry: dict[str, Any],
        stickers_dir: Path,
        on_raw_event: Callable[[dict[str, Any]], None],
        on_status: Callable[[str], None],
        on_connected: Callable[[], Any],
        verify_identity: Callable[[str], Any],
    ) -> tuple[PassiveWebhookConnection, WebhookSender]:
        _ = (on_raw_event, verify_identity)
        pcfg = _extract_pcfg(entry)
        callback_url = str(pcfg.get("callback_url") or entry.get("http_url") or "")
        outbound_token = str(pcfg.get("outbound_token") or entry.get("access_token") or "")
        allow_local = bool(pcfg.get("allow_local_outbox", False))
        conn = PassiveWebhookConnection(on_status=on_status, on_connected=on_connected)
        sender = WebhookSender(
            bot_id=entry["bot_id"],
            callback_url=callback_url,
            outbound_token=outbound_token,
            stickers_dir=stickers_dir,
            allow_local_outbox=allow_local,
        )
        return conn, sender

    async def probe_login_status(
        self,
        entry: dict[str, Any],
        *,
        runtime_connected: bool = False,
        webui_client: Any = None,
    ) -> dict[str, Any]:
        _ = webui_client
        pcfg = _extract_pcfg(entry)
        has_secret = bool(pcfg.get("inbound_secret"))
        state = (
            "online"
            if (runtime_connected and has_secret)
            else ("unconfigured" if not has_secret else "offline")
        )
        return LoginStatus(
            platform=self.platform_id,
            configured=has_secret,
            has_webui=False,
            state=state,
            online=bool(runtime_connected and has_secret),
            uin=str(entry.get("self_id") or ""),
            nickname=str(entry.get("name") or ""),
        ).to_dict()

    async def refresh_login_qrcode(
        self,
        entry: dict[str, Any],
        *,
        webui_client: Any = None,
    ) -> dict[str, Any]:
        _ = (entry, webui_client)
        raise ValueError("当前平台无需二维码登录")

    async def quick_login(
        self,
        entry: dict[str, Any],
        *,
        uin: str,
        bound_self_id: str = "",
        webui_client: Any = None,
    ) -> dict[str, Any]:
        _ = (entry, uin, bound_self_id, webui_client)
        raise ValueError("当前平台不支持 QQ 快速登录")

    async def fetch_offline_rooms(
        self,
        entry: dict[str, Any],
        *,
        expected_self_id: str = "",
        webui_client: Any = None,
    ) -> list[tuple[str, str]]:
        _ = (entry, expected_self_id, webui_client)
        raise ConnectionError("尚未连接消息通道")
