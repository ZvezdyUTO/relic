"""Multi-format QQ chat log parser, pair extractor, and lightweight corpus retriever."""

import csv
import html
import io
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

CQ_PATTERN = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]")
URL_PATTERN = re.compile(
    r"(?:https?://|(?<![\w@])www\.|"
    r"(?<![a-z0-9_@.-])(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|app|dev|co|cc|me|ai|tv|link|xyz|uk|jp|edu|gov|gg|top|site|info|biz|de|fr|ru|us|ca|au|hk|tw|sg)(?![a-z0-9_-]))"
    r"[^\s<>，。！？、；）】]*",
    re.IGNORECASE,
)
CTRL_PATTERN = re.compile(r"[\x00-\x08\x0b-\x1f\u200b-\u200f\ufeff]")

# Classic QQ/TIM exported TXT header:
# 2025-05-01 12:34:56 昵称(123456)   or   2025/5/1 9:05:12 昵称<user@qq.com>
QQ_HEADER_RE = re.compile(
    r"^(?P<dt>\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)\s+"
    r"(?P<speaker>.+?)(?:[(（<](?P<uid>[^()（）<>]{3,64})[)）>])?\s*$"
)
# Bracketed chat line: [2025-05-01 12:34:56] 昵称: 内容
BRACKET_LINE_RE = re.compile(
    r"^\[(?P<dt>\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)\]\s*"
    r"(?P<speaker>[^:：]{1,40})[:：]\s*(?P<text>.+)$"
)
# Timestamp + speaker + colon inline: 2025-05-01 12:34:56 昵称: 内容
INLINE_DT_RE = re.compile(
    r"^(?P<dt>\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)\s+"
    r"(?P<speaker>[^:：()（）]{1,40})[:：]\s*(?P<text>.+)$"
)
# Simple speaker: text (supports Chinese full-width colon with optional space, ASCII colon with space)
COLON_LINE_RE = re.compile(r"^(?P<speaker>[^\s:：]{1,24})(?:：\s*|:\s+)(?P<text>.+)$")

SYSTEM_NOISE = re.compile(
    r"^(?:={4,}|-{4,}|消息记录|消息分组|消息对象|撤回了一条消息|加入了本群|退出了本群|邀请.+加入|拍了拍)"
)
MEDIA_ONLY = re.compile(
    r"^(?:\[(?:图片|表情|表情包|语音|视频|文件|转发聊天记录|卡片分享|动画表情|QQ表情\d+)\]\s*)+$"
)
EMBEDDED_MEDIA = re.compile(
    r"\[(?:图片|表情包|语音|视频|文件|转发聊天记录|卡片分享|动画表情)\]"
)
TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+", re.IGNORECASE)

MAX_REPLY_LINE_LEN = 180
MAX_REPLY_TOTAL_LEN = 360


@dataclass
class ChatRecord:
    speaker: str
    user_id: str
    text: str
    ts: int
    chat_key: str = ""


def parse_timestamp(val):
    if val is None or val == "":
        return 0
    if isinstance(val, (int, float)):
        num = int(val)
        return num // 1000 if num > 10**11 else max(0, num)
    s = str(val).strip()
    if s.isdigit():
        num = int(s)
        return num // 1000 if num > 10**11 else max(0, num)
    s = s.replace("/", "-").replace("T", " ").rstrip("Z")
    if "." in s:
        s = s.split(".", 1)[0]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(s, fmt).timestamp())
        except ValueError:
            continue
    return 0


def _decode_cq_value(v):
    return (
        html.unescape(v)
        .replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def segments_to_text(message):
    """Convert OneBot v11 message array or CQ string into clean plain text."""
    if isinstance(message, list):
        parts = []
        for seg in message:
            if not isinstance(seg, dict):
                continue
            stype = seg.get("type")
            data = seg.get("data") or {}
            if stype == "text":
                parts.append(str(data.get("text") or ""))
            elif stype == "at":
                name = str(data.get("name") or data.get("qq") or "群友")
                parts.append("@" + name)
            elif stype == "image":
                summary = str(data.get("summary") or "").strip()
                parts.append(summary if summary.startswith("[") else "[图片]")
            elif stype in ("face", "mface"):
                summary = str(data.get("summary") or "").strip()
                parts.append(summary if summary else "[表情]")
            elif stype == "record":
                parts.append("[语音]")
            elif stype == "video":
                parts.append("[视频]")
            elif stype == "file":
                parts.append("[文件]")
            elif stype == "forward":
                parts.append("[转发聊天记录]")
            elif stype in ("json", "xml"):
                parts.append("[卡片分享]")
        return clean_text("".join(parts))
    return clean_text(str(message or ""))


def clean_text(text):
    if not text:
        return ""

    def repl(match):
        kind = match.group(1).lower()
        raw_params = match.group(2) or ""
        params = {}
        for item in raw_params.split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                params[k.strip()] = _decode_cq_value(v)
        if kind == "at":
            return "@" + (params.get("name") or params.get("qq") or "群友")
        if kind == "image":
            return "[图片]"
        if kind in ("face", "mface"):
            return params.get("summary") or "[表情]"
        if kind == "reply":
            return ""
        if kind in ("json", "xml"):
            return "[卡片分享]"
        if kind == "record":
            return "[语音]"
        if kind == "video":
            return "[视频]"
        if kind == "forward":
            return "[转发聊天记录]"
        return ""

    text = CQ_PATTERN.sub(repl, text)
    text = text.replace("\t", " ")
    text = CTRL_PATTERN.sub("", text)
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [line for line in lines if line]
    return "\n".join(lines).strip()


def sanitize_quote_text(text):
    """Strip unsafe chars so imported quotes always satisfy panel validation rules."""
    text = clean_text(text)
    if not text or URL_PATTERN.search(text):
        return ""
    text = re.sub(r"[<>@＠{}\x00-\x09\x0b-\x1f]", "", text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or len(lines) > 4:
        return ""
    if any(len(line) > MAX_REPLY_LINE_LEN for line in lines):
        return ""
    joined = "\n".join(lines)
    if MEDIA_ONLY.match(joined) or SYSTEM_NOISE.match(joined):
        return ""
    return joined


def _private_chat_key(explicit_chat, self_str, uid, target_str):
    if explicit_chat:
        return f"p:{self_str}:{explicit_chat}" if self_str else f"p:{explicit_chat}"
    participants = sorted({p for p in (uid, target_str, self_str) if p})
    if len(participants) >= 2:
        return "p:" + ":".join(participants)
    if participants:
        return "p:" + participants[0]
    return ""


def _parse_json_items(obj):
    if isinstance(obj, dict):
        if isinstance(obj.get("data"), dict) and isinstance(obj["data"].get("messages"), list):
            items = obj["data"]["messages"]
        elif isinstance(obj.get("messages"), list):
            items = obj["messages"]
        elif isinstance(obj.get("records"), list):
            items = obj["records"]
        elif isinstance(obj.get("chatHistory"), list):
            items = obj["chatHistory"]
        elif isinstance(obj.get("data"), list):
            items = obj["data"]
        else:
            items = []
    elif isinstance(obj, list):
        items = obj
    else:
        items = []

    records = []
    for item in items:
        if not isinstance(item, dict):
            continue
        sender = item.get("sender") if isinstance(item.get("sender"), dict) else {}
        author = item.get("author") if isinstance(item.get("author"), dict) else {}
        speaker = (
            sender.get("card")
            or sender.get("nickname")
            or author.get("nickname")
            or author.get("name")
            or item.get("speaker")
            or item.get("nickname")
            or item.get("sender_name")
            or (item.get("sender") if isinstance(item.get("sender"), str) else "")
            or str(item.get("user_id") or sender.get("user_id") or "群友")
        )
        uid = str(
            item.get("user_id")
            or sender.get("user_id")
            or author.get("id")
            or author.get("uin")
            or item.get("uin")
            or item.get("qq")
            or ""
        ).strip()
        raw_msg = item.get("message")
        if raw_msg is None:
            raw_msg = (
                item.get("content")
                if item.get("content") is not None
                else item.get("text")
                if item.get("text") is not None
                else item.get("raw_message")
            )
        if isinstance(raw_msg, dict):
            raw_msg = raw_msg.get("text") or raw_msg.get("content") or ""
        text = segments_to_text(raw_msg)
        if not text:
            continue
        ts = parse_timestamp(
            item.get("time") or item.get("timestamp") or item.get("ts") or item.get("date")
        )
        chat_key = ""
        msg_type = str(item.get("message_type") or "").strip().lower()
        gid_val = str(item.get("group_id") or "").strip()
        explicit_chat = str(item.get("chat_id") or item.get("conversation_id") or "").strip()
        if msg_type == "private":
            self_str = str(item.get("self_id") or "").strip()
            target_str = str(item.get("target_id") or item.get("peer_id") or "").strip()
            chat_key = _private_chat_key(explicit_chat, self_str, uid, target_str)
        elif gid_val and gid_val != "0":
            chat_key = "g:" + gid_val
        elif explicit_chat:
            chat_key = "c:" + explicit_chat
        records.append(ChatRecord(str(speaker).strip()[:40], uid[:32], text[:1000], ts, chat_key))
    return records


def _parse_jsonl(raw_text):
    items = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            return []
        if isinstance(obj, dict):
            items.append(obj)
    return _parse_json_items(items)


def _parse_csv(raw_text, filename=""):
    header_line = ""
    for ln in raw_text.splitlines():
        if ln.strip():
            header_line = ln
            break
    if not header_line:
        return []
    if filename.lower().endswith(".tsv"):
        delimiter = "\t"
    elif filename.lower().endswith(".csv"):
        delimiter = ","
    else:
        delimiter = "\t" if header_line.count("\t") > header_line.count(",") else ","
    reader = csv.DictReader(io.StringIO(raw_text), delimiter=delimiter)
    if not reader.fieldnames:
        return []
    fields = {f.strip().lower(): f for f in reader.fieldnames if f}

    def pick(*names):
        for n in names:
            if n in fields:
                return fields[n]
        return None

    col_text = pick("text", "content", "message", "msg", "内容", "消息", "正文")
    if not col_text:
        return []
    col_speaker = pick("speaker", "sender", "nickname", "nick", "name", "user", "发送者", "昵称", "发言人")
    col_uid = pick("user_id", "uid", "qq", "uin", "qq号")
    col_self = pick("self_id", "account_id", "bot_qq")
    col_target = pick("target_id", "peer_id", "receiver_id", "to_id")
    col_ts = pick("time", "timestamp", "ts", "date", "时间", "日期")
    col_msg_type = pick("message_type", "chat_type", "type", "会话类型")
    col_group = pick("group_id", "群号")
    col_chat = pick("chat_id", "conversation_id", "room_id", "会话", "聊天对象")
    records = []
    for row in reader:
        text = clean_text(row.get(col_text) or "")
        if not text:
            continue
        speaker = str(row.get(col_speaker) or "群友").strip()[:40] if col_speaker else "群友"
        uid = str(row.get(col_uid) or "").strip()[:32] if col_uid else ""
        self_str = str(row.get(col_self) or "").strip()[:32] if col_self else ""
        target_str = str(row.get(col_target) or "").strip()[:32] if col_target else ""
        ts = parse_timestamp(row.get(col_ts)) if col_ts else 0
        mtype = str(row.get(col_msg_type) or "").strip().lower() if col_msg_type else ""
        gid = str(row.get(col_group) or "").strip() if col_group else ""
        cid = str(row.get(col_chat) or "").strip() if col_chat else ""
        if mtype == "private":
            chat_key = _private_chat_key(cid, self_str, uid, target_str)
        elif gid and gid != "0":
            chat_key = "g:" + gid
        elif cid:
            chat_key = "c:" + cid
        else:
            chat_key = ""
        records.append(ChatRecord(speaker, uid, text[:1000], ts, chat_key[:64]))
    return records


def _parse_qq_txt(raw_text):
    records = []
    cur_speaker = None
    cur_uid = ""
    cur_ts = 0
    cur_chat = ""
    chat_seq = 0
    buf = []

    def flush():
        nonlocal cur_speaker, cur_uid, cur_ts, buf
        if cur_speaker is not None and buf:
            text = clean_text("\n".join(buf))
            if text and not SYSTEM_NOISE.match(text):
                records.append(ChatRecord(cur_speaker[:40], cur_uid[:32], text[:1000], cur_ts, cur_chat))
        buf = []

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_obj = re.match(r"^消息对象[:：]\s*(.+)$", line)
        if m_obj:
            flush()
            cur_speaker = None
            chat_seq += 1
            cur_chat = f"txt:{chat_seq}:{m_obj.group(1).strip()[:40]}"
            continue
        if SYSTEM_NOISE.match(line):
            continue
        m_br = BRACKET_LINE_RE.match(line)
        if m_br:
            flush()
            cur_speaker = None
            text = clean_text(m_br.group("text"))
            if text:
                records.append(
                    ChatRecord(
                        m_br.group("speaker").strip()[:40],
                        "",
                        text[:1000],
                        parse_timestamp(m_br.group("dt")),
                        cur_chat,
                    )
                )
            continue
        m_in = INLINE_DT_RE.match(line)
        if m_in:
            flush()
            cur_speaker = None
            text = clean_text(m_in.group("text"))
            if text:
                records.append(
                    ChatRecord(
                        m_in.group("speaker").strip()[:40],
                        "",
                        text[:1000],
                        parse_timestamp(m_in.group("dt")),
                        cur_chat,
                    )
                )
            continue
        m_qq = QQ_HEADER_RE.match(line)
        if m_qq:
            flush()
            cur_speaker = m_qq.group("speaker").strip()
            cur_uid = (m_qq.group("uid") or "").strip()
            cur_ts = parse_timestamp(m_qq.group("dt"))
            continue
        if cur_speaker is not None:
            buf.append(line)
    flush()
    return records


def _parse_plain_lines(raw_text):
    records = []
    non_empty = [
        ln.strip() for ln in raw_text.splitlines() if ln.strip() and not SYSTEM_NOISE.match(ln.strip())
    ]
    if not non_empty:
        return []
    colon_hits = sum(
        1 for ln in non_empty[:50] if COLON_LINE_RE.match(ln) and not URL_PATTERN.match(ln)
    )
    if colon_hits >= max(2, len(non_empty[:50]) // 2):
        for ln in non_empty:
            m = COLON_LINE_RE.match(ln)
            if m and not URL_PATTERN.match(ln):
                text = clean_text(m.group("text"))
                if text:
                    records.append(ChatRecord(m.group("speaker").strip()[:40], "", text[:1000], 0))
            else:
                text = clean_text(ln)
                if text:
                    records.append(ChatRecord("群友", "", text[:1000], 0))
        return records
    for ln in non_empty:
        text = clean_text(ln)
        if text:
            records.append(ChatRecord("语录", "", text[:1000], 0))
    return records


def parse_chat_log(raw_text, fmt="auto", filename=""):
    """Parse QQ chat logs in JSON/JSONL/CSV/QQ-TXT/plain lines. Returns (detected_format, records)."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return "empty", []
    text = raw_text.lstrip("\ufeff")
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    fmt = (fmt or "auto").lower()

    if fmt in ("json", "jsonl") or (
        fmt == "auto" and (ext in ("json", "jsonl") or text.lstrip().startswith(("{", "[")))
    ):
        try:
            obj = json.loads(text)
            recs = _parse_json_items(obj)
            if recs:
                return "json", recs
        except ValueError:
            pass
        recs = _parse_jsonl(text)
        if recs:
            return "jsonl", recs
        if fmt in ("json", "jsonl") or ext in ("json", "jsonl"):
            return (ext if ext in ("json", "jsonl") else fmt), []

    if fmt == "csv" or (fmt == "auto" and ext in ("csv", "tsv")):
        recs = _parse_csv(text, filename=filename)
        if recs:
            return "csv", recs
        if fmt == "csv" or ext in ("csv", "tsv"):
            return "csv", []

    if fmt in ("qq_txt", "auto"):
        recs = _parse_qq_txt(text)
        if recs:
            return "qq_txt", recs
        if fmt == "qq_txt":
            return "qq_txt", []

    if fmt == "auto":
        first_line = text.splitlines()[0] if text.splitlines() else ""
        if any(sep in first_line for sep in (",", "\t")) and any(
            k in first_line.lower() for k in ("content", "message", "text", "内容", "消息")
        ):
            recs = _parse_csv(text, filename=filename)
            if recs:
                return "csv", recs

    return "lines", _parse_plain_lines(text)


def _unusable_reason(text):
    if not text:
        return "empty"
    if len(text) < 2:
        return "len<2"
    if URL_PATTERN.search(text):
        return "has_url"
    if MEDIA_ONLY.match(text) or EMBEDDED_MEDIA.search(text):
        return "media_only"
    if SYSTEM_NOISE.match(text):
        return "system_noise"
    if len(text) > MAX_REPLY_TOTAL_LEN:
        return "len>360"
    lines = text.splitlines()
    if len(lines) > 4:
        return "lines>4"
    if any(len(line) > MAX_REPLY_LINE_LEN for line in lines):
        return "line>180"
    return None


def _is_usable_message(text):
    return _unusable_reason(text) is None


def _same_person(speaker_a, uid_a, speaker_b, uid_b):
    if uid_a and uid_b:
        return uid_a == uid_b
    return speaker_a == speaker_b and uid_a == uid_b


def is_solo_speaker_records(records):
    """Return True when all records belong to a single speaker (no other participants)."""
    identities = set()
    for rec in records:
        ident = ("uid", rec.user_id) if rec.user_id else ("sp", rec.speaker.casefold())
        identities.add(ident)
        if len(identities) > 1:
            return False
    return len(identities) == 1


QQ_NUM_RE = re.compile(r"^[1-9][0-9]{4,14}$")


def _matches_target(record, targets):
    if not targets:
        return True
    sp = record.speaker.casefold()
    uid = record.user_id.casefold()
    for t in targets:
        if t.startswith(("qq:", "uid:")):
            want = t.split(":", 1)[1].strip()
            if want and uid and want == uid:
                return True
        elif t.startswith(("nick:", "name:")):
            want = t.split(":", 1)[1].strip()
            if want and want == sp:
                return True
        elif QQ_NUM_RE.fullmatch(t):
            # Numeric QQ filter matches account ID strictly when records carry user_id.
            if uid:
                if t == uid:
                    return True
            elif t == sp:
                return True
        else:
            if t == sp or (uid and t == uid):
                return True
    return False


def extract_pairs(records, target_speakers="", max_gap_seconds=600, max_pairs=5000):
    """Extract complete (trigger_text, reply_text, speaker, ts) dialogue pairs per conversation.

    Filtered/unusable messages still act as turn boundaries so unrelated replies are never merged.
    Pass max_pairs=None to disable truncation (used by CLI full import).
    """
    targets = [t.strip().casefold() for t in re.split(r"[,，\n]+", target_speakers or "") if t.strip()]
    turns_by_chat = {}
    chat_order = []

    for rec in records:
        ckey = rec.chat_key or ""
        if ckey not in turns_by_chat:
            turns_by_chat[ckey] = []
            chat_order.append(ckey)
        turns = turns_by_chat[ckey]
        if not _is_usable_message(rec.text):
            # Preserve turn boundary so messages on either side of images/links/long text never merge.
            if turns and turns[-1] is not None:
                turns.append(None)
            continue
        rec_lines = rec.text.splitlines()
        prev_turn = turns[-1] if turns else None
        same_sender = (
            prev_turn is not None
            and _same_person(prev_turn["speaker"], prev_turn["user_id"], rec.speaker, rec.user_id)
            and (rec.ts == 0 or prev_turn["ts"] == 0 or 0 <= rec.ts - prev_turn["ts"] <= 60)
            and len(prev_turn["lines"]) + len(rec_lines) <= 4
            and sum(len(x) for x in prev_turn["lines"])
            + sum(len(x) for x in rec_lines)
            + len(prev_turn["lines"])
            <= MAX_REPLY_TOTAL_LEN
        )
        if same_sender:
            prev_turn["lines"].extend(rec_lines)
            prev_turn["ts"] = rec.ts or prev_turn["ts"]
        else:
            turns.append(
                {
                    "speaker": rec.speaker,
                    "user_id": rec.user_id,
                    "lines": list(rec_lines),
                    "ts": rec.ts,
                }
            )

    pairs = []
    seen = set()
    for ckey in chat_order:
        turns = turns_by_chat[ckey]
        for i in range(1, len(turns)):
            prev, cur = turns[i - 1], turns[i]
            if prev is None or cur is None:
                continue
            if _same_person(prev["speaker"], prev["user_id"], cur["speaker"], cur["user_id"]):
                continue
            if prev["ts"] and cur["ts"] and (
                cur["ts"] - prev["ts"] > max_gap_seconds or cur["ts"] < prev["ts"]
            ):
                continue
            cur_rec = ChatRecord(cur["speaker"], cur["user_id"], "", cur["ts"], ckey)
            if targets and not _matches_target(cur_rec, targets):
                continue
            trigger = " / ".join(prev["lines"])[:220]
            reply = "\n".join(cur["lines"])
            if len(reply) > MAX_REPLY_TOTAL_LEN:
                continue
            key = (trigger, reply)
            if key in seen:
                continue
            seen.add(key)
            pairs.append((trigger, reply, cur["speaker"], cur["ts"]))
            if max_pairs is not None and len(pairs) >= max_pairs:
                return pairs
    return pairs


def extract_solo_entries_with_stats(records, target_speakers="", max_entries=None):
    """Extract standalone solo-speaker utterances with empty trigger_text (never fabricating triggers
    from adjacent messages by the same speaker). Returns (entries, stats).
    """
    targets = [t.strip().casefold() for t in re.split(r"[,，\n]+", target_speakers or "") if t.strip()]
    entries = []
    seen_replies = set()
    filtered = Counter()
    usable_count = 0
    duplicate_count = 0
    speaker_mismatch = 0

    for rec in records:
        if targets and not _matches_target(rec, targets):
            speaker_mismatch += 1
            continue
        reason = _unusable_reason(rec.text)
        if reason is not None:
            filtered[reason] += 1
            continue
        usable_count += 1
        if rec.text in seen_replies:
            duplicate_count += 1
            continue
        seen_replies.add(rec.text)
        entries.append(("", rec.text, rec.speaker, rec.ts))
        if max_entries is not None and len(entries) >= max_entries:
            break

    stats = {
        "total_records": len(records),
        "speaker_mismatch": speaker_mismatch,
        "filtered_total": sum(filtered.values()),
        "filtered_reasons": dict(filtered),
        "usable_count": usable_count,
        "duplicate_count": duplicate_count,
        "kept_count": len(entries),
    }
    return entries, stats


def extract_solo_entries(records, target_speakers="", max_entries=None):
    entries, _ = extract_solo_entries_with_stats(
        records, target_speakers=target_speakers, max_entries=max_entries
    )
    return entries


def extract_quote_candidates(records, target_speakers="", limit=60):
    """Extract punchy short phrases suitable for the quote bank."""
    targets = [t.strip().casefold() for t in re.split(r"[,，\n]+", target_speakers or "") if t.strip()]
    out = []
    seen = set()
    for rec in records:
        if targets and not _matches_target(rec, targets):
            continue
        q = sanitize_quote_text(rec.text)
        if not q or len(q) < 2 or len(q) > 80:
            continue
        if q in seen:
            continue
        seen.add(q)
        out.append(q)
        if len(out) >= limit:
            break
    return out


def tokenize_terms(text):
    """Produce word + Chinese bigram tokens for inverted index & lexical scoring."""
    toks = []
    for piece in TOKEN_RE.findall((text or "").lower()):
        if piece.isascii():
            toks.append(piece)
        else:
            if len(piece) <= 2:
                toks.append(piece)
            else:
                for i in range(len(piece) - 1):
                    toks.append(piece[i : i + 2])
    return toks


def retrieve_corpus(query, rows, top_k=5, total_docs=None, df_map=None):
    """Rank (trigger_text, reply_text, speaker) rows against query using exact match + BM25 overlap."""
    q_clean = (query or "").strip()
    if not q_clean or not rows:
        return []
    q_toks = tokenize_terms(q_clean)
    q_set = set(q_toks)
    n = total_docs or len(rows)
    df = Counter(df_map) if df_map is not None else Counter()
    doc_toks = []
    for trigger, reply, speaker in rows:
        t_toks = set(tokenize_terms(trigger)) if q_set else set()
        r_toks = set(tokenize_terms(reply)) if q_set else set()
        doc_toks.append((t_toks, r_toks))
        if df_map is None and q_set:
            for tok in t_toks | r_toks:
                if tok in q_set:
                    df[tok] += 1

    scored = []
    for idx, (trigger, reply, speaker) in enumerate(rows):
        t_toks, r_toks = doc_toks[idx]
        t_overlap = q_set & t_toks
        r_overlap = q_set & r_toks
        trig_clean = trigger.strip()
        rep_clean = reply.strip()
        solo = not trig_clean

        if solo:
            exact = q_clean == rep_clean
            substr = (not exact) and (q_clean in rep_clean)
            if not r_overlap and not exact and not substr:
                continue
            norm_score = 0.0
            if q_set and r_overlap:
                score = 0.0
                for tok in r_overlap:
                    idf = math.log(1.0 + (n + 1.0) / (df[tok] + 1.0))
                    score += 1.4 * idf
                denom = math.sqrt(len(q_set) * max(1, len(r_toks)))
                coverage = len(r_overlap) / len(q_set)
                norm_score = (score / max(1.0, denom)) * (0.35 + 0.65 * coverage)
            if exact:
                norm_score += 3.0
            elif substr:
                norm_score += 1.2
        else:
            exact = q_clean == trig_clean
            substr = (not exact) and (q_clean in trig_clean)
            if not t_overlap and not r_overlap and not exact and not substr:
                continue
            norm_score = 0.0
            if q_set and (t_overlap or r_overlap):
                score = 0.0
                for tok in t_overlap:
                    idf = math.log(1.0 + (n + 1.0) / (df[tok] + 1.0))
                    score += 2.0 * idf
                for tok in r_overlap - t_overlap:
                    idf = math.log(1.0 + (n + 1.0) / (df[tok] + 1.0))
                    score += 0.6 * idf
                denom = math.sqrt(len(q_set) * max(1, len(t_toks)))
                norm_score = score / max(1.0, denom)
            if exact:
                norm_score += 3.0
            elif substr:
                norm_score += 1.5
        scored.append(
            {
                "trigger": trigger,
                "reply": reply,
                "speaker": speaker,
                "score": round(norm_score, 4),
            }
        )
    scored.sort(key=lambda item: item["score"], reverse=True)
    deduped = []
    seen_out = set()
    for item in scored:
        key = (item["trigger"], item["reply"])
        if key in seen_out:
            continue
        seen_out.add(key)
        deduped.append(item)
        if len(deduped) >= top_k:
            break
    return deduped
