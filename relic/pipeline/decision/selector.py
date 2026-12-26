"""Full-corpus select-only decision engine implementing 派经's 6-tier fallback, dual verification, and 6:3:1 draw."""

from __future__ import annotations

import asyncio
import math
import random
import re
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from relic.domain.models import text_digest
from relic.domain.pipeline import DraftDecision, RetrievalPlan, TurnContext, VerifiedCandidate
from relic.pipeline.decision.catalog import (
    CorpusCatalog,
    StickerCatalog,
    build_catalog_from_hits,
    build_sticker_catalog,
    fit_catalog_to_budget,
    max_corpus_chars_budget,
)
from relic.pipeline.decision.prompting import (
    MAX_AVOID_PROMPT_LINES,
    build_full_corpus_messages,
    format_conversation_block,
)
from relic.pipeline.decision.sampler import filter_and_draw_candidate
from relic.pipeline.decision.verifier import parse_and_verify_candidates
from relic.pipeline.ingestion.text_utils import retrieve_corpus_bm25, strip_leading_bot_mention
from relic.providers.cli_harness import HarnessToolCallError
from relic.providers.media import sticker_request
from relic.providers.openai_compat import (
    OpenAICompatGateway,
    detect_quota_exhausted,
    is_context_length_error,
)

SILENT_ACTION: dict[str, Any] = {"action": "silent"}

_SECRET_REDACT_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._~+/=-]{8,}|sk-[A-Za-z0-9_-]{8,}|"
    r"['\"]?(?:api[_-]?key|token|secret|authorization)['\"]?\s*[=:]\s*['\"]?[A-Za-z0-9._~+/=-]{8,}['\"]?)",
    re.IGNORECASE,
)


def _safe_error_summary(exc: Exception) -> str:
    """Redact credentials/tokens from upstream SDK exception messages before persisting to traces."""
    status = getattr(exc, "status_code", None)
    message = str(exc or "")
    if re.search(r"<(?:think|reasoning)\b|reasoning_content", message, re.IGNORECASE):
        message = "[REDACTED]"
    raw = _SECRET_REDACT_RE.sub("[REDACTED]", message)[:160].strip()
    prefix = f"HTTP {status}: " if status is not None else ""
    return f"{prefix}{raw}" if raw else f"{prefix}{type(exc).__name__}"


def make_reply_action(
    lines: list[str],
    source: str = "corpus",
    meta: dict[str, Any] | None = None,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"action": "reply", "bubbles": list(lines), "source": source}
    if items is not None:
        out["items"] = list(items)
    else:
        out["items"] = [{"type": "text", "text": ln} for ln in lines]
    if meta:
        out["meta"] = meta
    return out


def candidate_to_draft(
    chosen: VerifiedCandidate,
    *,
    backups: Sequence[VerifiedCandidate],
    all_candidates: Sequence[VerifiedCandidate],
    via: str,
    tier: str,
    model: str,
    elapsed_ms: int,
    attempts: list[dict[str, Any]],
    verification: dict[str, Any],
    avoidance: dict[str, Any],
    source: str = "corpus",
) -> DraftDecision:
    items = [it.to_dict() for it in chosen.items]
    bubbles = chosen.text_bubbles()
    stk_ids = chosen.sticker_ids()
    selected_ids = [it.short_id for it in chosen.items if it.short_id]
    backup_payload = [
        {
            "rank": b.rank,
            "weight": b.weight,
            "items": [it.to_dict() for it in b.items],
            "bubbles": b.text_bubbles(),
            "sticker_id": b.sticker_ids()[0] if b.sticker_ids() else "",
        }
        for b in backups
    ]
    meta: dict[str, Any] = {
        "count": len(items),
        "tier": tier,
        "chosen_rank": chosen.rank,
        "draw_strategy": avoidance.get("strategy", ""),
    }
    if backup_payload:
        meta["backup_candidates"] = backup_payload

    if not bubbles and stk_ids:
        return DraftDecision(
            action="sticker",
            bubbles=[],
            items=items,
            selected_ids=selected_ids,
            sticker_id=stk_ids[0],
            source=source,
            via=via,
            tier=tier,
            tool_name=f"full_corpus:{tier}",
            chosen_rank=chosen.rank,
            candidates=[c.to_dict() for c in all_candidates],
            attempts=attempts,
            verification=verification,
            avoidance=avoidance,
            meta=meta,
            model=model,
            elapsed_ms=elapsed_ms,
        )

    return DraftDecision(
        action="reply",
        bubbles=bubbles,
        items=items,
        selected_ids=selected_ids,
        sticker_id=stk_ids[0] if stk_ids else "",
        source=source,
        via=via,
        tier=tier,
        tool_name=f"full_corpus:{tier}",
        chosen_rank=chosen.rank,
        candidates=[c.to_dict() for c in all_candidates],
        attempts=attempts,
        verification=verification,
        avoidance=avoidance,
        meta=meta,
        model=model,
        elapsed_ms=elapsed_ms,
    )


def _extract_query_inputs(ctx: TurnContext) -> tuple[str, str, str]:
    raw_last = ctx.rows[-1][2] if ctx.rows else ""
    query = strip_leading_bot_mention(raw_last, ctx.bot_name)
    quoted_text = (
        strip_leading_bot_mention(ctx.quoted_message[1], ctx.bot_name)
        if (ctx.quoted_message and ctx.quoted_message[1])
        else ""
    )
    if not query and quoted_text:
        query = quoted_text
    previous = (
        strip_leading_bot_mention(ctx.rows[-2][2], ctx.bot_name)
        if len(ctx.rows) > 1
        else ""
    )
    return query, quoted_text, previous


def _score_local_matches(
    corpus: CorpusCatalog,
    *,
    query: str,
    quoted_text: str,
    previous: str,
    blocked_texts: frozenset[str],
    panel: Any = None,
    top_k: int = 20,
) -> list[dict[str, Any]]:
    inputs: list[tuple[str, float]] = []
    if query:
        inputs.append((query, 1.0))
    if quoted_text and quoted_text != query:
        inputs.append((quoted_text, 0.55))
    if previous and previous not in (query, quoted_text) and len(query) < 6:
        inputs.append((previous, 0.45))
    if not inputs or corpus.unique_count == 0:
        return []

    best_by_reply: dict[str, dict[str, Any]] = {}
    if panel is not None and hasattr(panel, "search_corpus"):
        for text, weight in inputs:
            for item in panel.search_corpus(text, top_k=max(top_k * 2, 40)):
                rep = str(item.get("reply") or "")
                if not rep or text_digest(rep) in blocked_texts:
                    continue
                if rep not in corpus.exact_to_id:
                    continue
                sc = float(item.get("score") or 0.0) * weight
                prev_hit = best_by_reply.get(rep)
                if prev_hit is None or sc > prev_hit["score"]:
                    best_by_reply[rep] = {
                        "id": corpus.exact_to_id[rep],
                        "reply": rep,
                        "trigger": str(item.get("trigger") or ""),
                        "speaker": str(item.get("speaker") or ""),
                        "score": round(sc, 4),
                    }
    else:
        docs = [("", rep, cid) for cid, rep in corpus.entries if text_digest(rep) not in blocked_texts]
        for text, weight in inputs:
            for hit in retrieve_corpus_bm25(text, docs, top_k=max(top_k * 2, 40)):
                rep = str(hit.get("reply") or "")
                if not rep or text_digest(rep) in blocked_texts:
                    continue
                sc = float(hit.get("score") or 0.0) * weight
                prev_hit = best_by_reply.get(rep)
                if prev_hit is None or sc > prev_hit["score"]:
                    best_by_reply[rep] = {
                        "id": int(hit["speaker"]),
                        "reply": rep,
                        "trigger": str(hit.get("trigger") or ""),
                        "speaker": "",
                        "score": round(sc, 4),
                    }

    ranked = sorted(best_by_reply.values(), key=lambda h: h["score"], reverse=True)
    return ranked[:top_k]


def local_fallback_select(
    rows: Sequence[tuple[str, str, str]],
    direct: bool,
    options: set[str] | frozenset[str],
    cfg: dict[str, Any],
    corpus_hits: Sequence[dict[str, Any]] | None = None,
    *,
    min_bubbles: int = 1,
    max_bubbles: int = 5,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Tier 5 offline local lexical fallback (+ opt-in sticker keyword match)."""
    if not rows:
        return dict(SILENT_ACTION)
    eff_rng = rng or random.Random()
    _, _, raw_text = rows[-1]
    text = raw_text.lower()
    pictures = dict(cfg.get("labels") or {})
    avoid_stickers = set(cfg.get("avoid_sticker_ids") or ())
    available_stickers = {k: v for k, v in pictures.items() if k not in avoid_stickers}
    can_text = direct or "reply" in options
    if available_stickers and can_text:
        stk = sticker_request(text, available_stickers, pictures)
        if stk:
            return {"action": "sticker", "id": stk, "items": [{"type": "sticker", "id": stk}]}

    hits = list(corpus_hits or [])
    if can_text and hits:
        threshold = 0.0 if direct else 0.75
        eligible = [h for h in hits if float(h.get("score") or 0.0) >= threshold]
        if not eligible:
            return dict(SILENT_ACTION)
        peak = max(float(h.get("score") or 0.0) for h in eligible)
        if peak > 0:
            pool = [h for h in eligible if float(h.get("score") or 0.0) >= 0.75 * peak][:5]
            weights = [math.exp((float(h.get("score") or 0.0) / peak - 1.0) / 0.2) for h in pool]
            best = eff_rng.choices(pool, weights=weights, k=1)[0]
        else:
            best = eligible[0]

        lo = max(1, min(8, int(min_bubbles)))
        hi = max(lo, min(8, int(max_bubbles)))
        picked: list[dict[str, Any]] = [best]
        seen_replies = {best["reply"]}
        if lo > 1:
            for cand in hits:
                if len(picked) >= lo:
                    break
                rep = cand.get("reply")
                if rep and rep not in seen_replies:
                    seen_replies.add(rep)
                    picked.append(cand)
        picked = picked[:hi]
        if not direct and len(picked) < lo:
            return dict(SILENT_ACTION)
        lines = [item["reply"] for item in picked]
        meta: dict[str, Any] = {
            "score": float(best.get("score") or 0.0),
            "count": len(lines),
            "tier": "local_match",
        }
        if best.get("trigger"):
            meta["trigger"] = best["trigger"]
        return make_reply_action(lines, source="corpus_local", meta=meta)
    return dict(SILENT_ACTION)


def _resolve_prompt_avoid_lines(
    ctx: TurnContext,
    corpus: CorpusCatalog,
    stickers: StickerCatalog,
) -> list[str]:
    if ctx.avoid_lines:
        # Keep only avoid lines whose short ID still exists in the active (possibly budget-sliced) catalog.
        filtered: list[str] = []
        for ln in ctx.avoid_lines:
            if ":" in ln:
                head = ln.split(":", 1)[0].strip()
                if head.startswith(("E", "e")) and head[1:].isdigit():
                    if int(head[1:]) in stickers.by_num:
                        filtered.append(ln)
                    continue
                if head.isdigit():
                    if int(head) in corpus.by_id:
                        filtered.append(ln)
                    continue
            filtered.append(ln)
            if len(filtered) >= MAX_AVOID_PROMPT_LINES:
                break
        return filtered[:MAX_AVOID_PROMPT_LINES]
    ordered_hashes = list(ctx.opponent_text_hashes) + list(ctx.avoid_text_hashes)
    lines = corpus.resolve_avoid_lines(ordered_hashes, limit=MAX_AVOID_PROMPT_LINES)
    if stickers.count > 0 and ctx.avoid_sticker_ids and len(lines) < MAX_AVOID_PROMPT_LINES:
        lines.extend(
            stickers.resolve_avoid_lines(ctx.avoid_sticker_ids)[: MAX_AVOID_PROMPT_LINES - len(lines)]
        )
    return lines


class FullCorpusSelector:
    """派经-style select-only engine: full deduped corpus -> 3 candidates -> dual verify -> 4-dim avoid -> 6:3:1 draw -> 6-tier fallback."""

    def __init__(
        self,
        gateway: OpenAICompatGateway,
        *,
        rng: random.Random | None = None,
    ) -> None:
        self.gateway = gateway
        self.rng = rng or random.Random()

    async def select(
        self,
        ctx: TurnContext,
        candidates: list[dict[str, Any]],
        plan: RetrievalPlan,
    ) -> tuple[DraftDecision, dict[str, dict[str, Any]]]:
        _ = plan
        catalog = build_catalog_from_hits(candidates)
        draft = await self.select_from_catalog(ctx, catalog, build_sticker_catalog(ctx.labels))
        corpus_map = {str(cid): {"id": cid, "reply": rep} for cid, rep in catalog.entries}
        return draft, corpus_map

    async def select_from_catalog(
        self,
        ctx: TurnContext,
        corpus: CorpusCatalog,
        stickers: StickerCatalog,
        *,
        panel: Any = None,
        prompt_corpus: CorpusCatalog | None = None,
        local_fallback_hits: Sequence[dict[str, Any]] | None = None,
        turn_images: Sequence[tuple[str, bytes]] = (),
        on_progress: Callable[[str, str], None] | None = None,
    ) -> DraftDecision:
        def notify(model: str, detail: str) -> None:
            if on_progress is not None:
                try:
                    on_progress(model, detail)
                except Exception:
                    pass

        t0 = time.monotonic()
        options = {"reply"} if ctx.direct else (set(ctx.options or ()) & {"reply"})
        blocked_texts = frozenset(ctx.avoid_text_hashes) | frozenset(ctx.opponent_text_hashes)
        blocked_stickers = frozenset(ctx.avoid_sticker_ids)
        query, quoted_text, previous = _extract_query_inputs(ctx)

        tier_specs = self.gateway.tier_specs()
        has_model = bool(tier_specs)

        if "reply" not in options:
            return DraftDecision(
                action="silent",
                via="model" if has_model else "local",
                tier="silent",
                model=tier_specs[0]["model"] if tier_specs else "",
                elapsed_ms=int((time.monotonic() - t0) * 1000),
            )

        if corpus.unique_count == 0 and stickers.count == 0:
            return DraftDecision(
                action="silent",
                via="local",
                tier="silent",
                elapsed_ms=int((time.monotonic() - t0) * 1000),
            )

        attempts: list[dict[str, Any]] = []
        last_error = ""
        last_detail: dict[str, Any] = {}
        last_model = tier_specs[0]["model"] if tier_specs else ""
        last_verification: dict[str, Any] = {}
        last_avoidance: dict[str, Any] = {}
        last_candidates: list[dict[str, Any]] = []
        all_avoided_by_model = False
        attempted_model = False

        if not ctx.direct and has_model and hasattr(self.gateway, "check_proactive_worthwhile"):
            gate_spec = (
                self.gateway.proactive_gate_spec()
                if hasattr(self.gateway, "proactive_gate_spec")
                else None
            )
            if gate_spec is not None:
                notify(str(gate_spec.get("model") or ""), "主动插话门控判断中…")
            worthwhile, gate_info = await self.gateway.check_proactive_worthwhile(
                conversation_block=format_conversation_block(ctx),
                bot_name=ctx.bot_name,
            )
            if gate_info.get("enabled"):
                gate_status = {"pass": "插话门控通过", "reject": "插话门控拒绝"}
                notify(
                    str(gate_info.get("model") or ""),
                    gate_status.get(str(gate_info.get("status")), "门控不可用"),
                )
                attempts.append({"tier": "proactive_gate", **{k: v for k, v in gate_info.items() if k != "reply"}})
                if not worthwhile:
                    return DraftDecision(
                        action="silent",
                        via="model",
                        tier="proactive_gate",
                        tool_name="full_corpus:proactive_gate",
                        attempts=attempts,
                        model=str(gate_info.get("model") or ""),
                        elapsed_ms=int((time.monotonic() - t0) * 1000),
                    )

        if (corpus.unique_count > 0 or stickers.count > 0) and tier_specs:
            if prompt_corpus is not None:
                active_corpus = prompt_corpus
            elif corpus.total_chars > max_corpus_chars_budget():
                active_corpus, _ = await asyncio.to_thread(
                    fit_catalog_to_budget,
                    corpus,
                    max_chars=max_corpus_chars_budget(),
                    query=query,
                    avoid_hashes=blocked_texts,
                )
            else:
                active_corpus = corpus
            shrunk_on_ctx_err = False

            for spec in tier_specs:
                tier = str(spec["tier"])
                pool = str(spec["pool"])
                pool_gen = int(spec.get("pool_gen", 0))
                kind = str(spec.get("kind") or "openai")
                model = str(spec["model"])
                timeout = float(spec["timeout"])
                fast_mode = bool(spec["fast_mode"])
                client = spec["client"]
                last_model = model

                is_open, rem_sec, open_reason = self.gateway.quota_breaker.is_open(pool)
                if is_open:
                    attempts.append(
                        {
                            "tier": tier,
                            "pool": pool,
                            "model": model,
                            "status": "quota_skipped",
                            "remaining_sec": rem_sec,
                            "reason": open_reason,
                        }
                    )
                    last_error = "quota_exhausted"
                    last_detail = {"reason": "quota_skipped", "pool": pool, "remaining_sec": rem_sec}
                    continue

                attempted_model = True
                tier_budget_attempts = 2 if not shrunk_on_ctx_err else 1
                for _sub in range(tier_budget_attempts):
                    avoid_lines = _resolve_prompt_avoid_lines(ctx, active_corpus, stickers)
                    messages = build_full_corpus_messages(
                        ctx,
                        active_corpus,
                        stickers,
                        avoid_lines=avoid_lines,
                        fast_mode=fast_mode,
                    )
                    t_req = time.monotonic()
                    notify(model, f"尝试 {tier} 层推理…")
                    try:
                        if kind == "cli_harness":
                            # Disable persistent sessions for one-off sandbox simulations so they never collide with live rooms.
                            is_sandbox = (not ctx.chat_key) or (ctx.chat_key in ("sandbox", "sim")) or (panel is None)
                            sess_key = (
                                ""
                                if is_sandbox
                                else f"{ctx.bot_id or ctx.bot_name}:{ctx.chat_key}"
                            )
                            store_path: Path | None = None
                            panel_path = getattr(panel, "path", None)
                            if panel_path and str(panel_path) != ":memory:" and not is_sandbox:
                                store_path = Path(panel_path).parent / "harness_sessions.json"
                            tier_prog = (
                                (lambda msg, _m=model: on_progress(_m, msg))
                                if on_progress is not None
                                else None
                            )
                            raw_content = await client.complete(
                                messages=messages,
                                model=model,
                                timeout=timeout,
                                session_key=sess_key,
                                session_store_path=store_path,
                                turn_images=turn_images,
                                on_progress=tier_prog,
                            )
                            raw_msg = None
                        else:
                            resp = await self.gateway.create_text_completion(
                                messages=messages,
                                bot_id=ctx.bot_id,
                                max_tokens=1024 if fast_mode else 2048,
                                model=model,
                                timeout=timeout,
                                client_override=client,
                            )
                            raw_msg = resp.choices[0].message if getattr(resp, "choices", None) else None
                            raw_content = getattr(raw_msg, "content", None) if raw_msg is not None else ""
                    except asyncio.CancelledError:
                        raise
                    except HarnessToolCallError:
                        notify(model, "工具调用被拒绝")
                        req_ms = int((time.monotonic() - t_req) * 1000)
                        attempts.append(
                            {
                                "tier": tier,
                                "model": model,
                                "elapsed_ms": req_ms,
                                "status": "tool_call_rejected",
                            }
                        )
                        last_error = "tool_call_rejected"
                        last_detail = {"reason": "tool_call_rejected", "tier": tier}
                        break
                    except Exception as exc:
                        req_ms = int((time.monotonic() - t_req) * 1000)
                        is_quota, skip_sec = detect_quota_exhausted(exc)
                        safe_msg = _safe_error_summary(exc)
                        failure = "请求超时" if isinstance(exc, TimeoutError) else "请求失败"
                        notify(model, "额度不足" if is_quota else failure)
                        if is_quota:
                            self.gateway.quota_breaker.trip(
                                pool,
                                skip_sec,
                                reason=type(exc).__name__,
                                expected_gen=pool_gen,
                            )
                            attempts.append(
                                {
                                    "tier": tier,
                                    "pool": pool,
                                    "model": model,
                                    "elapsed_ms": req_ms,
                                    "status": "quota_exhausted",
                                    "skip_sec": round(skip_sec, 1),
                                    "error": type(exc).__name__,
                                }
                            )
                            last_error = "quota_exhausted"
                            last_detail = {
                                "reason": "quota_exhausted",
                                "pool": pool,
                                "skip_sec": round(skip_sec, 1),
                                "message": safe_msg,
                            }
                            break

                        if is_context_length_error(exc) and not shrunk_on_ctx_err and active_corpus.total_chars > 16_000:
                            shrunk_on_ctx_err = True
                            smaller = min(100_000, max(16_000, int(active_corpus.total_chars * 0.55)))
                            active_corpus, _ = await asyncio.to_thread(
                                fit_catalog_to_budget,
                                corpus,
                                max_chars=smaller,
                                query=query,
                                avoid_hashes=blocked_texts,
                            )
                            attempts.append(
                                {
                                    "tier": tier,
                                    "model": model,
                                    "elapsed_ms": req_ms,
                                    "status": "context_shrunk_retry",
                                    "new_chars": active_corpus.total_chars,
                                }
                            )
                            continue

                        err_name = "TimeoutError" if isinstance(exc, TimeoutError) else type(exc).__name__
                        attempts.append(
                            {
                                "tier": tier,
                                "model": model,
                                "elapsed_ms": req_ms,
                                "status": "error",
                                "error": err_name,
                                "message": safe_msg,
                            }
                        )
                        last_error = err_name
                        last_detail = {
                            "reason": "api_error",
                            "tier": tier,
                            "exception": err_name,
                            "message": safe_msg,
                        }
                        break

                    req_ms = int((time.monotonic() - t_req) * 1000)
                    # Never treat tool calls as valid full-corpus reply output (派经 e.3).
                    if raw_msg is not None and getattr(raw_msg, "tool_calls", None):
                        notify(model, "工具调用被拒绝")
                        attempts.append(
                            {
                                "tier": tier,
                                "model": model,
                                "elapsed_ms": req_ms,
                                "status": "tool_call_rejected",
                            }
                        )
                        last_error = "tool_call_rejected"
                        last_detail = {"reason": "tool_call_rejected", "tier": tier}
                        break

                    if not isinstance(raw_content, str) or not raw_content.strip():
                        notify(model, "空响应")
                        attempts.append(
                            {
                                "tier": tier,
                                "model": model,
                                "elapsed_ms": req_ms,
                                "status": "empty_response",
                            }
                        )
                        last_error = "empty_response"
                        last_detail = {"reason": "empty_response", "tier": tier}
                        break

                    notify(model, f"模型输出结束（{len(raw_content)} 字）")
                    ver = parse_and_verify_candidates(
                        raw_content,
                        active_corpus,
                        stickers,
                        max_bubbles=ctx.max_bubbles,
                        allow_silent=not ctx.direct,
                    )
                    last_verification = ver.to_stats_dict()

                    if ver.explicit_silent and not ctx.direct:
                        attempts.append(
                            {
                                "tier": tier,
                                "model": model,
                                "elapsed_ms": req_ms,
                                "status": "explicit_silent",
                            }
                        )
                        return DraftDecision(
                            action="silent",
                            via="model",
                            tier=tier,
                            tool_name=f"full_corpus:{tier}",
                            attempts=attempts,
                            verification=last_verification,
                            model=model,
                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                        )

                    if not ver.candidates:
                        notify(model, "原话核对未通过")
                        attempts.append(
                            {
                                "tier": tier,
                                "model": model,
                                "elapsed_ms": req_ms,
                                "status": "no_valid_candidates",
                                "dropped_count": len(ver.dropped_lines),
                            }
                        )
                        last_error = "no_valid_candidates"
                        last_detail = {
                            "reason": "no_valid_candidates",
                            "tier": tier,
                            "dropped_preview": ver.dropped_lines[:3],
                        }
                        break

                    draw = filter_and_draw_candidate(
                        ver.candidates,
                        avoid_text_hashes=ctx.avoid_text_hashes,
                        avoid_sticker_ids=blocked_stickers,
                        opponent_text_hashes=ctx.opponent_text_hashes,
                        min_bubbles=ctx.min_bubbles,
                        direct=ctx.direct,
                        rng=self.rng,
                    )
                    last_avoidance = draw.to_avoidance_dict()
                    last_candidates = [c.to_dict() for c in ver.candidates]

                    if draw.chosen is not None:
                        attempts.append(
                            {
                                "tier": tier,
                                "model": model,
                                "elapsed_ms": req_ms,
                                "status": "ok",
                                "candidate_count": len(ver.candidates),
                                "chosen_rank": draw.chosen.rank,
                                "strategy": draw.strategy,
                            }
                        )
                        return candidate_to_draft(
                            draw.chosen,
                            backups=draw.backups,
                            all_candidates=ver.candidates,
                            via="model",
                            tier=tier,
                            model=model,
                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                            attempts=attempts,
                            verification=last_verification,
                            avoidance=last_avoidance,
                        )

                    # All verified candidates hit per-chat avoidance even after prefix rescue -> go to Tier 5 local_match.
                    attempts.append(
                        {
                            "tier": tier,
                            "model": model,
                            "elapsed_ms": req_ms,
                            "status": "all_avoided",
                            "candidate_count": len(ver.candidates),
                        }
                    )
                    all_avoided_by_model = True
                    break

                if all_avoided_by_model:
                    break

        # Proactive turn where model tiers are configured and failed/tripped (not all_avoided) -> stay silent cleanly.
        if not ctx.direct and has_model and not all_avoided_by_model:
            return DraftDecision(
                action="silent",
                via="unavailable",
                tier="silent",
                model=last_model,
                candidates=last_candidates,
                attempts=attempts,
                verification=last_verification,
                avoidance=last_avoidance,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                error=last_error or "model_unavailable",
                error_detail=last_detail,
            )

        # Tier 5: Local lexical matching (no model)
        notify("", "本地匹配")
        if local_fallback_hits is not None:
            scored_local = [
                h
                for h in local_fallback_hits
                if h.get("reply") and text_digest(str(h["reply"])) not in blocked_texts
            ]
        else:
            scored_local = await asyncio.to_thread(
                _score_local_matches,
                corpus,
                query=query,
                quoted_text=quoted_text,
                previous=previous,
                blocked_texts=blocked_texts,
                panel=panel,
            )

        local_cfg = {
            "labels": dict(ctx.labels),
            "avoid_sticker_ids": blocked_stickers,
        }
        local_act = local_fallback_select(
            ctx.rows,
            ctx.direct,
            options,
            local_cfg,
            corpus_hits=scored_local,
            min_bubbles=1 if (ctx.direct and attempted_model) else ctx.min_bubbles,
            max_bubbles=ctx.max_bubbles,
            rng=self.rng,
        )
        elapsed = int((time.monotonic() - t0) * 1000)

        if local_act["action"] == "sticker":
            attempts.append({"tier": "local_match", "status": "ok", "kind": "sticker"})
            return DraftDecision(
                action="sticker",
                sticker_id=str(local_act["id"]),
                items=[{"type": "sticker", "id": str(local_act["id"])}],
                via="local",
                tier="local_match",
                tool_name="local_match",
                candidates=last_candidates,
                attempts=attempts,
                verification=last_verification,
                avoidance=last_avoidance,
                model=last_model if attempted_model else "",
                elapsed_ms=elapsed,
                error=last_error if attempted_model else "",
                error_detail=last_detail if attempted_model else {},
            )

        if local_act["action"] == "reply" and local_act.get("bubbles"):
            attempts.append(
                {
                    "tier": "local_match",
                    "status": "ok",
                    "count": len(local_act["bubbles"]),
                }
            )
            fb_meta = dict(local_act.get("meta") or {})
            if last_error:
                fb_meta["fallback_from_error"] = last_error
            elif all_avoided_by_model:
                fb_meta["fallback_from"] = "all_avoided"
            return DraftDecision(
                action="reply",
                bubbles=list(local_act["bubbles"]),
                items=[{"type": "text", "text": ln} for ln in local_act["bubbles"]],
                source="corpus_local_fallback" if attempted_model else "corpus_local",
                via="local",
                tier="local_match",
                tool_name="local_match",
                candidates=last_candidates,
                attempts=attempts,
                verification=last_verification,
                avoidance=last_avoidance,
                meta=fb_meta,
                model=last_model if attempted_model else "",
                elapsed_ms=elapsed,
                error=last_error if attempted_model else "",
                error_detail=last_detail if attempted_model else {},
            )

        # Tier 6: Random original utterance (direct turns only — guarantees "被叫到就要有回复")
        if ctx.direct:
            if corpus.unique_count > 0:
                relaxed_avoid = False
                pool = [rep for _, rep in corpus.entries if text_digest(rep) not in blocked_texts]
                if not pool:
                    relaxed_avoid = True
                    pool = [
                        rep
                        for _, rep in corpus.entries
                        if text_digest(rep) not in ctx.opponent_text_hashes
                    ]
                if not pool:
                    pool = [rep for _, rep in corpus.entries]
                chosen_line = self.rng.choice(pool)
                attempts.append({"tier": "random_original", "status": "ok", "relaxed_avoid": relaxed_avoid})
                return DraftDecision(
                    action="reply",
                    bubbles=[chosen_line],
                    items=[{"type": "text", "text": chosen_line}],
                    source="corpus_random",
                    via="local",
                    tier="random_original",
                    tool_name="random_original",
                    candidates=last_candidates,
                    attempts=attempts,
                    verification=last_verification,
                    avoidance=last_avoidance,
                    meta={"count": 1, "tier": "random_original", "relaxed_avoid": relaxed_avoid},
                    model=last_model if attempted_model else "",
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    error=last_error if attempted_model else "",
                    error_detail=last_detail if attempted_model else {},
                )
            if stickers.count > 0:
                relaxed_stk = False
                avail = [sid for _, sid, _ in stickers.entries if sid not in blocked_stickers]
                if not avail:
                    relaxed_stk = True
                    avail = [sid for _, sid, _ in stickers.entries]
                chosen_stk = self.rng.choice(avail)
                attempts.append({"tier": "random_original", "status": "ok", "kind": "sticker", "relaxed_avoid": relaxed_stk})
                return DraftDecision(
                    action="sticker",
                    sticker_id=chosen_stk,
                    items=[{"type": "sticker", "id": chosen_stk}],
                    source="sticker_random",
                    via="local",
                    tier="random_original",
                    tool_name="random_original",
                    candidates=last_candidates,
                    attempts=attempts,
                    verification=last_verification,
                    avoidance=last_avoidance,
                    meta={"tier": "random_original", "relaxed_avoid": relaxed_stk},
                    model=last_model if attempted_model else "",
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    error=last_error if attempted_model else "",
                    error_detail=last_detail if attempted_model else {},
                )

        return DraftDecision(
            action="silent",
            via="unavailable" if attempted_model else "local",
            tier="silent",
            candidates=last_candidates,
            attempts=attempts,
            verification=last_verification,
            avoidance=last_avoidance,
            model=last_model if attempted_model else "",
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            error=last_error if attempted_model else "",
            error_detail=last_detail if attempted_model else {},
        )
