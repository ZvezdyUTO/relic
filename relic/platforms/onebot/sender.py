"""High-level OneBot v11 outbound sender, quote lookup with group boundary check, and SSRF-safe downloader."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import os
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from relic.domain.models import BOT_SPEAKER, OWNER_SPEAKER
from relic.platforms.onebot.parser import parse_onebot_message
from relic.providers.media import MAX_IMAGE_BYTES
from relic.storage.registry_repo import url_origin

SAFE_IMAGE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
ALLOWED_MEDIA_KINDS = frozenset({"image", "mface", "sticker"})
DEFAULT_MEDIA_HOST_SUFFIXES = (
    "qpic.cn",
    "qq.com.cn",
    "gtimg.cn",
    "qlogo.cn",
)


def _format_onebot_speaker(
    uid: str, sender: Any, *, self_id: str = "", owner: str | None = None,
) -> str:
    if self_id and uid == str(self_id):
        return BOT_SPEAKER
    if owner and uid == str(owner):
        return OWNER_SPEAKER
    sender = sender if isinstance(sender, dict) else {}
    nick = str(sender.get("card") or sender.get("nickname") or "").strip()[:16]
    if not nick or nick.startswith((BOT_SPEAKER, OWNER_SPEAKER)):
        return "群友" + uid[-4:]
    return nick


def _history_sequence(item: dict[str, Any], mid: str) -> int:
    for value in (item.get("message_seq"), mid):
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError, OverflowError):
                continue
    return 0


def _allowed_media_suffixes() -> tuple[str, ...]:
    extra = os.getenv("RELIC_MEDIA_HOSTS") or os.getenv("TUNER_MEDIA_HOSTS") or ""
    parts = [s.strip().lower().lstrip(".") for s in re.split(r"[,;\s]+", extra) if s.strip()]
    return DEFAULT_MEDIA_HOST_SUFFIXES + tuple(parts)


async def validate_media_url(
    url: str,
    allowed_http_origin: tuple[str, str, int | None] | None = None,
) -> bool:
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


class OneBotSender:
    """High-level QQ actions backed by OneBotBridge + local sticker files."""

    def __init__(self, bridge: Any, stickers_dir: Path | str) -> None:
        self.bridge = bridge
        self.stickers_dir = Path(stickers_dir)
        self.stickers: dict[str, str] = {}

    async def __call__(
        self,
        chat_type: str,
        chat_id: str,
        action: dict[str, Any],
        line: str | None = None,
        index: int = 0,
    ) -> str:
        kind = action["action"]
        if kind == "poke":
            target_uid = str(action.get("user_id") or (chat_id if chat_type == "private" else "")).strip()
            if not target_uid.isascii() or not target_uid.isdigit():
                raise ValueError("invalid poke target user_id")
            if chat_type == "private":
                params = {"user_id": int(target_uid)}
                fallback_api = "friend_poke"
            else:
                if not str(chat_id).isascii() or not str(chat_id).isdigit():
                    raise ValueError("invalid poke group_id")
                params = {"group_id": int(chat_id), "user_id": int(target_uid)}
                fallback_api = "group_poke"
            try:
                await self.bridge.call_api("send_poke", params)
            except RuntimeError as exc:
                err_txt = str(exc).lower()
                if any(tok in err_txt for tok in ("1404", "(404)", "not found", "unsupported")):
                    await self.bridge.call_api(fallback_api, params)
                else:
                    raise
            return f"poke:{uuid.uuid4().hex[:12]}"

        segments: list[dict[str, Any]] = []
        if kind == "sticker":
            ref = self.stickers.get(action["id"], "")
            if not ref:
                raise ValueError("sticker asset missing")
            stickers_root = self.stickers_dir.resolve()
            local_file = (stickers_root / ref).resolve()
            if stickers_root in local_file.parents and local_file.is_file():
                file_arg = "base64://" + base64.b64encode(local_file.read_bytes()).decode("ascii")
            elif not Path(ref).is_absolute() and ".." not in Path(ref).parts:
                file_arg = ref
            else:
                raise ValueError("unsafe sticker asset path")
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

    async def get_group_list(self) -> list[tuple[str, str]]:
        data = await self.bridge.call_api("get_group_list")
        if not isinstance(data, list):
            return []
        rooms: list[tuple[str, str]] = []
        for item in data:
            if isinstance(item, dict) and item.get("group_id") is not None:
                gid = str(item["group_id"])
                name = str(item.get("group_name") or gid).strip() or gid
                rooms.append((gid, name))
        return rooms

    async def lookup_message(
        self,
        chat: str,
        mid: str,
        *,
        self_id: str = "",
        bot_name: str = "机器人",
        owner: str | None = None,
    ) -> dict[str, Any] | None:
        """Fetch a quoted message via NapCat get_msg and verify it belongs to this conversation."""
        try:
            arg: int | str = int(mid)
        except (TypeError, ValueError):
            arg = str(mid)
        data = await self.bridge.call_api("get_msg", {"message_id": arg}, timeout=5)
        if not isinstance(data, dict):
            return None
        returned_mid = str(data.get("message_id") if data.get("message_id") is not None else "")
        if returned_mid and returned_mid != str(mid):
            return None
        chat_str = str(chat or "")
        msg_type = data.get("message_type")
        if chat_str.startswith("private:"):
            peer = chat_str.split(":", 1)[1]
            uid = str(data.get("user_id") or "")
            tid = str(data.get("target_id") or "")
            if msg_type != "private" or peer not in (uid, tid):
                return None
            if self_id and str(self_id) not in (uid, tid) and uid != peer:
                return None
        else:
            gid = str(data.get("group_id") or "")
            if msg_type != "group" or gid != chat_str:
                return None
        uid = str(data.get("user_id") or "")
        speaker = _format_onebot_speaker(uid, data.get("sender"), self_id=self_id, owner=owner)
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

    async def fetch_group_history(
        self,
        chat: str,
        *,
        count: int = 30,
        self_id: str = "",
        bot_name: str = "机器人",
        owner: str | None = None,
    ) -> list[dict[str, Any]]:
        if not isinstance(chat, str) or not chat.isascii() or not chat.isdigit():
            return []
        clamped = max(1, min(count, 50))
        data = await self.bridge.call_api(
            "get_group_msg_history", {"group_id": int(chat), "count": clamped}, timeout=8,
        )
        messages = data.get("messages") if isinstance(data, dict) else data
        if not isinstance(messages, list):
            return []

        ordered: list[tuple[int, int, int, dict[str, Any]]] = []
        for index, item in enumerate(messages):
            if not isinstance(item, dict) or item.get("message_type", "group") != "group":
                continue
            if str(item.get("group_id", chat)) != chat:
                continue
            if self_id and str(item.get("self_id", self_id)) != self_id:
                continue
            mid = str(item.get("message_id") or "").strip()
            uid = str(item.get("user_id") or "").strip()
            try:
                ts = int(item.get("time") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if not mid or not uid or isinstance(item.get("time"), bool) or not 0 < ts < 2**63:
                continue
            parsed = parse_onebot_message(
                item.get("message") if item.get("message") is not None else item.get("raw_message"),
                self_id=self_id,
                bot_name=bot_name,
            )
            if not parsed.text:
                continue
            record = {
                "mid": mid,
                "uid": uid,
                "speaker": _format_onebot_speaker(
                    uid, item.get("sender"), self_id=self_id, owner=owner,
                ),
                "text": parsed.text,
                "files": parsed.files,
                "ts": ts,
            }
            ordered.append((ts, _history_sequence(item, mid), index, record))
        return [record for _, _, _, record in sorted(ordered)]

    async def lookup(self, chat: str, mid: str) -> list[tuple[str, str]]:
        info = await self.lookup_message(chat, mid)
        return info["files"] if info else []

    async def download(self, mid: str, kind: str, resource: str) -> bytes:
        _ = mid
        if kind and str(kind).lower() not in ALLOWED_MEDIA_KINDS:
            return b""
        if not isinstance(resource, str) or not resource:
            return b""
        url = resource.strip()
        if not url.startswith(("http://", "https://")):
            if not SAFE_IMAGE_TOKEN_RE.fullmatch(url) or ".." in url:
                return b""
            try:
                info = await self.bridge.call_api("get_image", {"file": url})
                if isinstance(info, dict):
                    candidate = str(info.get("url") or "")
                    url = candidate if candidate.startswith(("http://", "https://")) else ""
                else:
                    url = ""
            except Exception:
                return b""
        if not url.startswith(("http://", "https://")):
            return b""
        return await self.download_url(url, http_url=getattr(self.bridge, "http_url", ""))

    @staticmethod
    async def download_url(
        url: str, *, http_url: str = "", max_bytes: int = MAX_IMAGE_BYTES,
    ) -> bytes:
        """Download a trusted media URL without requiring a running OneBot connection."""
        allowed_http_origin = url_origin(http_url) if http_url else None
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
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > min(max_bytes, MAX_IMAGE_BYTES):
                            raise ValueError("image exceeds size limit")
                        chunks.append(chunk)
                    return b"".join(chunks)
            raise ValueError("too many media redirects")
