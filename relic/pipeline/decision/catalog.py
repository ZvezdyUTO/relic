"""Full-corpus deduplication, short numeric ID packing, sticker allowlist packing, and context budget guard."""

from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from relic.domain.models import text_digest
from relic.pipeline.ingestion.text_utils import retrieve_corpus_bm25

DEFAULT_MAX_CORPUS_CHARS = 240_000
_NORM_STRIP_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def max_corpus_chars_budget() -> int:
    raw = (os.getenv("RELIC_MAX_CORPUS_CHARS") or "").strip()
    if raw:
        try:
            val = int(raw)
            if 4_000 <= val <= 1_000_000:
                return val
        except ValueError:
            pass
    return DEFAULT_MAX_CORPUS_CHARS


def normalize_for_match(text: str | None) -> str:
    """Fold full/half-width, case, whitespace, and punctuation for tolerant dual verification."""
    if not text:
        return ""
    folded = unicodedata.normalize("NFKC", str(text)).casefold()
    return _NORM_STRIP_RE.sub("", folded)


def single_line_display(text: str) -> str:
    """Render multi-line canonical utterances on one line inside the prompt catalog without altering stored text."""
    return " / ".join(part.strip() for part in text.splitlines() if part.strip()) or text.strip()


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = len(text) - ascii_chars
    return int(non_ascii * 0.72 + ascii_chars * 0.42)


@dataclass(slots=True)
class CorpusCatalog:
    """Deduplicated corpus indexed by compact 1-based numeric IDs for full-corpus prompt selection."""

    entries: tuple[tuple[int, str], ...]
    by_id: dict[int, str]
    exact_to_id: dict[str, int]
    norm_to_id: dict[str, int | None]
    hash_to_id: dict[str, int]
    formatted_block: str
    total_rows: int = 0
    digest: str = ""
    est_tokens: int = 0

    @property
    def unique_count(self) -> int:
        return len(self.entries)

    @property
    def total_chars(self) -> int:
        return len(self.formatted_block)

    def resolve_avoid_lines(
        self,
        avoid_hashes: Iterable[str],
        *,
        limit: int = 400,
    ) -> list[str]:
        """Convert avoided text hashes into concise `id: text` lines for the prompt avoidance section."""
        out: list[str] = []
        seen_ids: set[int] = set()
        for h in avoid_hashes:
            cid = self.hash_to_id.get(str(h))
            if cid is None or cid in seen_ids:
                continue
            seen_ids.add(cid)
            out.append(f"{cid}: {single_line_display(self.by_id[cid])}")
            if len(out) >= limit:
                break
        return out


@dataclass(slots=True)
class StickerCatalog:
    """Deterministic `E<n>: <label>` allowlist for enabled character stickers."""

    entries: tuple[tuple[int, str, str], ...] = ()  # (short_num, asset_id, label)
    by_num: dict[int, tuple[str, str]] = field(default_factory=dict)
    id_to_num: dict[str, int] = field(default_factory=dict)
    label_to_num: dict[str, int | None] = field(default_factory=dict)
    formatted_block: str = ""

    @property
    def count(self) -> int:
        return len(self.entries)

    def resolve_avoid_lines(self, avoid_sticker_ids: Iterable[str]) -> list[str]:
        out: list[str] = []
        for sid in sorted(set(str(x) for x in avoid_sticker_ids)):
            num = self.id_to_num.get(sid)
            if num is not None:
                _, label = self.by_num[num]
                out.append(f"E{num}: {label}")
        return out


def _build_catalog_from_indexed(
    indexed_entries: Sequence[tuple[int, str]],
    *,
    total_rows: int | None = None,
    digest: str = "",
) -> CorpusCatalog:
    entries: list[tuple[int, str]] = []
    by_id: dict[int, str] = {}
    exact_to_id: dict[str, int] = {}
    norm_to_id: dict[str, int | None] = {}
    hash_to_id: dict[str, int] = {}
    prompt_lines: list[str] = []

    seen: set[str] = set()
    for cid, raw in indexed_entries:
        if not isinstance(raw, str) or not raw.strip() or raw in seen:
            continue
        seen.add(raw)
        entries.append((cid, raw))
        by_id[cid] = raw
        disp = single_line_display(raw)
        exact_to_id.setdefault(raw, cid)
        exact_to_id.setdefault(raw.strip(), cid)
        exact_to_id.setdefault(disp, cid)
        norm = normalize_for_match(raw)
        if norm:
            if norm not in norm_to_id:
                norm_to_id[norm] = cid
            elif norm_to_id[norm] != cid:
                norm_to_id[norm] = None  # Ambiguous across multiple utterances
        hash_to_id[text_digest(raw)] = cid
        prompt_lines.append(f"{cid}: {disp}")

    formatted = "\n".join(prompt_lines)
    eff_digest = digest or hashlib.sha256(formatted.encode("utf-8")).hexdigest()[:16]
    return CorpusCatalog(
        entries=tuple(entries),
        by_id=by_id,
        exact_to_id=exact_to_id,
        norm_to_id=norm_to_id,
        hash_to_id=hash_to_id,
        formatted_block=formatted,
        total_rows=total_rows if total_rows is not None else len(entries),
        digest=eff_digest,
        est_tokens=estimate_tokens(formatted),
    )


def build_corpus_catalog(
    unique_replies: Sequence[str],
    *,
    total_rows: int | None = None,
    digest: str = "",
) -> CorpusCatalog:
    deduped: list[tuple[int, str]] = []
    seen: set[str] = set()
    for raw in unique_replies:
        if not isinstance(raw, str) or not raw.strip() or raw in seen:
            continue
        seen.add(raw)
        deduped.append((len(deduped) + 1, raw))
    return _build_catalog_from_indexed(deduped, total_rows=total_rows, digest=digest)


def build_catalog_from_hits(hits: Sequence[dict[str, Any]]) -> CorpusCatalog:
    replies = [str(h["reply"]) for h in hits if isinstance(h, dict) and h.get("reply")]
    return build_corpus_catalog(replies, total_rows=len(hits))


def build_sticker_catalog(labels: Mapping[str, str] | None) -> StickerCatalog:
    if not labels:
        return StickerCatalog()
    # Deterministic sort by asset_id keeps the static prompt prefix stable for KV/Prefix Caching.
    ordered = sorted(
        ((str(k), str(v).strip()) for k, v in labels.items() if str(k) and str(v).strip()),
        key=lambda kv: kv[0],
    )
    entries: list[tuple[int, str, str]] = []
    by_num: dict[int, tuple[str, str]] = {}
    id_to_num: dict[str, int] = {}
    label_to_num: dict[str, int | None] = {}
    lines: list[str] = []
    for idx, (asset_id, label) in enumerate(ordered, 1):
        entries.append((idx, asset_id, label))
        by_num[idx] = (asset_id, label)
        id_to_num[asset_id] = idx
        norm = normalize_for_match(label)
        for key in (label, norm):
            if not key:
                continue
            if key not in label_to_num:
                label_to_num[key] = idx
            elif label_to_num[key] != idx:
                label_to_num[key] = None
        lines.append(f"E{idx}: {label}")
    return StickerCatalog(
        entries=tuple(entries),
        by_num=by_num,
        id_to_num=id_to_num,
        label_to_num=label_to_num,
        formatted_block="\n".join(lines),
    )


def fit_catalog_to_budget(
    catalog: CorpusCatalog,
    *,
    max_chars: int,
    query: str = "",
    avoid_hashes: frozenset[str] | set[str] = frozenset(),
) -> tuple[CorpusCatalog, bool]:
    """Return full catalog verbatim when within budget; only slice if exceeding the hard context ceiling."""
    if catalog.total_chars <= max_chars or catalog.unique_count == 0:
        return catalog, False

    chosen_ids: list[int] = []
    chosen_set: set[int] = set()
    used_chars = 0

    def _try_add(cid: int) -> bool:
        nonlocal used_chars
        if cid in chosen_set:
            return False
        text = catalog.by_id[cid]
        line_cost = len(f"{cid}: {single_line_display(text)}\n")
        if used_chars + line_cost > max_chars and chosen_ids:
            return False
        chosen_set.add(cid)
        chosen_ids.append(cid)
        used_chars += line_cost
        return True

    # 1. Include top local lexical matches first (so direct topic hits are never lost under shrinkage)
    if query:
        docs = [("", rep, cid) for cid, rep in catalog.entries if text_digest(rep) not in avoid_hashes]
        for hit in retrieve_corpus_bm25(query, docs, top_k=200):
            if used_chars >= max_chars * 0.25:
                break
            _try_add(int(hit["speaker"]))

    # 2. Fill remaining budget with evenly stratified coverage across the entire corpus
    eligible = [cid for cid, rep in catalog.entries if cid not in chosen_set and text_digest(rep) not in avoid_hashes]
    if not eligible:
        eligible = [cid for cid, _ in catalog.entries if cid not in chosen_set]
    if eligible and used_chars < max_chars:
        avg_cost = max(12, catalog.total_chars // max(1, catalog.unique_count))
        est_slots = max(1, (max_chars - used_chars) // avg_cost)
        if est_slots >= len(eligible):
            for cid in eligible:
                if not _try_add(cid):
                    break
        else:
            step = len(eligible) / est_slots
            for i in range(est_slots):
                cid = eligible[min(int(i * step), len(eligible) - 1)]
                if not _try_add(cid):
                    break

    chosen_ids.sort()
    # Preserve original canonical short IDs so avoidance lists and trace/critic maps stay 100% consistent!
    sliced = _build_catalog_from_indexed(
        [(cid, catalog.by_id[cid]) for cid in chosen_ids],
        total_rows=catalog.total_rows,
        digest=catalog.digest,
    )
    return sliced, True
