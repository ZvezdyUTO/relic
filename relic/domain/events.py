"""Platform-agnostic inbound events, outbound actions, room metadata, and login probe contracts."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class RoomInfo:
    chat_id: str
    name: str


@dataclass(slots=True)
class QuotedLookupResult:
    mid: str
    uid: str
    speaker: str
    text: str
    files: list[tuple[str, str]] = field(default_factory=list)
    ts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mid": self.mid,
            "uid": self.uid,
            "speaker": self.speaker,
            "text": self.text,
            "files": list(self.files),
            "ts": self.ts,
        }


@dataclass(slots=True)
class IncomingEvent:
    """Normalized messaging or notice event emitted by any PlatformDriver."""

    platform: str
    self_id: str
    chat_type: str  # "group" | "private"
    chat_id: str  # raw platform chat/user id
    chat_key: str  # storage key (e.g. group_id or "private:<uid>")
    message_id: str
    sender_id: str
    text: str
    sender_name: str = ""
    chat_name: str = ""
    mentioned_bot: bool = False
    mentions_other: bool = False
    reply_to_id: str | None = None
    files: list[tuple[str, str]] = field(default_factory=list)
    is_card_share: bool = False
    has_media: bool = False
    timestamp: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    event_type: str = "message"  # "message" | "poke"
    target_id: str = ""


@dataclass(slots=True)
class OutboundAction:
    """Normalized outbound delivery request passed to PlatformSender."""

    action: str  # "reply" | "quote_reply" | "sticker"
    chat_type: str  # "group" | "private"
    chat_id: str
    line: str | None = None
    index: int = 0
    target_mid: str | None = None
    sticker_id: str | None = None
    bubbles: list[str] = field(default_factory=list)

    def to_legacy_action_dict(self) -> dict[str, Any]:
        if self.action == "sticker":
            return {"action": "sticker", "id": self.sticker_id or ""}
        if self.action == "quote_reply":
            return {
                "action": "quote_reply",
                "target": self.target_mid or "",
                "bubbles": list(self.bubbles),
            }
        return {"action": "reply", "bubbles": list(self.bubbles)}


@dataclass(slots=True)
class LoginStatus:
    """Normalized platform connection / QR login health payload."""

    platform: str = "onebot_v11"
    configured: bool = False
    has_webui: bool = False
    state: str = "unconfigured"  # "unconfigured" | "unreachable" | "waiting_qr" | "offline" | "online"
    online: bool = False
    uin: str = ""
    nickname: str = ""
    onebot_ok: bool = False
    webui_ok: bool = False
    qrcode_data_uri: str = ""
    has_qrcode: bool = False
    login_error: str = ""
    quick_accounts: list[dict[str, str]] = field(default_factory=list)
    checked_at: float = field(default_factory=time.time)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "configured": self.configured,
            "has_webui": self.has_webui,
            "state": self.state,
            "online": self.online,
            "uin": self.uin,
            "nickname": self.nickname,
            "onebot_ok": self.onebot_ok,
            "webui_ok": self.webui_ok,
            "qrcode_data_uri": self.qrcode_data_uri,
            "has_qrcode": self.has_qrcode,
            "login_error": self.login_error,
            "quick_accounts": list(self.quick_accounts),
            "checked_at": self.checked_at,
            "errors": list(self.errors),
        }
