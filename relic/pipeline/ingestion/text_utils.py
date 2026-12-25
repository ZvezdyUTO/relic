"""Text normalization, tokenization, usability checks, and BM25 lexical scoring."""

from __future__ import annotations

import html
import math
import re
from collections import Counter
from datetime import datetime
from typing import Any

CQ_PATTERN = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]")
URL_PATTERN = re.compile(
    r"(?:https?://|(?<![\w@])www\.|"
    r"(?<![a-z0-9_@.-])(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|app|dev|co|cc|me|ai|tv|link|xyz|uk|jp|edu|gov|gg|top|site|info|biz|de|fr|ru|us|ca|au|hk|tw|sg)(?![a-z0-9_-]))"
    r"[^\s<>，。！？、；）】]*",
    re.IGNORECASE,
)
CTRL_PATTERN = re.compile(r"[\x00-\x08\x0b-\x1f\u200b-\u200f\ufeff]")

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


def strip_leading_bot_mention(text: str | None, bot_name: str) -> str:
    """Strip leading bot addressing for clean corpus lookup."""
    s = (text or "").strip()
    if bot_name:
        cleaned = re.sub(
            r"^(?:@?" + re.escape(bot_name) + r")[\s,，:：]+",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip()
        if cleaned:
            s = cleaned
    return s


def parse_timestamp(val: Any) -> int:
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


def _decode_cq_value(v: str) -> str:
    return (
        html.unescape(v)
        .replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def clean_text(text: str | None) -> str:
    if not text:
        return ""

    def repl(match: re.Match[str]) -> str:
        kind = match.group(1).lower()
        raw_params = match.group(2) or ""
        params: dict[str, str] = {}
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

    cleaned = CQ_PATTERN.sub(repl, text)
    cleaned = cleaned.replace("\t", " ")
    cleaned = CTRL_PATTERN.sub("", cleaned)
    lines = [line.strip() for line in cleaned.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [line for line in lines if line]
    return "\n".join(lines).strip()


def segments_to_text(message: Any) -> str:
    """Convert OneBot v11 message array or CQ string into clean plain text."""
    if isinstance(message, list):
        parts: list[str] = []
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


def sanitize_quote_text(text: str | None) -> str:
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


def unusable_reason(text: str | None) -> str | None:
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


def is_usable_message(text: str | None) -> bool:
    return unusable_reason(text) is None


def tokenize_terms(text: str | None) -> list[str]:
    """Produce word + Chinese bigram tokens for inverted index & lexical scoring."""
    toks: list[str] = []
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


def retrieve_corpus_bm25(
    query: str,
    rows: list[tuple[str, str, Any]],
    top_k: int = 5,
    total_docs: int | None = None,
    df_map: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Rank (trigger_text, reply_text, tag_or_speaker) rows against query using exact match + BM25 overlap."""
    q_clean = (query or "").strip()
    if not q_clean or not rows:
        return []
    q_toks = tokenize_terms(q_clean)
    q_set = set(q_toks)
    n = total_docs or len(rows)
    df = Counter(df_map) if df_map is not None else Counter()
    doc_toks: list[tuple[set[str], set[str]]] = []
    for trigger, reply, _speaker in rows:
        t_toks = set(tokenize_terms(trigger)) if q_set else set()
        r_toks = set(tokenize_terms(reply)) if q_set else set()
        doc_toks.append((t_toks, r_toks))
        if df_map is None and q_set:
            for tok in t_toks | r_toks:
                if tok in q_set:
                    df[tok] += 1

    scored: list[dict[str, Any]] = []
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
    deduped: list[dict[str, Any]] = []
    seen_out: set[tuple[str, str]] = set()
    for item in scored:
        key = (item["trigger"], item["reply"])
        if key in seen_out:
            continue
        seen_out.add(key)
        deduped.append(item)
        if len(deduped) >= top_k:
            break
    return deduped
