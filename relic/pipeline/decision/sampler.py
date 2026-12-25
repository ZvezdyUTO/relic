"""Four-dimensional per-chat avoidance filter, leading-prefix rescue, and 6:3:1 rank-weighted candidate sampler."""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any, Sequence

from relic.domain.models import text_digest
from relic.domain.pipeline import CandidateItem, VerifiedCandidate


@dataclass(slots=True)
class DrawResult:
    chosen: VerifiedCandidate | None = None
    backups: list[VerifiedCandidate] = field(default_factory=list)
    strategy: str = "empty"  # "weighted_draw" | "prefix_rescue" | "all_avoided" | "empty"
    filtered_count: int = 0
    rescued_count: int = 0
    surviving_ranks: list[int] = field(default_factory=list)

    def to_avoidance_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "filtered_count": self.filtered_count,
            "rescued_count": self.rescued_count,
            "surviving_ranks": list(self.surviving_ranks),
            "chosen_rank": self.chosen.rank if self.chosen else 0,
        }


def _item_is_avoided(
    item: CandidateItem,
    blocked_text_hashes: frozenset[str] | set[str],
    blocked_sticker_ids: frozenset[str] | set[str],
) -> bool:
    if item.kind == "sticker":
        return item.sticker_id in blocked_sticker_ids
    return text_digest(item.text) in blocked_text_hashes


def _meets_min_requirement(
    items: Sequence[CandidateItem],
    *,
    min_bubbles: int,
    direct: bool,
) -> bool:
    if not items:
        return False
    if direct:
        return True
    # Proactive turns honor min_bubbles for text-only replies; sticker-bearing replies are valid as-is.
    if any(it.kind == "sticker" for it in items):
        return True
    text_count = sum(1 for it in items if it.kind == "text")
    return text_count >= max(1, int(min_bubbles))


def _weighted_pick(
    pool: Sequence[VerifiedCandidate],
    rng: random.Random,
) -> VerifiedCandidate:
    if len(pool) == 1:
        return pool[0]
    weights = [max(1, int(c.weight)) for c in pool]
    return rng.choices(list(pool), weights=weights, k=1)[0]


def filter_and_draw_candidate(
    candidates: Sequence[VerifiedCandidate],
    *,
    avoid_text_hashes: frozenset[str] | set[str] = frozenset(),
    avoid_sticker_ids: frozenset[str] | set[str] = frozenset(),
    opponent_text_hashes: frozenset[str] | set[str] = frozenset(),
    min_bubbles: int = 1,
    direct: bool = True,
    rng: random.Random | None = None,
) -> DrawResult:
    """Apply 4-dim avoidance filtering, optional prefix rescue when all candidates hit avoid, and 6:3:1 draw."""
    if not candidates:
        return DrawResult(strategy="empty")

    eff_rng = rng or random.Random()
    blocked_texts = frozenset(avoid_text_hashes) | frozenset(opponent_text_hashes)
    blocked_stickers = frozenset(avoid_sticker_ids)

    intact: list[VerifiedCandidate] = []
    filtered_count = 0
    for cand in candidates:
        hits_avoid = any(
            _item_is_avoided(it, blocked_texts, blocked_stickers) for it in cand.items
        )
        meets_min = _meets_min_requirement(cand.items, min_bubbles=min_bubbles, direct=direct)
        if hits_avoid or not meets_min:
            cand.status = "filtered"
            filtered_count += 1
        else:
            cand.status = "valid"
            intact.append(cand)

    if intact:
        chosen = _weighted_pick(intact, eff_rng)
        chosen.status = "chosen"
        backups = [c for c in intact if c is not chosen]
        return DrawResult(
            chosen=chosen,
            backups=backups,
            strategy="weighted_draw",
            filtered_count=filtered_count,
            surviving_ranks=[c.rank for c in intact],
        )

    # All 3 candidates hit avoidance -> rescue longest leading non-avoided prefix of each candidate.
    rescued: list[VerifiedCandidate] = []
    for cand in candidates:
        prefix: list[CandidateItem] = []
        for it in cand.items:
            if _item_is_avoided(it, blocked_texts, blocked_stickers):
                break
            prefix.append(it)
        if _meets_min_requirement(prefix, min_bubbles=min_bubbles, direct=direct):
            rescued_cand = VerifiedCandidate(
                rank=cand.rank,
                weight=cand.weight,
                items=prefix,
                truncated=True,
                dropped_lines=list(cand.dropped_lines),
                status="prefix_rescued",
            )
            rescued.append(rescued_cand)

    if rescued:
        chosen = _weighted_pick(rescued, eff_rng)
        chosen.status = "chosen"
        for orig in candidates:
            if orig.rank == chosen.rank:
                orig.status = "prefix_rescued"
                break
        backups = [c for c in rescued if c is not chosen]
        return DrawResult(
            chosen=chosen,
            backups=backups,
            strategy="prefix_rescue",
            filtered_count=filtered_count,
            rescued_count=len(rescued),
            surviving_ranks=[c.rank for c in rescued],
        )

    return DrawResult(
        chosen=None,
        backups=[],
        strategy="all_avoided",
        filtered_count=filtered_count,
    )
