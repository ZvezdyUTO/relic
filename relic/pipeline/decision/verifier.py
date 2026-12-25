"""Dual ID+text verification parser ('编号用来找，原文用来对') with text recovery and truncation on mismatch."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from relic.domain.models import CANDIDATE_RANK_WEIGHTS
from relic.domain.pipeline import CandidateItem, VerifiedCandidate
from relic.pipeline.decision.catalog import (
    CorpusCatalog,
    StickerCatalog,
    normalize_for_match,
    single_line_display,
)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$", re.MULTILINE)
_CANDIDATE_HEADER_RE = re.compile(
    r"^\s*(?:\*{0,2}\s*)?(?:回复|候选|方案|Candidate)\s*([1-9])\s*(?:\*{0,2}\s*)?[:：\-]?\s*(.*)$",
    re.IGNORECASE,
)
_STICKER_LINE_RE = re.compile(r"^\s*[-*•]?\s*[Ee](\d{1,9})\s*[:：]\s*(.*)$")
_TEXT_LINE_RE = re.compile(r"^\s*[-*•]?\s*#?(\d{1,9})\s*[:：]\s*(.+)$")
_SILENT_ONLY_RE = re.compile(r"^(?:沉默|保持沉默|不回复|跳过|无合适回复|silent|none)[。！!.?\s]*$", re.IGNORECASE)


@dataclass(slots=True)
class VerificationResult:
    candidates: list[VerifiedCandidate] = field(default_factory=list)
    explicit_silent: bool = False
    matched_by_id: int = 0
    recovered_by_text: int = 0
    recovered_stickers: int = 0
    truncated_candidates: int = 0
    dropped_lines: list[str] = field(default_factory=list)

    def to_stats_dict(self) -> dict[str, Any]:
        return {
            "candidate_count": len(self.candidates),
            "explicit_silent": self.explicit_silent,
            "matched_by_id": self.matched_by_id,
            "recovered_by_text": self.recovered_by_text,
            "recovered_stickers": self.recovered_stickers,
            "truncated_candidates": self.truncated_candidates,
            "dropped_count": len(self.dropped_lines),
            "dropped_preview": self.dropped_lines[:5],
        }


def _bounded_levenshtein(a: str, b: str, max_dist: int = 2) -> int:
    if abs(len(a) - len(b)) > max_dist:
        return max_dist + 1
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * len(b)
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            curr[j] = val
            if val < row_min:
                row_min = val
        if row_min > max_dist:
            return max_dist + 1
        prev = curr
    return prev[-1]


def texts_roughly_match(claimed: str, canonical: str) -> bool:
    """Check whether model-copied text roughly matches the canonical corpus line (punctuation/typo/prefix tolerant)."""
    c_strip = claimed.strip()
    if not c_strip:
        return False
    if c_strip == canonical or c_strip == canonical.strip() or c_strip == single_line_display(canonical):
        return True
    na = normalize_for_match(c_strip)
    nb = normalize_for_match(canonical)
    if not na or not nb:
        return False
    if na == nb:
        return True
    # Allow prefix copy ("或者只抄了开头") when prefix is substantial enough to prove intent.
    if nb.startswith(na) and (len(na) >= 4 or (len(nb) >= 2 and len(na) / len(nb) >= 0.5)):
        return True
    if len(na) >= 4 and len(nb) >= 4:
        max_err = 1 if min(len(na), len(nb)) <= 5 else 2
        if _bounded_levenshtein(na, nb, max_dist=max_err) <= max_err:
            return True
        if SequenceMatcher(None, na, nb).ratio() >= 0.78:
            return True
    return False


def _recover_corpus_id_by_text(claimed: str, catalog: CorpusCatalog) -> int | None:
    c_strip = claimed.strip()
    if not c_strip:
        return None
    exact = catalog.exact_to_id.get(c_strip)
    if exact is not None:
        return exact
    norm = normalize_for_match(c_strip)
    if norm:
        return catalog.norm_to_id.get(norm)
    return None


def _recover_sticker_by_label(claimed_label: str, stickers: StickerCatalog) -> int | None:
    s = claimed_label.strip()
    if not s:
        return None
    direct = stickers.label_to_num.get(s)
    if direct is not None:
        return direct
    norm = normalize_for_match(s)
    if norm:
        return stickers.label_to_num.get(norm)
    return None


def _strip_reasoning(raw_text: str) -> str:
    cleaned = _THINK_BLOCK_RE.sub("", raw_text or "")
    # Handle unclosed <think> tag if model was cut off mid-thought
    if "<think>" in cleaned.lower():
        idx = cleaned.lower().find("<think>")
        cleaned = cleaned[:idx]
    cleaned = _CODE_FENCE_RE.sub("", cleaned)
    return cleaned.strip()


def parse_and_verify_candidates(
    raw_text: str,
    corpus: CorpusCatalog,
    stickers: StickerCatalog,
    *,
    max_bubbles: int = 5,
    allow_silent: bool = False,
    rank_weights: tuple[int, ...] = CANDIDATE_RANK_WEIGHTS,
) -> VerificationResult:
    """Parse ranked candidate blocks and dual-verify every line (ID + verbatim text) against canonical catalogs."""
    result = VerificationResult()
    cleaned = _strip_reasoning(raw_text)
    if not cleaned:
        return result

    if allow_silent and _SILENT_ONLY_RE.fullmatch(cleaned):
        result.explicit_silent = True
        return result

    blocks: list[tuple[int, list[str]]] = []
    current_rank: int | None = None
    current_lines: list[str] = []

    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        hdr = _CANDIDATE_HEADER_RE.match(line)
        if hdr:
            if current_rank is not None and current_lines:
                blocks.append((current_rank, current_lines))
            current_rank = int(hdr.group(1))
            current_lines = []
            tail = hdr.group(2).strip()
            if tail:
                current_lines.append(tail)
            continue
        if current_rank is None:
            # Tolerate responses that omit "回复1：" and start directly with "8: ..." / "E1: ..."
            if _STICKER_LINE_RE.match(line) or _TEXT_LINE_RE.match(line):
                current_rank = 1
                current_lines = [line]
            continue
        current_lines.append(line)

    if current_rank is not None and current_lines:
        blocks.append((current_rank, current_lines))

    if not blocks:
        if allow_silent and _SILENT_ONLY_RE.search(cleaned):
            result.explicit_silent = True
        return result

    max_text = max(1, min(8, int(max_bubbles)))
    seen_ranks: set[int] = set()
    for raw_rank, lines in blocks:
        if raw_rank in seen_ranks or raw_rank < 1 or raw_rank > len(rank_weights):
            continue
        seen_ranks.add(raw_rank)
        weight = int(rank_weights[raw_rank - 1])
        items: list[CandidateItem] = []
        seen_texts: set[str] = set()
        text_count = 0
        has_sticker = False
        truncated = False
        dropped: list[str] = []

        for line in lines:
            stk_m = _STICKER_LINE_RE.match(line)
            if stk_m:
                if has_sticker:
                    # Each candidate carries at most 1 sticker.
                    continue
                if stickers.count == 0:
                    dropped.append(line[:100])
                    truncated = True
                    break
                num = int(stk_m.group(1))
                claimed_label = stk_m.group(2).strip()
                entry = stickers.by_num.get(num)
                if entry is not None and claimed_label and texts_roughly_match(claimed_label, entry[1]):
                    items.append(
                        CandidateItem(
                            kind="sticker",
                            text=entry[1],
                            sticker_id=entry[0],
                            short_id=f"E{num}",
                            recovery="id_match",
                        )
                    )
                    has_sticker = True
                    result.matched_by_id += 1
                    continue
                rec_num = _recover_sticker_by_label(claimed_label, stickers)
                if rec_num is not None:
                    rec_id, rec_label = stickers.by_num[rec_num]
                    items.append(
                        CandidateItem(
                            kind="sticker",
                            text=rec_label,
                            sticker_id=rec_id,
                            short_id=f"E{rec_num}",
                            recovery="label_recovery",
                        )
                    )
                    has_sticker = True
                    result.recovered_stickers += 1
                    continue
                dropped.append(line[:100])
                truncated = True
                break

            txt_m = _TEXT_LINE_RE.match(line)
            if txt_m:
                num = int(txt_m.group(1))
                claimed_text = txt_m.group(2).strip()
                canonical = corpus.by_id.get(num)
                chosen_id: int | None = None
                recovery = ""
                if canonical is not None and texts_roughly_match(claimed_text, canonical):
                    chosen_id = num
                    recovery = "id_match"
                else:
                    rec_id = _recover_corpus_id_by_text(claimed_text, corpus)
                    if rec_id is not None:
                        chosen_id = rec_id
                        recovery = "text_recovery"

                if chosen_id is None:
                    # Neither ID nor text matches corpus -> drop this line AND truncate remainder!
                    dropped.append(line[:100])
                    truncated = True
                    break

                canon_text = corpus.by_id[chosen_id]
                if canon_text in seen_texts:
                    continue
                if text_count >= max_text:
                    break
                seen_texts.add(canon_text)
                text_count += 1
                items.append(
                    CandidateItem(
                        kind="text",
                        text=canon_text,
                        short_id=str(chosen_id),
                        recovery=recovery,
                    )
                )
                if recovery == "id_match":
                    result.matched_by_id += 1
                else:
                    result.recovered_by_text += 1
                continue

            # Bare line without ID: only accept if it is an exact verbatim corpus line; else truncate!
            bare_id = corpus.exact_to_id.get(line)
            if bare_id is not None:
                canon_text = corpus.by_id[bare_id]
                if canon_text not in seen_texts and text_count < max_text:
                    seen_texts.add(canon_text)
                    text_count += 1
                    items.append(
                        CandidateItem(
                            kind="text",
                            text=canon_text,
                            short_id=str(bare_id),
                            recovery="text_recovery",
                        )
                    )
                    result.recovered_by_text += 1
                    continue
            dropped.append(line[:100])
            truncated = True
            break

        if truncated:
            result.truncated_candidates += 1
            result.dropped_lines.extend(dropped)

        if items:
            result.candidates.append(
                VerifiedCandidate(
                    rank=raw_rank,
                    weight=weight,
                    items=items,
                    truncated=truncated,
                    dropped_lines=dropped,
                )
            )

    result.candidates.sort(key=lambda c: c.rank)
    return result
