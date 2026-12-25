"""Pluggable chat log parser registry supporting JSON, JSONL, CSV/TSV, QQ TXT, plain lines, and custom formats."""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any

from relic.domain.models import ChatRecord
from relic.domain.ports import ChatLogParser
from relic.pipeline.ingestion.text_utils import (
    SYSTEM_NOISE,
    URL_PATTERN,
    clean_text,
    parse_timestamp,
    segments_to_text,
)

QQ_HEADER_RE = re.compile(
    r"^(?P<dt>\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)\s+"
    r"(?P<speaker>.+?)(?:[(（<](?P<uid>[^()（）<>]{3,64})[)）>])?\s*$"
)
BRACKET_LINE_RE = re.compile(
    r"^\[(?P<dt>\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)\]\s*"
    r"(?P<speaker>[^:：]{1,40})[:：]\s*(?P<text>.+)$"
)
INLINE_DT_RE = re.compile(
    r"^(?P<dt>\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}(?::\d{2})?)\s+"
    r"(?P<speaker>[^:：()（）]{1,40})[:：]\s*(?P<text>.+)$"
)
COLON_LINE_RE = re.compile(r"^(?P<speaker>[^\s:：]{1,24})(?:：\s*|:\s+)(?P<text>.+)$")


def _private_chat_key(explicit_chat: str, self_str: str, uid: str, target_str: str) -> str:
    if explicit_chat:
        return f"p:{self_str}:{explicit_chat}" if self_str else f"p:{explicit_chat}"
    participants = sorted({p for p in (uid, target_str, self_str) if p})
    if len(participants) >= 2:
        return "p:" + ":".join(participants)
    if participants:
        return "p:" + participants[0]
    return ""


def parse_json_items(obj: Any) -> list[ChatRecord]:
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

    records: list[ChatRecord] = []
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


class JsonChatParser:
    format_id = "json"

    def can_parse(self, raw_text: str, fmt_hint: str, filename: str) -> bool:
        ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
        return fmt_hint == "json" or (
            fmt_hint == "auto"
            and (ext in ("json", "jsonl") or raw_text.lstrip().startswith(("{", "[")))
        )

    def parse(self, raw_text: str, filename: str = "") -> list[ChatRecord]:
        _ = filename
        try:
            obj = json.loads(raw_text)
        except ValueError:
            return []
        return parse_json_items(obj)


class JsonlChatParser:
    format_id = "jsonl"

    def can_parse(self, raw_text: str, fmt_hint: str, filename: str) -> bool:
        ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
        return fmt_hint in ("json", "jsonl") or (
            fmt_hint == "auto"
            and (ext in ("json", "jsonl") or raw_text.lstrip().startswith(("{", "[")))
        )

    def parse(self, raw_text: str, filename: str = "") -> list[ChatRecord]:
        _ = filename
        items: list[dict[str, Any]] = []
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
        return parse_json_items(items)


class CsvChatParser:
    format_id = "csv"

    def can_parse(self, raw_text: str, fmt_hint: str, filename: str) -> bool:
        ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
        if fmt_hint == "csv" or (fmt_hint == "auto" and ext in ("csv", "tsv")):
            return True
        if fmt_hint == "auto":
            first_line = raw_text.splitlines()[0] if raw_text.splitlines() else ""
            return any(sep in first_line for sep in (",", "\t")) and any(
                k in first_line.lower() for k in ("content", "message", "text", "内容", "消息")
            )
        return False

    def parse(self, raw_text: str, filename: str = "") -> list[ChatRecord]:
        header_line = next((ln for ln in raw_text.splitlines() if ln.strip()), "")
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

        def pick(*names: str) -> str | None:
            for n in names:
                if n in fields:
                    return fields[n]
            return None

        col_text = pick("text", "content", "message", "msg", "内容", "消息", "正文")
        if not col_text:
            return []
        col_speaker = pick(
            "speaker", "sender", "nickname", "nick", "name", "user", "发送者", "昵称", "发言人"
        )
        col_uid = pick("user_id", "uid", "qq", "uin", "qq号")
        col_self = pick("self_id", "account_id", "bot_qq")
        col_target = pick("target_id", "peer_id", "receiver_id", "to_id")
        col_ts = pick("time", "timestamp", "ts", "date", "时间", "日期")
        col_msg_type = pick("message_type", "chat_type", "type", "会话类型")
        col_group = pick("group_id", "群号")
        col_chat = pick("chat_id", "conversation_id", "room_id", "会话", "聊天对象")

        records: list[ChatRecord] = []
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


class QqTxtChatParser:
    format_id = "qq_txt"

    def can_parse(self, raw_text: str, fmt_hint: str, filename: str) -> bool:
        _ = (raw_text, filename)
        return fmt_hint in ("qq_txt", "auto")

    def parse(self, raw_text: str, filename: str = "") -> list[ChatRecord]:
        _ = filename
        records: list[ChatRecord] = []
        cur_speaker: str | None = None
        cur_uid = ""
        cur_ts = 0
        cur_chat = ""
        chat_seq = 0
        buf: list[str] = []

        def flush() -> None:
            nonlocal buf
            if cur_speaker is not None and buf:
                text = clean_text("\n".join(buf))
                if text and not SYSTEM_NOISE.match(text):
                    records.append(
                        ChatRecord(cur_speaker[:40], cur_uid[:32], text[:1000], cur_ts, cur_chat)
                    )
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


class PlainLinesParser:
    format_id = "lines"

    def can_parse(self, raw_text: str, fmt_hint: str, filename: str) -> bool:
        _ = (raw_text, filename)
        return fmt_hint in ("lines", "auto")

    def parse(self, raw_text: str, filename: str = "") -> list[ChatRecord]:
        _ = filename
        records: list[ChatRecord] = []
        non_empty = [
            ln.strip()
            for ln in raw_text.splitlines()
            if ln.strip() and not SYSTEM_NOISE.match(ln.strip())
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
                        records.append(
                            ChatRecord(m.group("speaker").strip()[:40], "", text[:1000], 0)
                        )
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


class ParserRegistry:
    """Extensible registry of offline chat log parsers."""

    def __init__(self) -> None:
        self._custom_parsers: list[ChatLogParser] = []
        self._json = JsonChatParser()
        self._jsonl = JsonlChatParser()
        self._csv = CsvChatParser()
        self._qq_txt = QqTxtChatParser()
        self._lines = PlainLinesParser()

    def register(self, parser: ChatLogParser) -> None:
        self._custom_parsers = [
            p for p in self._custom_parsers if p.format_id != parser.format_id
        ]
        self._custom_parsers.insert(0, parser)

    def parse(
        self,
        raw_text: str,
        fmt: str = "auto",
        filename: str = "",
    ) -> tuple[str, list[ChatRecord]]:
        if not isinstance(raw_text, str) or not raw_text.strip():
            return "empty", []
        text = raw_text.lstrip("\ufeff")
        ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
        fmt_norm = (fmt or "auto").lower()

        for custom in self._custom_parsers:
            if fmt_norm == custom.format_id or custom.can_parse(text, fmt_norm, filename):
                recs = custom.parse(text, filename=filename)
                if recs or fmt_norm == custom.format_id:
                    return custom.format_id, recs

        if fmt_norm in ("json", "jsonl") or (
            fmt_norm == "auto" and (ext in ("json", "jsonl") or text.lstrip().startswith(("{", "[")))
        ):
            recs = self._json.parse(text, filename)
            if recs:
                return "json", recs
            recs = self._jsonl.parse(text, filename)
            if recs:
                return "jsonl", recs
            if fmt_norm in ("json", "jsonl") or ext in ("json", "jsonl"):
                return (ext if ext in ("json", "jsonl") else fmt_norm), []

        if fmt_norm == "csv" or (fmt_norm == "auto" and ext in ("csv", "tsv")):
            recs = self._csv.parse(text, filename)
            if recs:
                return "csv", recs
            if fmt_norm == "csv" or ext in ("csv", "tsv"):
                return "csv", []

        if fmt_norm in ("qq_txt", "auto"):
            recs = self._qq_txt.parse(text, filename)
            if recs:
                return "qq_txt", recs
            if fmt_norm == "qq_txt":
                return "qq_txt", []

        if fmt_norm == "auto" and self._csv.can_parse(text, fmt_norm, filename):
            recs = self._csv.parse(text, filename)
            if recs:
                return "csv", recs

        return "lines", self._lines.parse(text, filename)


DEFAULT_PARSER_REGISTRY = ParserRegistry()


def register_chat_parser(parser: ChatLogParser) -> None:
    DEFAULT_PARSER_REGISTRY.register(parser)


def parse_chat_log(
    raw_text: str,
    fmt: str = "auto",
    filename: str = "",
) -> tuple[str, list[ChatRecord]]:
    return DEFAULT_PARSER_REGISTRY.parse(raw_text, fmt=fmt, filename=filename)
