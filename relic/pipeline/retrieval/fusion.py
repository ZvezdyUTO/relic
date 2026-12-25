"""Reciprocal Rank Fusion (RRF) over heterogeneous recall routes."""

from __future__ import annotations

from typing import Iterable

from relic.pipeline.retrieval.quality import RRF_K


def rrf_fuse(rankings: Iterable[tuple[float, Iterable[int]]]) -> dict[int, float]:
    """Fuse ordered ID lists. A document contributes at most once per route."""
    scores: dict[int, float] = {}
    for weight, ids in rankings:
        if weight <= 0:
            continue
        for rank, cid in enumerate(dict.fromkeys(ids), 1):
            scores[cid] = scores.get(cid, 0.0) + weight / (RRF_K + rank)
    return dict(sorted(scores.items(), key=lambda pair: -pair[1]))
