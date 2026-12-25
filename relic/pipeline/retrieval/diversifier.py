"""Bot-wide cooldown filtering, stratified greedy token-Jaccard MMR, and PostReranker hooks."""

from __future__ import annotations

import time
from typing import Any, Iterable

from relic.domain.models import COOLDOWN_SECONDS, text_digest
from relic.pipeline.ingestion.text_utils import tokenize_terms
from relic.pipeline.retrieval.quality import CANDIDATE_LIMIT, is_solo_echo


def diversify_candidates(
    candidates: list[dict[str, Any]],
    usage: dict[str, dict[str, int]] | None = None,
    *,
    now: float | None = None,
    top_k: int = CANDIDATE_LIMIT,
    recent: Iterable[str] = (),
    exclude: Iterable[str] = (),
    query: str = "",
    penalize_echo: bool = False,
    meta: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Apply bot-wide cooldown, aggregate identical replies, then run stratified greedy token MMR."""
    cur_now = time.time() if now is None else now
    usage_map = usage or {}
    recent_set = set(recent)
    exclude_set = set(exclude)
    fresh: dict[str, dict[str, Any]] = {}
    cooled: set[str] = set()

    for hit in candidates:
        reply = hit["reply"]
        if reply in exclude_set:
            continue
        key = text_digest(reply)
        stats = usage_map.get(key)
        if (
            stats and cur_now - stats["last_used_ts"] < COOLDOWN_SECONDS
        ) or recent_set.intersection(reply.splitlines()):
            cooled.add(key)
            continue
        if any(
            line in recent_set
            or line in exclude_set
            or (
                (used := usage_map.get(text_digest(line)))
                and cur_now - used["last_used_ts"] < COOLDOWN_SECONDS
            )
            for line in (hit.get("burst") or ())
        ):
            hit = dict(hit, burst=[])
        count = stats["use_count"] if stats else 0
        score = hit["score"] / (1 + 0.65 * count)
        if (
            penalize_echo
            and query
            and not hit.get("trigger")
            and not hit.get("synthetic_triggers")
            and is_solo_echo(query, reply)
        ):
            score *= 0.12
        if reply not in fresh or score > fresh[reply]["score"]:
            fresh[reply] = dict(hit, score=score)

    if meta is not None:
        meta.update(cooldown_filtered=len(cooled), fresh_count=len(fresh))
    if not fresh:
        return []

    peak = max(max(hit["score"] for hit in fresh.values()), 1e-12)
    tokens = {text: set(tokenize_terms(text)) or set(text) for text in fresh}
    redundancy = dict.fromkeys(fresh, 0.0)
    seen_bursts: set[tuple[str, ...]] = set()
    selected: list[dict[str, Any]] = []

    def _pick_from(pool_keys: list[str], limit_n: int) -> None:
        picked = 0
        while picked < limit_n and len(selected) < top_k:
            avail = [k for k in pool_keys if k in fresh]
            if not avail:
                break
            choice = max(
                avail, key=lambda t: 0.68 * fresh[t]["score"] / peak - 0.32 * redundancy[t]
            )
            item = fresh.pop(choice)
            burst_sig = tuple(item.get("burst") or ())
            if burst_sig:
                if burst_sig in seen_bursts:
                    item = dict(item, burst=[])
                else:
                    seen_bursts.add(burst_sig)
            selected.append(item)
            picked += 1
            chosen = tokens[choice]
            for text in fresh:
                other = tokens[text]
                if chosen.isdisjoint(other):
                    continue
                common = len(chosen & other)
                sim = common / (len(chosen) + len(other) - common)
                redundancy[text] = max(redundancy[text], sim)

    if top_k >= 30:
        brief = [k for k, hit in fresh.items() if hit.get("brief_act")]
        budget = round(top_k * 0.10)
        _pick_from([k for k in brief if fresh[k].get("whole_act")], budget // 2)
        _pick_from(brief, budget - len(selected))
    if top_k >= 30 and any(h.get("route_tag") == "act" for h in fresh.values()):
        hyde_keys = [k for k, h in fresh.items() if h.get("route_tag") == "hyde"]
        act_keys = [k for k, h in fresh.items() if h.get("route_tag") == "act"]
        burst_keys = [k for k, h in fresh.items() if len(h.get("burst") or ()) >= 2]
        _pick_from(hyde_keys, round(top_k * 0.43))
        _pick_from(act_keys, round(top_k * 0.27))
        _pick_from(burst_keys, round(top_k * 0.17))
    _pick_from(list(fresh.keys()), top_k - len(selected))
    return selected
