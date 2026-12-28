"""OneBot v11 segment / CQ parser and normalized IncomingEvent translator."""

from __future__ import annotations

import html
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from relic.domain.events import IncomingEvent

CQ_SEG_RE = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]")


def _unescape_cq(s: str) -> str:
    return (
        html.unescape(s)
        .replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def cq_to_segments(raw: Any) -> list[dict[str, Any]]:
    """Convert a CQ-code string into OneBot v11 segment dicts."""
    if not isinstance(raw, str):
        return []
    segs: list[dict[str, Any]] = []
    pos = 0
    for m in CQ_SEG_RE.finditer(raw):
        if m.start() > pos:
            segs.append({"type": "text", "data": {"text": _unescape_cq(raw[pos : m.start()])}})
        data: dict[str, str] = {}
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


@dataclass(slots=True)
class ParsedMessage:
    text: str
    mentioned_me: bool = False
    other_mention: bool = False
    reply_id: str | None = None
    files: list[tuple[str, str]] = field(default_factory=list)
    is_card_share: bool = False
    has_media: bool = False


def parse_onebot_message(
    message: Any,
    self_id: str = "",
    bot_name: str = "机器人",
) -> ParsedMessage:
    """Normalize an OneBot v11 message (array segments or CQ string)."""
    if isinstance(message, list):
        segs = message
    elif isinstance(message, str):
        segs = cq_to_segments(message)
    else:
        segs = []

    parts: list[str] = []
    files: list[tuple[str, str]] = []
    mentioned_me = False
    mentioned_other = False
    reply_id: str | None = None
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


def onebot_event_to_incoming(
    event: dict[str, Any],
    *,
    bound_self_id: str = "",
    bot_name: str = "机器人",
) -> IncomingEvent | None:
    """Convert a raw OneBot v11 message or poke notice dict into a platform-agnostic IncomingEvent."""
    if not isinstance(event, dict):
        return None
    post_type = event.get("post_type")
    event_self = str(event.get("self_id") or "")
    if bound_self_id and event_self != bound_self_id:
        return None
    effective_self = bound_self_id or event_self

    if post_type == "notice":
        if event.get("notice_type") != "notify" or event.get("sub_type") != "poke":
            return None
        uid = str(event.get("user_id") or event.get("sender_id") or "").strip()
        target_id = str(event.get("target_id") or "").strip()
        if not uid or not target_id or not effective_self:
            return None
        if target_id != effective_self or uid == effective_self:
            return None
        raw_gid = event.get("group_id")
        if raw_gid is not None and str(raw_gid).strip():
            chat_id = str(raw_gid).strip()
            if chat_id.lower().startswith("private:"):
                return None
            chat_type = "group"
            chat_key = chat_id
            chat_name = str(event.get("group_name") or "").strip()
        else:
            chat_type = "private"
            chat_id = uid
            chat_key = "private:" + uid
            chat_name = ""
        sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        sender_name = str(sender.get("card") or sender.get("nickname") or "").strip()
        ev_time = event.get("time")
        ts = float(ev_time) if isinstance(ev_time, (int, float)) and not isinstance(ev_time, bool) and ev_time > 0 else None
        mid = f"poke:{chat_key}:{uid}:{uuid.uuid4().hex[:12]}"
        return IncomingEvent(
            platform="onebot_v11",
            self_id=event_self,
            chat_type=chat_type,
            chat_id=chat_id,
            chat_key=chat_key,
            chat_name=chat_name,
            message_id=mid,
            sender_id=uid,
            sender_name=sender_name,
            text="[戳了戳你]",
            event_type="poke",
            target_id=target_id,
            mentioned_bot=True,
            timestamp=ts,
            raw=event,
        )

    if post_type != "message":
        return None

    msg_type = event.get("message_type")
    uid = str(event.get("user_id") or "")
    mid = str(event.get("message_id") or "")
    if not uid or not mid:
        return None
    if effective_self and uid == effective_self:
        return None

    if msg_type == "private":
        chat_type = "private"
        chat_id = uid
        chat_key = "private:" + uid
        chat_name = ""
    elif msg_type == "group":
        chat_id = str(event.get("group_id") or "")
        if not chat_id:
            return None
        chat_type = "group"
        chat_key = chat_id
        chat_name = str(event.get("group_name") or "").strip()
    else:
        return None

    parsed = parse_onebot_message(
        event.get("message") if event.get("message") is not None else event.get("raw_message"),
        self_id=effective_self,
        bot_name=bot_name,
    )
    if not parsed.text:
        return None

    sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
    sender_name = str(sender.get("card") or sender.get("nickname") or "").strip()
    msg_time = event.get("time")
    ts = float(msg_time) if isinstance(msg_time, (int, float)) and msg_time > 0 else None

    return IncomingEvent(
        platform="onebot_v11",
        self_id=event_self,
        chat_type=chat_type,
        chat_id=chat_id,
        chat_key=chat_key,
        chat_name=chat_name,
        message_id=mid,
        sender_id=uid,
        sender_name=sender_name,
        text=parsed.text,
        mentioned_bot=parsed.mentioned_me,
        mentions_other=parsed.other_mention,
        reply_to_id=parsed.reply_id,
        files=parsed.files,
        is_card_share=parsed.is_card_share,
        has_media=parsed.has_media,
        timestamp=ts,
        raw=event,
    )
