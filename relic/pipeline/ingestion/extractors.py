"""Dialogue pair and solo-speaker utterance extractors."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from relic.domain.models import ChatRecord
from relic.pipeline.ingestion.text_utils import (
    MAX_REPLY_TOTAL_LEN,
    sanitize_quote_text,
    unusable_reason,
)

QQ_NUM_RE = re.compile(r"^[1-9][0-9]{4,14}$")


def _same_person(speaker_a: str, uid_a: str, speaker_b: str, uid_b: str) -> bool:
    if uid_a and uid_b:
        return uid_a == uid_b
    return speaker_a == speaker_b and uid_a == uid_b


def is_solo_speaker_records(records: list[ChatRecord]) -> bool:
    """Return True when all records belong to a single speaker (no other participants)."""
    identities: set[tuple[str, str]] = set()
    for rec in records:
        ident = ("uid", rec.user_id) if rec.user_id else ("sp", rec.speaker.casefold())
        identities.add(ident)
        if len(identities) > 1:
            return False
    return len(identities) == 1


def _matches_target(record: ChatRecord, targets: list[str]) -> bool:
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
            if uid:
                if t == uid:
                    return True
            elif t == sp:
                return True
        else:
            if t == sp or (uid and t == uid):
                return True
    return False


def extract_pairs_with_stats(
    records: list[ChatRecord],
    target_speakers: str = "",
    max_gap_seconds: int = 600,
    max_pairs: int | None = 5000,
) -> tuple[list[tuple[str, str, str, int]], dict[str, Any]]:
    """Extract (trigger_text, reply_text, speaker, ts) dialogue pairs with filter/drop diagnostics."""
    targets = [
        t.strip().casefold() for t in re.split(r"[,，\n]+", target_speakers or "") if t.strip()
    ]
    turns_by_chat: dict[str, list[dict[str, Any] | None]] = {}
    chat_order: list[str] = []
    filtered: Counter[str] = Counter()
    speaker_mismatch = 0
    time_gap_skipped = 0
    duplicate_count = 0

    for rec in records:
        ckey = rec.chat_key or ""
        if ckey not in turns_by_chat:
            turns_by_chat[ckey] = []
            chat_order.append(ckey)
        turns = turns_by_chat[ckey]
        reason = unusable_reason(rec.text)
        if reason is not None:
            filtered[reason] += 1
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
        if same_sender and prev_turn is not None:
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

    pairs: list[tuple[str, str, str, int]] = []
    seen: set[tuple[str, str]] = set()
    reached_limit = False
    for ckey in chat_order:
        if reached_limit:
            break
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
                time_gap_skipped += 1
                continue
            cur_rec = ChatRecord(cur["speaker"], cur["user_id"], "", cur["ts"], ckey)
            if targets and not _matches_target(cur_rec, targets):
                speaker_mismatch += 1
                continue
            trigger = " / ".join(prev["lines"])[:220]
            reply = "\n".join(cur["lines"])
            if len(reply) > MAX_REPLY_TOTAL_LEN:
                filtered["len>360"] += 1
                continue
            key = (trigger, reply)
            if key in seen:
                duplicate_count += 1
                continue
            seen.add(key)
            pairs.append((trigger, reply, cur["speaker"], cur["ts"]))
            if max_pairs is not None and len(pairs) >= max_pairs:
                reached_limit = True
                break

    stats = {
        "total_records": len(records),
        "speaker_mismatch": speaker_mismatch,
        "time_gap_skipped": time_gap_skipped,
        "filtered_total": sum(filtered.values()),
        "filtered_reasons": dict(filtered),
        "duplicate_count": duplicate_count,
        "kept_count": len(pairs),
    }
    return pairs, stats


def extract_pairs(
    records: list[ChatRecord],
    target_speakers: str = "",
    max_gap_seconds: int = 600,
    max_pairs: int | None = 5000,
) -> list[tuple[str, str, str, int]]:
    """Extract complete (trigger_text, reply_text, speaker, ts) dialogue pairs per conversation."""
    pairs, _ = extract_pairs_with_stats(
        records,
        target_speakers=target_speakers,
        max_gap_seconds=max_gap_seconds,
        max_pairs=max_pairs,
    )
    return pairs


def extract_solo_entries_with_stats(
    records: list[ChatRecord],
    target_speakers: str = "",
    max_entries: int | None = None,
) -> tuple[list[tuple[str, str, str, int]], dict[str, Any]]:
    targets = [
        t.strip().casefold() for t in re.split(r"[,，\n]+", target_speakers or "") if t.strip()
    ]
    entries: list[tuple[str, str, str, int]] = []
    seen_replies: set[str] = set()
    filtered: Counter[str] = Counter()
    usable_count = 0
    duplicate_count = 0
    speaker_mismatch = 0

    for rec in records:
        if targets and not _matches_target(rec, targets):
            speaker_mismatch += 1
            continue
        reason = unusable_reason(rec.text)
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


def extract_solo_entries(
    records: list[ChatRecord],
    target_speakers: str = "",
    max_entries: int | None = None,
) -> list[tuple[str, str, str, int]]:
    entries, _ = extract_solo_entries_with_stats(
        records, target_speakers=target_speakers, max_entries=max_entries
    )
    return entries


def extract_quote_candidates(
    records: list[ChatRecord],
    target_speakers: str = "",
    limit: int = 60,
) -> list[str]:
    targets = [
        t.strip().casefold() for t in re.split(r"[,，\n]+", target_speakers or "") if t.strip()
    ]
    out: list[str] = []
    seen: set[str] = set()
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
