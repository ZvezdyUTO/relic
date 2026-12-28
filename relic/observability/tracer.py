"""Builder for structured end-to-end multi-stage DecisionTrace records."""

from __future__ import annotations

import re
import secrets
import time
from typing import Any

from relic.domain.pipeline import (
    CatalogSummary,
    CriticReport,
    DraftDecision,
    RecallReport,
    RetrievalPlan,
)
from relic.domain.trace import DecisionTrace
from relic.observability.bus import BotLiveBus


MAX_PROGRESS = 96


def new_trace_id() -> str:
    ms = int(time.time() * 1000)
    return f"tr_{ms:x}_{secrets.token_hex(3)}"


class TurnTraceBuilder:
    """Collects stage-by-stage telemetry, candidates, tool selections, critic diffs, and delivery results."""

    def __init__(
        self,
        *,
        trace_id: str = "",
        bot_id: str,
        platform: str = "onebot_v11",
        chat_key: str,
        chat_name: str = "",
        mode: str = "live",
        direct: bool = True,
        trigger_mid: str = "",
        trigger_uid: str = "",
        trigger_speaker: str = "",
        trigger_text: str = "",
        bus: BotLiveBus | None = None,
        queued_at: tuple[float, float] | None = None,
        reply_mode: str = "",
    ) -> None:
        self.trace_id = trace_id or new_trace_id()
        self.reply_mode = "ai" if reply_mode == "ai" else ("corpus" if reply_mode == "corpus" else "")
        started_at, self.started_mono = queued_at or (time.time(), time.monotonic())
        self._attempt = 0
        self._progress: list[dict[str, Any]] = []
        if queued_at:
            self._progress.append({"stage": "queued", "event": "stage", "at_ms": 0})
        self._bus = bus
        self.trace = DecisionTrace(
            trace_id=self.trace_id,
            bot_id=bot_id,
            platform=platform,
            chat_key=chat_key,
            chat_name=chat_name or chat_key,
            mode=mode,
            direct=direct,
            trigger_mid=trigger_mid,
            trigger_uid=trigger_uid,
            trigger_speaker=trigger_speaker,
            trigger_text=trigger_text[:500],
            started_at=started_at,
            stages={
                "progress": self._progress,
                "context": {},
                "catalog": {},
                "plan": {},
                "recall": {},
                "select": {},
                "critic": {},
                "delivery": {},
            },
        )

    def _record(self, item: dict[str, Any]) -> None:
        # Thin consecutive stream samples first, preserving the first chunk and phase boundaries.
        if len(self._progress) >= MAX_PROGRESS:
            remove = next(
                (i for i in range(1, len(self._progress))
                 if self._progress[i]["event"] == self._progress[i - 1]["event"] == "output"),
                1,
            )
            self._progress.pop(remove)
        self._progress.append(item)

    def mark_stage(
        self, stage: str, *, model: str = "", detail: str = "", event: str = "stage",
        chars: int | None = None, tier: str = "",
    ) -> None:
        if self.trace.outcome != "pending":
            return
        if event == "request":
            self._attempt += 1
        item: dict[str, Any] = {
            "stage": stage, "event": event,
            "at_ms": int((time.monotonic() - self.started_mono) * 1000),
        }
        if model:
            item["model"] = model[:128]
        if detail:
            item["detail"] = detail[:120]
        if tier:
            item["tier"] = tier
        if chars is not None:
            item["chars"] = chars
        if stage == "selecting" and self._attempt:
            item["attempt"] = self._attempt
        self._record(item)
        if self._bus is not None:
            self._bus.set_stage(
                self.trace_id,
                chat_key=self.trace.chat_key,
                chat_name=self.trace.chat_name,
                stage=stage,
                model=model[:128],
                trigger_text=self.trace.trigger_text,
                trigger_speaker=self.trace.trigger_speaker,
                trigger_uid=self.trace.trigger_uid,
                trigger_mid=self.trace.trigger_mid,
                detail=detail,
                started_at=self.trace.started_at,
                progress=self._progress,
                catalog_count=self.trace.stages["catalog"].get("included_count"),
                batch=self.trace.stages.get("batch"),
                reply_mode=self.reply_mode or self.trace.stages["catalog"].get("mode", ""),
            )

    def selection_progress(self, model: str, detail: str) -> None:
        # The legacy callback carries free-form text. Never persist unknown provider messages.
        tier = ""
        chars = None
        if detail == "主动插话门控判断中…":
            event, tier = "request", "proactive_gate"
        elif match := re.fullmatch(r"尝试 ([a-z_]{1,32}) 层推理…", detail):
            event, tier = "request", match[1]
        elif detail == "模型深度思考中…":
            event = "thinking"
        elif detail == "正在调用工具…":
            event = "tool"
        elif match := re.fullmatch(r"正在生成回复（已输出 ([0-9]{1,10}) 字）…", detail):
            event, chars = "output", int(match[1])
        elif match := re.fullmatch(r"模型输出结束（([0-9]{1,10}) 字）", detail):
            event, chars = "response", int(match[1])
        elif detail in {"插话门控通过", "插话门控拒绝"}:
            event = "response"
        elif detail in {"请求失败", "请求超时", "额度不足", "空响应", "工具调用被拒绝", "原话核对未通过", "门控不可用"}:
            event = "failure"
        elif detail == "本地匹配":
            event = "local"
        elif detail in {"恢复群聊常驻记忆…", "启动常驻会话…", "重建常驻会话 · 灌入全量语料…", "单次 CLI 推理中…"} or re.fullmatch(
            r"常驻会话第 [0-9]+ 轮 · (?:发送增量上下文|灌入全量语料)…", detail
        ):
            event = "session"
        else:
            return
        self.mark_stage("selecting", model=model, detail=detail, event=event, chars=chars, tier=tier)

    def record_policy(self, policy_info: dict[str, Any]) -> None:
        self.trace.stages["policy"] = dict(policy_info)

    def record_batch(self, batch_info: dict[str, Any]) -> None:
        self.trace.stages["batch"] = dict(batch_info)

    def record_context(
        self,
        *,
        window_count: int,
        quoted_message: tuple[str, str] | None = None,
        backfilled_quote: bool = False,
        visual_tags: str | None = None,
        vision_ms: int = 0,
    ) -> None:
        if quoted_message:
            self.trace.quoted_message = [quoted_message[0], quoted_message[1][:300]]
        if visual_tags:
            self.trace.visual_tags = visual_tags
        self.trace.stages["context"] = {
            "window_count": window_count,
            "quoted_message": self.trace.quoted_message,
            "backfilled_quote": backfilled_quote,
            "visual_tags": visual_tags or "",
            "vision_ms": vision_ms,
        }

    def record_catalog(self, summary: CatalogSummary) -> None:
        self.trace.stages["catalog"] = summary.to_dict()

    def record_plan(self, plan: RetrievalPlan) -> None:
        if plan.model:
            self.trace.model = plan.model
        self.trace.stages["plan"] = {
            "used_model": plan.used_model,
            "model": plan.model,
            "elapsed_ms": plan.elapsed_ms,
            "reply_intent": plan.reply_intent,
            "mood": plan.mood,
            "queries": list(plan.queries),
            "response_act": list(plan.response_act),
            "error": plan.error,
        }

    def record_recall(self, recall: RecallReport, *, preview_limit: int = 12) -> None:
        top_preview: list[dict[str, Any]] = []
        for idx, hit in enumerate(recall.candidates[:preview_limit], 1):
            top_preview.append(
                {
                    "cid": f"c{idx:03d}",
                    "id": hit.get("id"),
                    "reply": str(hit.get("reply") or "")[:180],
                    "trigger": str(hit.get("trigger") or "")[:120],
                    "speaker": str(hit.get("speaker") or ""),
                    "route": str(hit.get("route_tag") or "raw"),
                    "score": round(float(hit.get("score") or 0.0), 4),
                    "burst_len": len(hit.get("burst") or ()),
                }
            )
        self.trace.stages["recall"] = {
            "elapsed_ms": recall.elapsed_ms,
            "routes": dict(recall.routes),
            "route_latencies_ms": dict(recall.route_latencies_ms),
            "route_count": recall.route_count,
            "recalled": recall.recalled,
            "cooldown_filtered": recall.cooldown_filtered,
            "fresh_count": recall.fresh_count,
            "candidate_count": recall.candidate_count,
            "vector_error": recall.vector_error,
            "route_errors": dict(recall.route_errors),
            "reranker_errors": dict(recall.reranker_errors),
            "top_candidates": top_preview,
        }

    def record_selection(self, draft: DraftDecision) -> None:
        self.trace.via = draft.via
        if draft.model:
            self.trace.model = draft.model
        self.trace.stages["select"] = {
            "via": draft.via,
            "tier": draft.tier,
            "model": draft.model,
            "elapsed_ms": draft.elapsed_ms,
            "action": draft.action,
            "tool": draft.tool_name,
            "selected_ids": list(draft.selected_ids),
            "draft_bubbles": list(draft.bubbles),
            "items": list(draft.items),
            "sticker_id": draft.sticker_id,
            "source": draft.source,
            "chosen_rank": draft.chosen_rank,
            "candidates": list(draft.candidates),
            "attempts": list(draft.attempts),
            "verification": dict(draft.verification),
            "avoidance": dict(draft.avoidance),
            "error": draft.error,
            "error_detail": dict(draft.error_detail),
        }

    def record_critic(self, critic: CriticReport) -> None:
        self.trace.stages["critic"] = {
            "enabled": critic.enabled,
            "verdict": critic.verdict,
            "elapsed_ms": critic.elapsed_ms,
            "input_ids": list(critic.input_ids),
            "kept_ids": list(critic.kept_ids),
            "input_bubbles": list(critic.input_bubbles),
            "dropped_bubbles": list(critic.dropped_bubbles),
            "final_bubbles": list(critic.final_bubbles),
            "error": critic.error,
        }

    def finalize(
        self,
        *,
        outcome: str,
        planned_bubbles: list[str] | None = None,
        sent_bubbles: list[str] | None = None,
        sent_mids: list[str] | None = None,
        sticker_id: str = "",
        partial_delivery: bool = False,
        reason: str = "",
        error: str = "",
    ) -> DecisionTrace:
        self.trace.outcome = outcome
        actual_sent = list(sent_bubbles or [])
        actual_planned = list(planned_bubbles) if planned_bubbles is not None else list(actual_sent)
        self.trace.planned_bubbles = actual_planned
        if outcome == "dry_run":
            self.trace.final_bubbles = actual_planned
        elif sent_bubbles is not None:
            self.trace.final_bubbles = actual_sent
        if sticker_id:
            self.trace.sticker_id = sticker_id
        self.trace.elapsed_ms = int((time.monotonic() - self.started_mono) * 1000)
        if self._progress:
            self._record({
                "stage": self._progress[-1]["stage"], "event": "done", "at_ms": self.trace.elapsed_ms,
            })
        self.trace.stages["delivery"] = {
            "outcome": outcome,
            "planned_bubbles": actual_planned,
            "sent_bubbles": [] if outcome == "dry_run" else actual_sent,
            "sent_mids": [] if outcome == "dry_run" else list(sent_mids or []),
            "partial_delivery": bool(partial_delivery),
            "sticker_id": sticker_id,
            "reason": reason,
            "error": error,
            "total_elapsed_ms": self.trace.elapsed_ms,
        }
        if self._bus is not None:
            self._bus.clear_stage(self.trace_id)
        return self.trace
