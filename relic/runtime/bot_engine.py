"""Platform-agnostic character runtime engine with arrival-order scheduling and full DecisionTrace emission."""

from __future__ import annotations

import asyncio
import math
import random
import re
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Callable

from relic.domain.events import IncomingEvent
from relic.domain.models import BOT_SPEAKER, OWNER_SPEAKER
from relic.domain.ports import PlatformDriver
from relic.domain.settings import (
    DEFAULT_BUBBLE_DELAY_RANGE,
    MAX_BUBBLE_DELAY_SECONDS,
    compute_mention_suppression,
    default_poke_policy_dict,
    default_reply_policy_dict,
)
from relic.domain.trace import EventLogEntry
from relic.observability.bus import BotLiveBus
from relic.observability.logger import bind_log_context, get_logger
from relic.observability.tracer import TurnTraceBuilder, new_trace_id
from relic.pipeline.decision.coordinator import DEFAULT_DECISION_COORDINATOR, DecisionCoordinator
from relic.pipeline.decision.direct_ai import is_trusted_ai_draft
from relic.pipeline.ingestion.text_utils import clean_text, is_usable_message, strip_leading_bot_mention
from relic.platforms.registry import get_platform_driver
from relic.providers.media import save_sticker_bytes, sticker_text
from relic.runtime.poke import (
    MAX_POKE_QUEUE,
    PokeQueueItem,
    poke_scope_key,
    record_poke_hit,
    render_poke_preset,
    resolve_poke_step,
)
from relic.runtime.room_state import BatchItem, ProactiveBatch, Quote, RoomState
from relic.storage.chat_state_repo import (
    CONTEXT_LIMIT, LINK_RE, LINK_TOPIC_RE, TZ, ChatStateRepo, in_active_hours,
)
from relic.storage.observability_repo import ObservabilityRepo

log = get_logger("runtime.bot_engine")

DIRECT_DELAY = 0.2
GROUP_PAUSE = 3.5
BUBBLE_INTERVAL = 0.85

STOP_TURN_RE = re.compile(
    r"^[，,。!！\s]*(?:别叫|不要叫|别回了|不用回了?|别再回了|别说了|别接话|别追问|别再问了)(?:[啊啦了吧]*)(?:$|[，,。!！\s])"
)


def _normalize_outbound_items(
    action: dict[str, Any],
    *,
    max_text: int,
) -> list[dict[str, Any]]:
    """Normalize reply/sticker/mixed actions into an ordered outbound item list."""
    raw_items = action.get("items")
    out: list[dict[str, Any]] = []
    text_cnt = 0
    has_sticker = False
    if isinstance(raw_items, list) and raw_items:
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            kind = str(it.get("type") or "")
            if kind == "sticker":
                sid = str(it.get("id") or "")
                if sid and not has_sticker:
                    out.append({"type": "sticker", "id": sid})
                    has_sticker = True
            elif kind == "text":
                txt = str(it.get("text") or "")
                if txt and text_cnt < max_text:
                    out.append({"type": "text", "text": txt})
                    text_cnt += 1
        return out
    if action.get("action") == "sticker" and action.get("id"):
        return [{"type": "sticker", "id": str(action["id"])}]
    for b in list(action.get("bubbles") or [])[:max_text]:
        if isinstance(b, str) and b:
            out.append({"type": "text", "text": b})
    return out


def _bubble_pause_seconds(
    item: dict[str, Any],
    *,
    delay_range: list[float] | tuple[float, float] | None = None,
    rng: random.Random | None = None,
) -> float:
    """Sample a pause for the upcoming bubble, with longer text favoring longer pauses."""
    if BUBBLE_INTERVAL <= 0:
        return 0.0
    lo, hi = DEFAULT_BUBBLE_DELAY_RANGE
    if isinstance(delay_range, (list, tuple)) and len(delay_range) == 2:
        if all(type(x) is int or (type(x) is float and math.isfinite(x)) for x in delay_range):
            lo = float(max(0.0, min(MAX_BUBBLE_DELAY_SECONDS, delay_range[0])))
            hi = float(max(lo, min(MAX_BUBBLE_DELAY_SECONDS, delay_range[1])))
    if hi <= 0:
        return 0.0
    if lo == hi:
        return round(lo, 3)

    length = 0 if item.get("type") == "sticker" else len(str(item.get("text") or ""))
    mode = lo + (hi - lo) * (0.2 + 0.6 * min(length / 30, 1.0))
    pause = (rng or random).triangular(lo, hi, mode)
    return max(lo, min(hi, round(pause, 3)))


class BotEngine:
    """Platform-agnostic per-character message processor, state machine, and trace recorder."""

    def __init__(
        self,
        store: ChatStateRepo,
        engine: Any,
        send: Any,
        owner: str | None,
        self_id: str,
        name: str = "机器人",
        *,
        bot_id: str = "",
        aliases: tuple[str, ...] = (),
        platform: str = "onebot_v11",
        driver: PlatformDriver | None = None,
        coordinator: DecisionCoordinator | None = None,
        obs_repo: ObservabilityRepo | None = None,
        live_bus: BotLiveBus | None = None,
        should_save: Callable[[], bool] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.bot_id = bot_id or name
        self.platform = platform
        self.driver = driver or get_platform_driver(platform)
        self.name = name
        self.aliases = tuple(alias.casefold() for alias in aliases if alias)
        self.store = store
        self.engine = engine
        self.send = send
        self.owner = str(owner) if owner else None
        self.self_id = str(self_id or "")
        self._should_save = should_save
        self.rng = rng or random.Random()
        self._stopped = False
        self._obs_sem = asyncio.Semaphore(128)
        self.rooms: dict[str, RoomState] = defaultdict(RoomState)
        self.jobs: set[asyncio.Task[Any]] = set()
        self.bg_jobs: set[asyncio.Task[Any]] = set()
        self.non_interruptible_sends: set[asyncio.Task[Any]] = set()
        self.vision: Any = None
        self.panel: Any = None
        self._reserve_lock = asyncio.Lock()
        self._backfill_lock = asyncio.Lock()
        self._last_backfill_at: float = 0.0
        self.pending_replies: dict[str, set[str]] = defaultdict(set)
        self.pending_stickers: dict[str, set[str]] = defaultdict(set)
        self.coordinator = coordinator or DEFAULT_DECISION_COORDINATOR
        self.obs: ObservabilityRepo | None = obs_repo or (
            ObservabilityRepo(store) if isinstance(store, ChatStateRepo) else None
        )
        self.bus = live_bus

    @property
    def stopped(self) -> bool:
        return self._stopped

    def request_stop(self) -> None:
        """Close new turn/bubble execution gates immediately while letting any single in-flight send finish bookkeeping."""
        self._stopped = True
        for chat, room in self.rooms.items():
            room.cancel_proactive()
            room.clear_poke_queue()
            if self.bus is not None:
                self.bus.clear_pending_room(chat)

    def _epoch_ok(self) -> bool:
        return not self._stopped and (self._should_save() if self._should_save is not None else True)

    def _track(self, coro: Any, *, background: bool = False) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        bucket = self.bg_jobs if background else self.jobs
        bucket.add(task)
        task.add_done_callback(bucket.discard)
        return task

    def schedule_history_backfill(
        self, *, reason: str = "reconnect", force: bool = False,
    ) -> asyncio.Task[Any] | None:
        if self._stopped or not hasattr(self.send, "fetch_group_history"):
            return None
        return self._track(self.backfill_enabled_groups(reason=reason, force=force), background=True)

    async def backfill_enabled_groups(
        self, *, count: int = 30, reason: str = "reconnect", force: bool = False,
    ) -> dict[str, int]:
        if not self._epoch_ok() or not self.panel or not hasattr(self.send, "fetch_group_history"):
            return {}
        async with self._backfill_lock:
            if not self._epoch_ok():
                return {}
            if not force and self._last_backfill_at and time.monotonic() - self._last_backfill_at < 10:
                return {}
            try:
                _, state = await asyncio.to_thread(self.panel.state)
            except Exception as exc:
                log.warning("history backfill settings unavailable: %s", type(exc).__name__)
                return {}

            per_group: dict[str, int] = {}
            for chat in tuple(state.get("enabled_groups", ())):
                if not self._epoch_ok():
                    break
                try:
                    if not self.panel.snapshot(chat).get("enabled"):
                        continue
                    records = await self.send.fetch_group_history(
                        chat, count=count, self_id=self.self_id, bot_name=self.name, owner=self.owner,
                    )
                    if not records or not self._epoch_ok():
                        continue
                    if not self.panel.snapshot(chat).get("enabled"):
                        continue
                    added = await asyncio.to_thread(self.store.backfill_messages, chat, records)
                    if added > 0:
                        per_group[chat] = added
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("group history backfill skipped: %s", type(exc).__name__)

            self._last_backfill_at = time.monotonic()
            total_added = sum(per_group.values())
            if total_added and self._epoch_ok():
                self._safe_log_event(
                    "platform",
                    f"重连补全离线群聊记录：{len(per_group)} 个群新增 {total_added} 条上下文",
                    detail={
                        "action": "history_backfill", "reason": reason,
                        "added": total_added, "groups": per_group,
                    },
                )
            return per_group

    def _private_chat_allowed(self, uid: str, cfg: dict[str, Any] | None) -> bool:
        if self.owner and uid == self.owner:
            return True
        if not cfg or not cfg.get("private_chat_enabled"):
            return False
        wl = cfg.get("private_chat_whitelist")
        if not wl:
            return True
        return uid in wl

    def _chat_display_name(self, chat_key: str, fallback: str = "") -> str:
        if fallback:
            return fallback
        if self.panel and hasattr(self.panel, "known_rooms"):
            known = self.panel.known_rooms.get(chat_key)
            if known:
                return str(known)
        if chat_key.lower().startswith("private:"):
            return "私聊 · " + chat_key.split(":", 1)[1]
        return chat_key

    def _schedule_obs_write(self, fn: Callable[[], Any]) -> None:
        """Dispatch SQLite observability writes off the asyncio event loop if one is running."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                fn()
            except Exception:
                pass
            return

        async def _runner() -> None:
            async with self._obs_sem:
                try:
                    await asyncio.to_thread(fn)
                except Exception as exc:
                    log.debug("observability async write skipped: %s", type(exc).__name__)

        self._track(_runner(), background=True)

    def _safe_log_event(
        self,
        kind: str,
        summary: str,
        *,
        level: str = "info",
        chat_key: str = "",
        chat_name: str = "",
        sender_id: str = "",
        sender_name: str = "",
        message_id: str = "",
        trace_id: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        if self.obs is None and self.bus is None:
            return
        resolved_name = self._chat_display_name(chat_key, chat_name) if chat_key else ""
        room = self.rooms.get(chat_key)
        if kind == "received" and room and room.active_trace_id:
            detail = {**(detail or {}), "during_trace_ids": [room.active_trace_id]}
        entry = EventLogEntry(
            kind=kind,
            summary=summary,
            level=level,
            chat_key=chat_key,
            chat_name=resolved_name,
            sender_id=sender_id,
            sender_name=sender_name,
            message_id=message_id,
            trace_id=trace_id,
            detail=detail or {},
        )
        if self.bus is not None:
            try:
                self.bus.emit("event", entry.to_dict())
            except Exception:
                pass
        obs = self.obs
        if obs is not None:
            try:
                if hasattr(obs, "enqueue_event"):
                    obs.enqueue_event(entry)
                else:
                    self._schedule_obs_write(lambda: obs.log_event(entry))
            except Exception as exc:
                log.debug("observability enqueue_event skipped: %s", type(exc).__name__)

    def _safe_metric(self, metric: str, chat_key: str = "", value: float = 1.0) -> None:
        obs = self.obs
        if obs is None:
            return
        try:
            if hasattr(obs, "enqueue_metric"):
                obs.enqueue_metric(metric, chat_key=chat_key, value=value)
            else:
                self._schedule_obs_write(lambda: obs.record_metric(metric, chat_key=chat_key, value=value))
        except Exception:
            pass

    def _record_rate_event(self, chat: str, kind: str, *, count: int = 1, ts: float | None = None) -> None:
        if hasattr(self.store, "record_rate_event"):
            try:
                self.store.record_rate_event(chat, kind, count=count, ts=ts)
            except Exception as exc:
                log.debug("record_rate_event skipped: %s", type(exc).__name__)

    def _check_hourly_limits(
        self,
        chat: str,
        *,
        direct: bool,
        private: bool,
        policy: dict[str, Any],
        now: float,
        planned_bubbles: int = 1,
        continuing: bool = False,
    ) -> tuple[bool, str, dict[str, Any]]:
        if private or not hasattr(self.store, "hourly_usage"):
            return True, "", {}
        usage = self.store.hourly_usage(chat, now)
        exempt = direct and bool(policy.get("hourly_direct_exempt", False))
        if not continuing:
            hp = int(policy.get("hourly_proactive_turns", 0))
            if not direct and hp > 0 and usage["chat_proactive_turns"] >= hp:
                return False, "hourly_proactive_turns", {**usage, "limit": hp}
            hc = int(policy.get("hourly_chat_turns", 0))
            if not exempt and hc > 0 and usage["chat_turns"] >= hc:
                return False, "hourly_chat_turns", {**usage, "limit": hc}
            hg = int(policy.get("hourly_global_turns", 0))
            if not exempt and hg > 0 and usage["global_turns"] >= hg:
                return False, "hourly_global_turns", {**usage, "limit": hg}
        hb = int(policy.get("hourly_chat_bubbles", 0))
        if not exempt and hb > 0 and usage["chat_bubbles"] + max(1, planned_bubbles) > hb:
            return False, "hourly_chat_bubbles", {**usage, "limit": hb}
        return True, "", usage

    @staticmethod
    def _hourly_limit_message(reason: str, detail: dict[str, Any]) -> str:
        limit = detail.get("limit", 0)
        if reason == "hourly_proactive_turns":
            return f"触发本群每小时主动插话上限（{detail.get('chat_proactive_turns', 0)}/{limit} 轮），跳过"
        if reason == "hourly_chat_turns":
            return f"触发本群每小时回复轮数上限（{detail.get('chat_turns', 0)}/{limit} 轮），跳过"
        if reason == "hourly_global_turns":
            return f"触发全角色每小时回复轮数上限（{detail.get('global_turns', 0)}/{limit} 轮），跳过"
        if reason == "hourly_chat_bubbles":
            return f"触发本群每小时消息条数上限（{detail.get('chat_bubbles', 0)}/{limit} 条），跳过"
        return f"触发小时限流（{reason}），跳过"

    def _safe_save_trace(self, tracer: TurnTraceBuilder) -> None:
        trace_copy = tracer.trace
        if self.bus is not None:
            try:
                self.bus.emit(
                    "trace",
                    {
                        "trace_id": trace_copy.trace_id,
                        "chat_key": trace_copy.chat_key,
                        "chat_name": trace_copy.chat_name,
                        "outcome": trace_copy.outcome,
                        "mode": trace_copy.mode,
                        "elapsed_ms": trace_copy.elapsed_ms,
                        "planned_bubbles": list(trace_copy.planned_bubbles),
                        "final_bubbles": list(trace_copy.final_bubbles),
                    },
                )
            except Exception:
                pass
        obs = self.obs
        if obs is not None:
            try:
                if hasattr(obs, "enqueue_trace"):
                    obs.enqueue_trace(trace_copy)
                else:
                    self._schedule_obs_write(lambda: obs.save_trace(trace_copy))
            except Exception as exc:
                log.debug("observability enqueue_trace skipped: %s", type(exc).__name__)

    async def _cache_owner_stickers(self, mid: str, files: list[tuple[str, str]]) -> None:
        if not self.panel or not hasattr(self.send, "download") or not self._epoch_ok():
            return
        now = int(time.time())
        for kind, ref in files:
            if not self._epoch_ok():
                return
            try:
                raw = await self.send.download(mid, kind, ref)
                if not raw or not self._epoch_ok():
                    continue
                asset_id, filename = await asyncio.to_thread(
                    save_sticker_bytes, self.panel.folder, raw
                )
                if not self._epoch_ok():
                    continue
                await asyncio.to_thread(
                    self.panel.add_asset, asset_id, ref, str(mid), now, filename
                )
            except Exception as exc:
                log.warning("sticker cache failed: %s", type(exc).__name__)

    async def _resolve_unknown_parent(
        self, chat: str, reply_id: str, *, private: bool = False
    ) -> dict[str, Any] | None:
        if not reply_id or not hasattr(self.send, "lookup_message"):
            return None
        try:
            info = await asyncio.wait_for(
                self.send.lookup_message(
                    chat,
                    reply_id,
                    self_id=self.self_id,
                    bot_name=self.name,
                    owner=self.owner,
                ),
                timeout=3.0,
            )
        except Exception:
            return None
        if not info or not info.get("text"):
            return None
        if self.panel:
            snap = await asyncio.to_thread(self.panel.snapshot, chat)
            if private:
                peer_uid = chat.split(":", 1)[1] if chat.lower().startswith("private:") else chat
                if not self._private_chat_allowed(peer_uid, snap):
                    return None
            elif not snap.get("enabled"):
                return None
        await asyncio.to_thread(
            self.store.cache_external_message,
            info["mid"],
            chat,
            info["speaker"],
            info["text"],
            ts=info.get("ts") or 0,
            uid=info.get("uid") or "",
            files=info.get("files") or None,
        )
        return info

    async def _resolve_and_dispatch(
        self,
        chat_type: str,
        chat_id: str,
        chat: str,
        room: RoomState,
        mid: str,
        text: str,
        speaker: str,
        reply_id: str,
        arrival_seq: int,
        pinned_mode: str,
        corr_trace_id: str = "",
    ) -> None:
        if self._stopped:
            return
        private = chat_type == "private"
        info = await self._resolve_unknown_parent(chat, reply_id, private=private)
        if self._stopped or arrival_seq <= room.latest_stop_arrival or room.mute_until > time.time():
            return
        if self.panel:
            snap = await asyncio.to_thread(self.panel.snapshot, chat)
            if private:
                if not self._private_chat_allowed(chat_id, snap):
                    return
            elif not snap.get("enabled"):
                return
            if pinned_mode == "live" and not snap.get("live_reply", False):
                return
            if pinned_mode == "observe_dry_run" and not snap.get("dry_run_in_observe", False):
                return
        else:
            snap = None

        parent = (info["mid"], info["speaker"], info["text"]) if info else None
        is_direct_quote = bool(info and self.self_id and info.get("uid") == self.self_id)
        if is_direct_quote:
            if not private and STOP_TURN_RE.match(text.replace(self.name, "").strip()):
                if arrival_seq > max(room.latest_stop_arrival, room.latest_direct_arrival):
                    room.latest_stop_arrival = arrival_seq
                    room.latest_direct_arrival = max(room.latest_direct_arrival, arrival_seq)
                    self._stop_room(chat, room, up_to_arrival=arrival_seq)
                return
            if arrival_seq <= room.latest_direct_arrival:
                return
            self._safe_metric("direct", chat)
            if not private and pinned_mode == "live":
                self._record_rate_event(chat, "mention")
            self._schedule_direct(
                chat_type, chat_id, chat, room, mid, (mid, parent) if parent else None,
                arrival_seq=arrival_seq, preview=f"{speaker}: {text}", pinned_mode=pinned_mode,
                corr_trace_id=corr_trace_id, backfilled_quote=True,
            )
            return

        if arrival_seq < room.arrival_seq or arrival_seq <= room.latest_direct_arrival:
            return
        if snap and snap.get("proactive_interval", 180) <= 0:
            return
        self._schedule_proactive(
            chat_type,
            chat_id,
            chat,
            room,
            mid,
            (mid, parent) if parent else None,
            speaker=speaker, text=text, cfg=snap,
            pinned_mode=pinned_mode,
            corr_trace_id=corr_trace_id,
        )

    def _suppression(self, chat: str, cfg: dict[str, Any], now: float) -> dict[str, Any]:
        policy = cfg.get("reply_policy") or {}
        interval = cfg.get("proactive_interval", 180)
        mentions = 0
        if (
            interval > 0 and policy.get("mention_suppress_enabled", True)
            and hasattr(self.store, "recent_mentions")
        ):
            window = int(policy.get("mention_suppress_window_min", 60)) * 60
            mentions = self.store.recent_mentions(chat, window, now)
        return compute_mention_suppression(mentions, interval, policy)

    def _clear_batch_pending(self, chat: str, room: RoomState) -> None:
        if self.bus is not None and room.proactive_pending_seq is not None:
            self.bus.clear_pending_room(chat, room.proactive_pending_seq)
        room.proactive_pending_seq = None

    def _stop_room(self, chat: str, room: RoomState, *, up_to_arrival: int | None = None) -> None:
        room.stop_seq += 1
        room.direct_seq += 1
        if up_to_arrival is None:
            room.latest_stop_arrival = max(room.latest_stop_arrival, room.arrival_seq)
        room.cancel_proactive()
        room.clear_poke_queue(up_to_arrival=up_to_arrival)
        pw = room.poke_worker_task
        if (
            up_to_arrival is None
            and pw is not None
            and not pw.done()
            and pw not in self.non_interruptible_sends
        ):
            # Detach before cancel so a new poke arriving in the same tick spawns a fresh worker
            # even if the cancelled coroutine never enters its body/finally block.
            room.poke_worker_task = None
            pw.cancel()
        room.proactive_watermark_ts = time.time()
        if self.bus is not None:
            self.bus.clear_pending_room(chat)

    def _publish_batch_pending(self, chat: str, room: RoomState) -> None:
        if self.bus is None or not room.proactive_batch_count:
            return
        _, speaker, text = room.proactive_batch_items[-1]
        room.proactive_pending_seq = self.bus.set_pending_room(
            chat,
            chat_name=self._chat_display_name(chat, room.proactive_chat_name),
            direct=False,
            trigger_at=room.proactive_deadline,
            preview=f"{speaker}: {text}",
            pending_count=room.proactive_batch_count,
            interval_sec=room.proactive_interval,
        )

    def _proactive_block_reason(
        self, chat: str, room: RoomState, cfg: dict[str, Any] | None, now: float, deadline: float
    ) -> str:
        quiet_hours = cfg.get("quiet_hours") if cfg else None
        if not all(in_active_hours(datetime.fromtimestamp(t, TZ).hour, quiet_hours) for t in (now, deadline)):
            return "entered_quiet_hours"
        if not room.has_space_at(deadline):
            return "proactive_burst_limit"
        if self.panel:
            policy = dict((cfg or {}).get("reply_policy") or default_reply_policy_dict())
            ok_rate, rate_reason, _ = self._check_hourly_limits(
                chat, direct=False, private=False, policy=policy, now=deadline, planned_bubbles=1
            )
            if not ok_rate:
                return rate_reason
        return ""

    def _plan_proactive(
        self, chat: str, room: RoomState, cfg: dict[str, Any] | None, now: float, interval: int
    ) -> tuple[float, str]:
        """Use one deadline for prediction and arming, withdrawing a blocked pending batch."""
        batch_start = room.proactive_batch_start_ts if room.proactive_batch_count else now
        deadline = max(batch_start, room.proactive_watermark_ts) + interval
        reason = self._proactive_block_reason(chat, room, cfg, now, deadline)
        if reason and room.proactive_batch_count:
            self._clear_batch_pending(chat, room)
            room.cancel_proactive(pending_only=True)
        return deadline, reason

    def _arm_proactive(self, chat: str, room: RoomState, interval: int, deadline: float) -> None:
        timer = room.proactive_timer_task
        room.proactive_interval = interval
        changed = abs(room.proactive_deadline - deadline) >= 0.5
        room.proactive_deadline = deadline
        if timer is None or timer.done() or changed:
            if timer is not None and not timer.done():
                timer.cancel()
            room.generation += 1
            room.proactive_timer_task = self._track(
                self._respond_proactive(chat, room, room.generation, room.stop_seq, deadline)
            )
        self._publish_batch_pending(chat, room)

    def _schedule_proactive(
        self,
        chat_type: str,
        chat_id: str,
        chat: str,
        room: RoomState,
        mid: str,
        quote: Quote,
        *,
        speaker: str = "",
        text: str = "",
        chat_name: str = "",
        cfg: dict[str, Any] | None = None,
        pinned_mode: str = "live",
        corr_trace_id: str = "",
    ) -> str:
        if self._stopped or chat_type == "private":
            return ""
        now = time.time()
        interval = self._suppression(chat, cfg or {}, now)["effective_interval"]
        if interval <= 0:
            return ""
        if not room.proactive_batch_count and room.proactive_watermark_ts <= 0 and hasattr(
            self.store, "last_proactive_watermark"
        ):
            room.proactive_watermark_ts = self.store.last_proactive_watermark(chat)
        deadline, reason = self._plan_proactive(chat, room, cfg, now, interval)
        if reason:
            return reason
        room.append_proactive_batch(mid, speaker, text, quote, now, pinned_mode)
        room.proactive_chat_id = chat_id
        room.proactive_chat_name = chat_name or room.proactive_chat_name
        room.proactive_trace_id = corr_trace_id
        self._arm_proactive(chat, room, interval, deadline)
        return ""

    def reschedule_proactive_rooms(self) -> None:
        for chat, room in self.rooms.items():
            cfg_poke = self.panel.snapshot(chat) if self.panel else None
            if cfg_poke is not None:
                is_priv = chat.lower().startswith("private:")
                poke_pol = cfg_poke.get("poke_policy") or {}
                allowed = (
                    self._private_chat_allowed(chat.split(":", 1)[1], cfg_poke)
                    if is_priv
                    else bool(cfg_poke.get("enabled"))
                )
                if (
                    self._stopped
                    or not allowed
                    or not poke_pol.get("enabled")
                    or not (cfg_poke.get("live_reply") or cfg_poke.get("dry_run_in_observe"))
                ):
                    room.poke_policy_epoch += 1
                    room.poke_live_epoch += 1
                    room.clear_poke_queue()
                elif not cfg_poke.get("live_reply"):
                    # Permanently invalidate in-flight and queued live pokes on entering observe mode.
                    room.poke_live_epoch += 1
                    room.poke_queue = type(room.poke_queue)(
                        it for it in room.poke_queue if it.pinned_mode != "live"
                    )
            if not room.proactive_batch_count:
                continue
            cfg = self.panel.snapshot(chat) if self.panel else {"enabled": True, "live_reply": True}
            if (
                self._stopped or not cfg.get("enabled") or cfg.get("proactive_interval", 180) <= 0
                or not (cfg.get("live_reply") or cfg.get("dry_run_in_observe"))
            ):
                self._clear_batch_pending(chat, room)
                room.cancel_proactive()
                continue
            if not cfg.get("live_reply"):
                room.proactive_pinned_mode = "observe_dry_run"
            now = time.time()
            interval = self._suppression(chat, cfg, now)["effective_interval"]
            deadline, reason = self._plan_proactive(chat, room, cfg, now, interval)
            if not reason:
                self._arm_proactive(chat, room, interval, deadline)

    async def _advance_watermark(self, chat: str, room: RoomState, stamp: float, dry_run: bool) -> None:
        room.proactive_watermark_ts = max(stamp, room.proactive_watermark_ts)
        if room.proactive_batch_count:
            cfg = self.panel.snapshot(chat) if self.panel else None
            interval = room.proactive_interval
            deadline, reason = self._plan_proactive(chat, room, cfg, stamp, interval)
            if not reason:
                self._arm_proactive(chat, room, interval, deadline)
        if not dry_run and hasattr(self.store, "record_proactive_watermark"):
            try:
                await asyncio.to_thread(self.store.record_proactive_watermark, chat, stamp)
            except Exception as exc:
                # Keep the in-memory cooldown and finish accounting for any delivered bubble.
                log.warning("watermark persistence failed: %s", type(exc).__name__)

    def receive(self, raw_event: dict[str, Any] | IncomingEvent) -> bool:
        """Accept either a raw platform event dict or IncomingEvent. Returns True if newly accepted."""
        if self._stopped:
            return False
        if isinstance(raw_event, IncomingEvent):
            ev = raw_event
            if self.self_id and ev.self_id != self.self_id:
                return False
            if self.self_id and ev.sender_id == self.self_id:
                return False
        else:
            parsed_ev = self.driver.parse_raw_event(
                raw_event,
                bound_self_id=self.self_id,
                bot_name=self.name,
            )
            if parsed_ev is None:
                return False
            ev = parsed_ev

        private = ev.chat_type == "private"

        if ev.timestamp is not None and ev.timestamp > 0 and time.time() - ev.timestamp > 300:
            return False

        if ev.event_type == "poke":
            return self._receive_poke(ev)

        text = ev.text
        if not text:
            return False

        chat = ev.chat_key
        raw_chat_id = ev.chat_id
        uid = ev.sender_id
        mid = ev.message_id

        cfg: dict[str, Any] | None = None
        if self.panel:
            if not private and self._epoch_ok():
                if self.panel.needs_room_write(chat, ev.chat_name or None):
                    def _safe_seen() -> None:
                        if self._epoch_ok():
                            self.panel.seen(chat, ev.chat_name or None)

                    self._track(asyncio.to_thread(_safe_seen), background=True)
            cfg = self.panel.snapshot(chat)

        # Unauthorized private chat or non-whitelisted group: strictly NO message persistence, NO event log, NO trace, NO model call!
        if private:
            if not self._private_chat_allowed(uid, cfg):
                return False
        elif cfg is not None and not cfg.get("enabled"):
            return False

        address = LINK_RE.sub(" ", text)
        shared_link = address != text
        folded = address.casefold()
        named = (bool(self.name) and self.name.casefold() in folded) or any(a in folded for a in self.aliases)
        parent = self.store.parent(chat, ev.reply_to_id) if ev.reply_to_id else None
        direct = (
            private
            or named
            or ev.mentioned_bot
            or (parent is not None and parent[1] == BOT_SPEAKER)
        )

        if self.owner and uid == self.owner:
            speaker = OWNER_SPEAKER
        else:
            nick = (ev.sender_name or "").strip()[:16]
            if (
                not nick
                or nick in (BOT_SPEAKER, OWNER_SPEAKER)
                or nick.startswith((BOT_SPEAKER, OWNER_SPEAKER))
            ):
                speaker = "群友" + uid[-4:]
            else:
                speaker = nick

        chat_label = ev.chat_name or (f"私聊 · {speaker}" if private else "")
        msg_ts = int(ev.timestamp) if ev.timestamp is not None and ev.timestamp > 0 else None
        if not self.store.add(mid, chat, speaker, text, ts=msg_ts, uid=uid):
            return False
        if ev.files:
            self.store.add_media(chat, mid, ev.files)
            if private and uid == self.owner and self._epoch_ok():
                self._track(self._cache_owner_stickers(mid, ev.files), background=True)

        room = self.rooms[chat]
        room.arrival_seq += 1
        my_arrival = room.arrival_seq

        is_mute_cmd = bool(
            re.fullmatch(
                re.escape(self.name)
                + r"[，, ]*(说话|取消闭嘴|解除静音|闭嘴|静音)\s*(?:(\d{1,3})(m|h))?[！!。]?",
                text,
            )
        )
        is_stop_cmd = bool(
            not private and direct and STOP_TURN_RE.match(text.replace(self.name, "").strip())
        )
        is_bare_at = bool(self.name and text.strip().casefold() == self.name.casefold())

        is_live = True if cfg is None else bool(cfg.get("live_reply", False))
        is_dry_run = (not is_live) and bool(cfg and cfg.get("dry_run_in_observe", False))
        self._safe_metric("received", chat)
        if direct:
            self._safe_metric("direct", chat)
            if not private and not is_dry_run and not is_mute_cmd and not is_stop_cmd:
                self._record_rate_event(chat, "mention")

        # Auto-collect plain text utterances from watched target accounts in enabled groups (corpus mode only).
        will_collect = False
        if (
            not private
            and cfg
            and cfg.get("reply_mode", "corpus") != "ai"
            and cfg.get("auto_collect_enabled")
            and uid in cfg.get("auto_collect_targets", ())
            and not ev.has_media
            and not ev.files
            and not ev.is_card_share
            and not is_mute_cmd
            and not is_stop_cmd
            and not is_bare_at
        ):
            clean_rep = clean_text(strip_leading_bot_mention(text, self.name))
            if clean_rep and is_usable_message(clean_rep):
                will_collect = True
                trigger = ""
                if ev.reply_to_id:
                    p_row = self.store.parent_with_uid(chat, ev.reply_to_id)
                    if (
                        p_row
                        and p_row[1] != BOT_SPEAKER
                        and p_row[3]
                        and p_row[3] != uid
                        and is_usable_message(clean_text(p_row[2]))
                    ):
                        trigger = clean_text(p_row[2])[:220]
                if not trigger:
                    prev_row = self.store.last_other_utterance(chat, uid, mid, target_ts=msg_ts)
                    if prev_row and is_usable_message(clean_text(prev_row[2])):
                        trigger = clean_text(prev_row[2])[:220]
                g_name = ev.chat_name or self._chat_display_name(chat)

                def _safe_collect() -> None:
                    if not self._epoch_ok():
                        return
                    try:
                        added = self.panel.collect_live_utterance(
                            chat, g_name, trigger, clean_rep, uid, msg_ts
                        )
                        if added and self._epoch_ok():
                            self._safe_metric("auto_collect", chat)
                            self._safe_log_event(
                                "collect",
                                f"自动收录原话：{clean_rep[:80]}",
                                chat_key=chat,
                                chat_name=g_name,
                                sender_id=uid,
                                sender_name=speaker,
                                message_id=mid,
                                detail={"trigger": trigger, "reply": clean_rep},
                            )
                    except Exception as exc:
                        log.warning("auto_collect skipped: %s", type(exc).__name__)

                self._track(asyncio.to_thread(_safe_collect), background=True)

        corr_trace_id = new_trace_id()
        command = re.fullmatch(
            re.escape(self.name)
            + r"[，, ]*(说话|取消闭嘴|解除静音|闭嘴|静音)\s*(?:(\d{1,3})(m|h))?[！!。]?",
            text,
        )
        if command and self.owner and uid == self.owner:
            word, n, unit = command.groups()
            room.mute_until = (
                time.time() + int(n or 2) * (60 if unit == "m" else 3600)
                if word in ("闭嘴", "静音")
                else 0
            )
            room.latest_stop_arrival = my_arrival
            room.latest_direct_arrival = max(room.latest_direct_arrival, my_arrival)
            self._stop_room(chat, room)
            self._safe_log_event(
                "config",
                f"管理员会话控制：{word}",
                chat_key=chat,
                chat_name=ev.chat_name,
                sender_id=uid,
                sender_name=speaker,
                message_id=mid,
                detail={"command": word, "mute_until": room.mute_until},
            )
            if word != "说话":
                self._safe_log_event(
                    "received",
                    f"{speaker}: {text[:100]}",
                    chat_key=chat,
                    chat_name=ev.chat_name,
                    sender_id=uid,
                    sender_name=speaker,
                    message_id=mid,
                    detail={"disposition": "owner_mute_cmd", "word": word},
                )
                return True

        if is_stop_cmd:
            room.latest_stop_arrival = my_arrival
            room.latest_direct_arrival = max(room.latest_direct_arrival, my_arrival)
            self._stop_room(chat, room)
            self._safe_log_event(
                "received",
                f"{speaker}: {text[:100]}",
                chat_key=chat,
                chat_name=ev.chat_name,
                sender_id=uid,
                sender_name=speaker,
                message_id=mid,
                detail={"disposition": "stop_cmd", "direct": direct},
            )
            return True

        plain_share = (shared_link or ev.is_card_share) and not (named or ev.mentioned_bot)
        if not private and (ev.mentions_other or plain_share):
            self._safe_log_event(
                "received",
                f"{speaker}: {text[:100]}",
                chat_key=chat,
                chat_name=ev.chat_name,
                sender_id=uid,
                sender_name=speaker,
                message_id=mid,
                detail={"disposition": "ignored_share_or_other_mention"},
            )
            return True

        if not is_live and not is_dry_run:
            self._safe_log_event(
                "received",
                f"{speaker}: {text[:100]}",
                chat_key=chat,
                chat_name=chat_label,
                sender_id=uid,
                sender_name=speaker,
                message_id=mid,
                detail={
                    "disposition": "observe_recorded",
                    "direct": direct,
                    "auto_collect_candidate": will_collect,
                },
            )
            return True

        if room.mute_until > time.time():
            self._safe_log_event(
                "received",
                f"{speaker}: {text[:100]}",
                chat_key=chat,
                chat_name=chat_label,
                sender_id=uid,
                sender_name=speaker,
                message_id=mid,
                detail={"disposition": "room_muted"},
            )
            return True

        pinned_mode = "live" if is_live else "observe_dry_run"
        chat_type = "private" if private else "group"
        quote = (mid, parent) if parent else None
        unknown_parent = ev.reply_to_id if (ev.reply_to_id and not parent) else None

        if direct:
            self._safe_log_event(
                "received",
                f"{speaker}: {text[:100]}",
                chat_key=chat,
                chat_name=chat_label,
                sender_id=uid,
                sender_name=speaker,
                message_id=mid,
                trace_id=corr_trace_id,
                detail={"disposition": "queued_direct", "mode": pinned_mode, "direct": True},
            )
            self._schedule_direct(
                chat_type, raw_chat_id, chat, room, mid, quote,
                arrival_seq=my_arrival, preview=f"{speaker}: {text}", pinned_mode=pinned_mode,
                corr_trace_id=corr_trace_id, chat_name=chat_label, unknown_parent=unknown_parent,
            )
            return True

        if unknown_parent and hasattr(self.send, "lookup_message"):
            self._safe_log_event(
                "received",
                f"{speaker}: {text[:100]}",
                chat_key=chat,
                chat_name=ev.chat_name,
                sender_id=uid,
                sender_name=speaker,
                message_id=mid,
                trace_id=corr_trace_id,
                detail={"disposition": "resolving_quote", "mode": pinned_mode},
            )
            self._track(
                self._resolve_and_dispatch(
                    chat_type,
                    raw_chat_id,
                    chat,
                    room,
                    mid,
                    text,
                    speaker,
                    unknown_parent,
                    my_arrival,
                    pinned_mode,
                    corr_trace_id,
                )
            )
            return True

        if cfg and cfg.get("proactive_interval", 180) <= 0:
            self._safe_log_event(
                "received",
                f"{speaker}: {text[:100]}",
                chat_key=chat,
                chat_name=ev.chat_name,
                sender_id=uid,
                sender_name=speaker,
                message_id=mid,
                detail={"disposition": "stored_mention_only"},
            )
            return True

        block_reason = self._schedule_proactive(
            chat_type,
            raw_chat_id,
            chat,
            room,
            mid,
            quote,
            speaker=speaker, text=text, chat_name=chat_label, cfg=cfg,
            pinned_mode=pinned_mode,
            corr_trace_id=corr_trace_id,
        )
        self._safe_log_event(
            "received",
            f"{speaker}: {text[:100]}",
            chat_key=chat,
            chat_name=ev.chat_name,
            sender_id=uid,
            sender_name=speaker,
            message_id=mid,
            trace_id=corr_trace_id,
            detail={
                "disposition": "stored_proactive_blocked", "reason": block_reason,
                "mode": pinned_mode, "direct": False,
            } if block_reason else {
                "disposition": "batched_proactive", "mode": pinned_mode, "direct": False,
                "batch_count": room.proactive_batch_count, "trigger_at": room.proactive_deadline,
            },
        )
        return True

    def _schedule_direct(
        self, chat_type: str, chat_id: str, chat: str, room: RoomState, mid: str, quote: Quote,
        *, arrival_seq: int, preview: str, pinned_mode: str, corr_trace_id: str,
        chat_name: str = "", unknown_parent: str | None = None, backfilled_quote: bool = False,
    ) -> None:
        # Register synchronously: a timer already ready on this loop tick must
        # see the direct turn before its coroutine gets a chance to start.
        room.latest_direct_arrival = arrival_seq
        room.active_direct += 1
        room.direct_idle.clear()
        room.cancel_running_proactive()
        pending_seq = None
        if self.bus is not None:
            pending_seq = self.bus.set_pending_room(
                chat, chat_name=self._chat_display_name(chat, chat_name), direct=True,
                trigger_at=time.time() + DIRECT_DELAY, preview=preview,
                pending_count=room.proactive_batch_count + 1,
            )
        self._track(self._respond_direct(
            chat_type, chat_id, chat, room, mid, quote, unknown_parent, room.stop_seq, DIRECT_DELAY,
            pinned_mode=pinned_mode, backfilled_quote=backfilled_quote,
            pending_seq=pending_seq, corr_trace_id=corr_trace_id,
        ))

    async def _respond_direct(
        self,
        chat_type: str,
        chat_id: str,
        chat: str,
        room: RoomState,
        target: str,
        quote: Quote,
        unknown_parent: str | None,
        stop_seq: int,
        delay: float,
        *,
        pinned_mode: str = "live",
        backfilled_quote: bool = False,
        pending_seq: int | None = None,
        corr_trace_id: str = "",
    ) -> None:
        queued_stage_id = ""
        queued_at = None
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            if self.bus is not None:
                self.bus.clear_pending_room(chat, pending_seq)
            if self._stopped:
                return
            if room.lock.locked():
                queued_at = (time.time(), time.monotonic())
            if queued_at and self.bus is not None and corr_trace_id:
                queued_stage_id = corr_trace_id
                self.bus.set_stage(
                    queued_stage_id,
                    chat_key=chat,
                    chat_name=self._chat_display_name(chat),
                    stage="queued",
                    started_at=queued_at[0],
                    progress=[{"stage": "queued", "event": "stage", "at_ms": 0}],
                    model=getattr(self.engine, "model", ""),
                    detail="排队等待同群上一条回复完成…",
                )
            async with room.lock:
                if self._stopped:
                    return
                await self._execute_turn(
                    chat_type,
                    chat_id,
                    chat,
                    room,
                    direct=True,
                    target=target,
                    quote=quote,
                    unknown_parent=unknown_parent,
                    stop_seq=stop_seq,
                    direct_seq=room.direct_seq,
                    pinned_mode=pinned_mode,
                    backfilled_quote=backfilled_quote,
                    corr_trace_id=corr_trace_id,
                    queued_at=queued_at,
                )
        finally:
            if queued_stage_id and self.bus is not None:
                self.bus.clear_stage(queued_stage_id)
            if self.bus is not None:
                self.bus.clear_pending_room(chat, pending_seq)
            room.active_direct -= 1
            if not room.active_direct:
                room.direct_idle.set()
                self._publish_batch_pending(chat, room)

    async def _wait_proactive(self, deadline: float) -> None:
        while (remaining := deadline - time.time()) > 0:
            await asyncio.sleep(remaining)

    async def _respond_proactive(
        self, chat: str, room: RoomState, generation: int, stop_seq: int, deadline: float
    ) -> None:
        task = asyncio.current_task()
        try:
            await self._wait_proactive(deadline)
            while True:
                async with room.lock:
                    if self._stopped or generation != room.generation or stop_seq != room.stop_seq:
                        return
                    if not room.active_direct and room.proactive_deadline <= deadline:
                        mode, trace_id = room.proactive_pinned_mode, room.proactive_trace_id
                        self._clear_batch_pending(chat, room)
                        batch = room.take_proactive_batch()
                        if not batch.count:
                            return
                        if task is not None:
                            room.proactive_cancellable.add(task)
                        await self._execute_turn(
                            "group", room.proactive_chat_id, chat, room,
                            direct=False, target=batch.target, quote=batch.quote, unknown_parent=None,
                            stop_seq=stop_seq, direct_seq=room.direct_seq, pinned_mode=mode,
                            corr_trace_id=trace_id, batch_info=batch,
                        )
                        return
                # A direct turn may still be in its short delay. Let it take the lock
                # and run the gates. A rejected mention leaves this timer intact.
                if room.active_direct:
                    await room.direct_idle.wait()
                else:
                    # A send advanced the watermark by less than the timer reuse tolerance.
                    deadline = room.proactive_deadline
                    await self._wait_proactive(deadline)
        except asyncio.CancelledError:
            pass
        finally:
            if task is not None:
                room.proactive_cancellable.discard(task)

    def _record_batch(
        self, chat: str, tracer: TurnTraceBuilder | None, batch: ProactiveBatch, interval: int,
        stamp: float, rows: list[BatchItem], *, skipped_reason: str = "", mode: str = "live",
    ) -> None:
        items, buffered, start = batch.items, batch.count, batch.start_ts
        direct = bool(tracer and tracer.trace.direct)
        count = buffered + int(direct)
        if direct:
            items = [*items, rows[-1]]
        summary = f"{'@ / 引用判断' if direct else '定时判断'} · 打包 {count} 条"
        mids = {mid for mid, _, _ in items}
        matched = sum(mid in mids for mid, _, _ in rows)
        # Old batch IDs may have been evicted. An unmatched row can then be history or a late arrival.
        exact = len(items) == count or matched == len(rows)
        preview = items[-20:]
        detail = {
            "trigger": "direct" if direct else "proactive",
            "count": count,
            "buffered_count": buffered,
            "context_count": len(rows),
            "context_batch_count": matched if exact else None,
            "interval_sec": interval,
            "window_sec": round(max(0.0, stamp - start), 2) if buffered else 0.0,
            "watermark_ts": None if skipped_reason else stamp,
            "watermark_reset": not skipped_reason,
            "mode": tracer.trace.mode if tracer else mode,
            "messages": [f"{sp}: {txt[:100]}" for _, sp, txt in preview],
            "message_ids": [mid for mid, _, _ in preview],
        }
        if skipped_reason:
            detail.update(skipped=True, reason=skipped_reason)
            summary += " · 已跳过"
        if tracer:
            tracer.record_batch(detail)
        self._safe_log_event(
            "batch", summary, chat_key=chat, message_id=rows[-1][0] if rows else batch.target or "",
            trace_id=tracer.trace_id if tracer else "", detail=detail,
        )

    def _resolve_speaker_name(self, chat: str, uid: str, raw_name: str = "") -> str:
        _ = chat
        if self.owner and uid == self.owner:
            return OWNER_SPEAKER
        nick = (raw_name or "").strip()[:16]
        if (
            not nick
            or nick in (BOT_SPEAKER, OWNER_SPEAKER)
            or nick.startswith((BOT_SPEAKER, OWNER_SPEAKER))
        ):
            return "群友" + uid[-4:]
        return nick

    def _receive_poke(self, ev: IncomingEvent) -> bool:
        """Validate authorization, advance per-room/per-user counter, and enqueue stacked poke reaction."""
        private = ev.chat_type == "private"
        chat = ev.chat_key
        uid = ev.sender_id
        cfg: dict[str, Any] | None = None
        if self.panel:
            if not private and self._epoch_ok():
                if self.panel.needs_room_write(chat, ev.chat_name or None):
                    def _safe_seen() -> None:
                        if self._epoch_ok():
                            self.panel.seen(chat, ev.chat_name or None)

                    self._track(asyncio.to_thread(_safe_seen), background=True)
            cfg = self.panel.snapshot(chat)

        if private:
            if not self._private_chat_allowed(uid, cfg):
                return False
        elif cfg is not None and not cfg.get("enabled"):
            return False

        poke_pol = (cfg or {}).get("poke_policy") or default_poke_policy_dict()
        if not poke_pol.get("enabled"):
            return False

        is_live = True if cfg is None else bool(cfg.get("live_reply", False))
        is_dry_run = (not is_live) and bool(cfg and cfg.get("dry_run_in_observe", False))
        speaker = self._resolve_speaker_name(chat, uid, ev.sender_name)
        now = time.time()

        if not is_live and not is_dry_run:
            self._safe_log_event(
                "skip",
                f"收到 {speaker} 戳一戳（全局保险已开启，保持静默）",
                chat_key=chat,
                chat_name=ev.chat_name,
                sender_id=uid,
                sender_name=speaker,
                message_id=ev.message_id,
                detail={"event_type": "poke", "reason": "observe_silent"},
            )
            return True

        room = self.rooms[chat]
        if now < room.mute_until:
            self._safe_log_event(
                "skip",
                f"收到 {speaker} 戳一戳（当前会话已静音）",
                chat_key=chat,
                chat_name=ev.chat_name,
                sender_id=uid,
                sender_name=speaker,
                message_id=ev.message_id,
                detail={"event_type": "poke", "reason": "room_muted"},
            )
            return True

        scope = str(poke_pol.get("scope") or "per_user")
        reset_sec = int(poke_pol.get("reset_sec", 300))
        overflow_mode = str(poke_pol.get("overflow_mode") or "clamp")
        steps = list(poke_pol.get("steps") or ())

        scope_k = poke_scope_key(scope, uid)
        count = record_poke_hit(room.poke_counters, scope_k, now=now, reset_sec=reset_sec)
        step_idx, step = resolve_poke_step(steps, count, overflow_mode)
        if step is None or not (step["preset_text"] or step["call_model"] or step["poke_back"]):
            self._safe_log_event(
                "skip",
                f"收到 {speaker} 戳一戳（第 {count} 次 · 当前档位静默）",
                chat_key=chat,
                chat_name=ev.chat_name,
                sender_id=uid,
                sender_name=speaker,
                message_id=ev.message_id,
                detail={"event_type": "poke", "count": count, "scope": scope, "step_index": step_idx, "reason": "step_silent"},
            )
            return True

        if len(room.poke_queue) >= MAX_POKE_QUEUE:
            self._safe_log_event(
                "skip",
                f"收到 {speaker} 戳一戳（第 {count} 次 · 队列已满上限 {MAX_POKE_QUEUE}）",
                chat_key=chat,
                chat_name=ev.chat_name,
                sender_id=uid,
                sender_name=speaker,
                message_id=ev.message_id,
                detail={"event_type": "poke", "count": count, "scope": scope, "reason": "poke_queue_full"},
            )
            return True

        room.arrival_seq += 1
        pinned_mode = "live" if is_live else "observe_dry_run"
        item = PokeQueueItem(
            event_id=ev.message_id,
            chat_type=ev.chat_type,
            chat_id=ev.chat_id,
            chat_key=chat,
            chat_name=ev.chat_name,
            sender_id=uid,
            speaker=speaker,
            count=count,
            step_index=step_idx,
            step=step,
            pinned_mode=pinned_mode,
            queued_at=now,
            arrival_seq=room.arrival_seq,
            stop_seq=room.stop_seq,
            trace_id=new_trace_id(),
            poke_policy_epoch=room.poke_policy_epoch,
            poke_live_epoch=room.poke_live_epoch,
        )
        room.poke_queue.append(item)
        self._safe_metric("received", chat)
        self._safe_log_event(
            "received",
            f"收到 {speaker} 戳一戳（第 {count} 次 · 队列第 {len(room.poke_queue)} 位）",
            chat_key=chat,
            chat_name=ev.chat_name,
            sender_id=uid,
            sender_name=speaker,
            message_id=ev.message_id,
            trace_id=item.trace_id,
            detail={
                "event_type": "poke",
                "count": count,
                "scope": scope,
                "step_index": step_idx,
                "queue_size": len(room.poke_queue),
                "actions": {
                    "poke_back": step["poke_back"],
                    "preset_text": bool(step["preset_text"]),
                    "call_model": step["call_model"],
                },
            },
        )
        self._ensure_poke_worker(chat, room)
        return True

    def _ensure_poke_worker(self, chat: str, room: RoomState) -> None:
        if not room.poke_queue or self._stopped or not self._epoch_ok():
            return
        cur = room.poke_worker_task
        if cur is not None and not cur.done():
            return
        task = self._track(self._run_poke_queue(chat, room))
        room.poke_worker_task = task

        def _on_worker_done(done_task: asyncio.Task[Any]) -> None:
            if room.poke_worker_task is done_task:
                room.poke_worker_task = None
            if room.poke_queue and not self._stopped and self._epoch_ok():
                self._ensure_poke_worker(chat, room)

        task.add_done_callback(_on_worker_done)

    async def _run_poke_queue(self, chat: str, room: RoomState) -> None:
        """Drain queued poke reactions for a chat strictly in FIFO order."""
        try:
            while True:
                if self._stopped or not self._epoch_ok() or not room.poke_queue:
                    break
                item = room.poke_queue.popleft()
                try:
                    await self._execute_poke_item(chat, room, item)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("[%s] poke reaction error: %s", chat, type(exc).__name__)
                    self._safe_log_event(
                        "error",
                        f"处理戳一戳反应失败（{type(exc).__name__}）",
                        chat_key=chat,
                        sender_id=item.sender_id,
                        sender_name=item.speaker,
                        message_id=item.event_id,
                        trace_id=item.trace_id,
                        detail={"event_type": "poke", "count": item.count, "error": type(exc).__name__},
                    )
        except asyncio.CancelledError:
            pass

    async def _execute_poke_item(self, chat: str, room: RoomState, item: PokeQueueItem) -> None:
        private = item.chat_type == "private"
        is_dry_run = item.pinned_mode == "observe_dry_run"
        cur_task = asyncio.current_task()

        def _poke_sync_ok() -> bool:
            if self._stopped or not self._epoch_ok():
                return False
            if room.latest_stop_arrival >= item.arrival_seq or time.time() < room.mute_until:
                return False
            if room.poke_policy_epoch != item.poke_policy_epoch:
                return False
            if not is_dry_run and room.poke_live_epoch != item.poke_live_epoch:
                return False
            return True

        async def _poke_ready() -> dict[str, Any] | None:
            if not _poke_sync_ok():
                return None
            if not self.panel:
                return {}
            snap = await asyncio.to_thread(self.panel.snapshot, chat)
            if not _poke_sync_ok():
                return None
            if private:
                if not self._private_chat_allowed(item.chat_id, snap):
                    return None
            elif not snap.get("enabled"):
                return None
            poke_pol = snap.get("poke_policy") or {}
            if not poke_pol.get("enabled"):
                return None
            if is_dry_run:
                if not snap.get("dry_run_in_observe") and not snap.get("live_reply"):
                    return None
            elif not snap.get("live_reply"):
                return None
            return snap

        snap = await _poke_ready()
        if snap is None:
            # Drop only this invalidated item; never wipe newer/other-mode items in room.poke_queue.
            return

        step = item.step
        is_bot_peer = item.sender_id in (snap.get("bot_peer_accounts") or ())
        trigger_text = f"[戳了戳{self.name}，第{item.count}次]"
        trigger_ts = int(item.queued_at)
        trigger_recorded = False

        async def _ensure_trigger_recorded() -> None:
            nonlocal trigger_recorded
            if trigger_recorded:
                return
            await asyncio.to_thread(
                self.store.add,
                item.event_id,
                chat,
                item.speaker,
                trigger_text,
                ts=trigger_ts,
                uid=item.sender_id,
            )
            trigger_recorded = True

        # 1. Optional poke-back action (isolated error handling; skip bot_peers to prevent infinite ping-pong)
        if step["poke_back"]:
            if is_bot_peer:
                self._safe_log_event(
                    "skip",
                    f"对方 {item.speaker} 在机器人防互刷名单中，已跳过戳回去",
                    chat_key=chat,
                    sender_id=item.sender_id,
                    sender_name=item.speaker,
                    message_id=item.event_id,
                    trace_id=item.trace_id,
                    detail={"event_type": "poke", "action": "poke_back", "reason": "bot_peer_poke_skip"},
                )
            elif is_dry_run:
                self._safe_log_event(
                    "observe",
                    f"观察试跑：计划戳回 {item.speaker}（第 {item.count} 次）",
                    chat_key=chat,
                    sender_id=item.sender_id,
                    sender_name=item.speaker,
                    message_id=item.event_id,
                    trace_id=item.trace_id,
                    detail={"event_type": "poke", "action": "poke_back", "count": item.count},
                )
            else:
                snap = await _poke_ready()
                if snap is None:
                    return
                try:
                    if cur_task is not None:
                        self.non_interruptible_sends.add(cur_task)
                    try:
                        poke_mid = await asyncio.wait_for(
                            self.send(
                                item.chat_type,
                                item.chat_id,
                                {"action": "poke", "user_id": item.sender_id},
                            ),
                            timeout=18.0,
                        )
                    finally:
                        if cur_task is not None:
                            self.non_interruptible_sends.discard(cur_task)
                    self._safe_log_event(
                        "sent",
                        f"已戳回 {item.speaker}（第 {item.count} 次）",
                        chat_key=chat,
                        sender_id=item.sender_id,
                        sender_name=item.speaker,
                        message_id=str(poke_mid or item.event_id),
                        trace_id=item.trace_id,
                        detail={"event_type": "poke", "action": "poke_back", "count": item.count, "target_user_id": item.sender_id},
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("[%s] poke_back failed: %s", chat, type(exc).__name__)
                    self._safe_log_event(
                        "error",
                        f"戳回 {item.speaker} 失败（{type(exc).__name__}）",
                        chat_key=chat,
                        sender_id=item.sender_id,
                        sender_name=item.speaker,
                        message_id=item.event_id,
                        trace_id=item.trace_id,
                        detail={"event_type": "poke", "action": "poke_back", "error": type(exc).__name__},
                    )

        # 2. Optional preset static message (operator-configured static text; unified rate/bot_peer/lock/bookkeeping)
        sent_preset_row: tuple[str, str, str] | None = None
        if step["preset_text"]:
            rendered = render_poke_preset(
                step["preset_text"],
                count=item.count,
                speaker=item.speaker,
                bot_name=self.name,
            )
            if rendered:
                if is_dry_run:
                    self._safe_log_event(
                        "observe",
                        f"观察试跑：计划发送被戳预定消息（第 {item.count} 次）：{rendered[:100]}",
                        chat_key=chat,
                        sender_id=item.sender_id,
                        sender_name=item.speaker,
                        message_id=item.event_id,
                        trace_id=item.trace_id,
                        detail={"event_type": "poke", "action": "preset_text", "count": item.count, "text": rendered},
                    )
                else:
                    try:
                        async with room.lock:
                            snap = await _poke_ready()
                            if snap is None:
                                return
                            now_send = time.time()
                            allow_preset = True
                            # Enforce ordinary hourly limits and bot_peer limits INSIDE room.lock!
                            if not private and self.panel:
                                policy = dict(snap.get("reply_policy") or default_reply_policy_dict())
                                ok_rate, rate_reason, rate_detail = await asyncio.to_thread(
                                    self._check_hourly_limits,
                                    chat,
                                    direct=True,
                                    private=False,
                                    policy=policy,
                                    now=now_send,
                                    planned_bubbles=1,
                                )
                                if not ok_rate:
                                    allow_preset = False
                                    self._safe_metric("skip_rate_limit", chat)
                                    self._safe_log_event(
                                        "skip",
                                        self._hourly_limit_message(rate_reason, rate_detail),
                                        chat_key=chat,
                                        sender_id=item.sender_id,
                                        sender_name=item.speaker,
                                        message_id=item.event_id,
                                        trace_id=item.trace_id,
                                        detail={"event_type": "poke", "action": "preset_text", "reason": rate_reason, **rate_detail},
                                    )
                            cur_is_bot_peer = item.sender_id in (snap.get("bot_peer_accounts") or ())
                            if allow_preset and cur_is_bot_peer and not private:
                                bp_limit = int(snap.get("bot_peer_hourly_limit", 3))
                                bp_cd = int(snap.get("bot_peer_cooldown_sec", 300))
                                bp_reason = ""
                                if bp_limit <= 0:
                                    bp_reason = "bot_peer_blocked"
                                elif hasattr(self.store, "bot_peer_usage"):
                                    bp_used, bp_last = await asyncio.to_thread(self.store.bot_peer_usage, chat, now_send)
                                    if bp_used >= bp_limit:
                                        bp_reason = "bot_peer_hourly_limit"
                                    elif bp_cd > 0 and bp_last > 0 and (now_send - bp_last) < bp_cd:
                                        bp_reason = "bot_peer_cooldown"
                                if bp_reason:
                                    allow_preset = False
                                    self._safe_metric("skip_rate_limit", chat)
                                    self._safe_log_event(
                                        "skip",
                                        f"对方 {item.speaker} 触发机器人防互刷限制，跳过被戳预定消息",
                                        chat_key=chat,
                                        sender_id=item.sender_id,
                                        sender_name=item.speaker,
                                        message_id=item.event_id,
                                        trace_id=item.trace_id,
                                        detail={"event_type": "poke", "action": "preset_text", "reason": bp_reason},
                                    )
                            if allow_preset:
                                # Record causal trigger FIRST, then re-verify gates immediately before send!
                                await _ensure_trigger_recorded()
                                snap = await _poke_ready()
                                if snap is None:
                                    return
                                cur_is_bot_peer = item.sender_id in (snap.get("bot_peer_accounts") or ())
                                if cur_is_bot_peer and not private and int(snap.get("bot_peer_hourly_limit", 3)) <= 0:
                                    return
                                if cur_task is not None:
                                    self.non_interruptible_sends.add(cur_task)
                                try:
                                    sent_mid = await asyncio.wait_for(
                                        self.send(
                                            item.chat_type,
                                            item.chat_id,
                                            {"action": "reply", "bubbles": [rendered], "source": "poke_preset"},
                                            rendered,
                                            0,
                                        ),
                                        timeout=18.0,
                                    )
                                    sent_ts = time.time()
                                    room.last_sent = sent_ts
                                    mid_str = str(sent_mid or f"poke_preset:{item.event_id}")
                                    if hasattr(self.store, "record_sent_bubble"):
                                        await asyncio.to_thread(
                                            self.store.record_sent_bubble,
                                            chat=chat,
                                            mid=mid_str,
                                            text=rendered,
                                            proactive=False,
                                            mark_target=item.event_id,
                                            ts=int(sent_ts),
                                        )
                                    else:
                                        await asyncio.to_thread(
                                            self.store.add,
                                            mid_str,
                                            chat,
                                            BOT_SPEAKER,
                                            rendered,
                                            ts=int(sent_ts),
                                        )
                                        if hasattr(self.store, "mark_answered"):
                                            await asyncio.to_thread(self.store.mark_answered, chat, item.event_id)
                                    if not private:
                                        self._record_rate_event(chat, "bubble", ts=sent_ts)
                                        self._record_rate_event(chat, "direct_turn", ts=sent_ts)
                                        if cur_is_bot_peer:
                                            self._record_rate_event(chat, "bot_peer_reply", ts=sent_ts)
                                    sent_preset_row = (mid_str, BOT_SPEAKER, rendered)
                                    self._safe_log_event(
                                        "sent",
                                        f"已发送被戳预定消息（第 {item.count} 次）：{rendered[:100]}",
                                        chat_key=chat,
                                        sender_id=item.sender_id,
                                        sender_name=item.speaker,
                                        message_id=mid_str,
                                        trace_id=item.trace_id,
                                        detail={"event_type": "poke", "action": "preset_text", "count": item.count, "text": rendered},
                                    )
                                finally:
                                    if cur_task is not None:
                                        self.non_interruptible_sends.discard(cur_task)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.warning("[%s] poke preset_text failed: %s", chat, type(exc).__name__)
                        self._safe_log_event(
                            "error",
                            f"发送被戳预定消息失败（{type(exc).__name__}）",
                            chat_key=chat,
                            sender_id=item.sender_id,
                            sender_name=item.speaker,
                            message_id=item.event_id,
                            trace_id=item.trace_id,
                            detail={"event_type": "poke", "action": "preset_text", "error": type(exc).__name__},
                        )

        # 3. Optional model reply (reuses full CharacterEngine / DirectAISelector pipeline + safety boundaries!)
        if step["call_model"]:
            snap = await _poke_ready()
            if snap is None:
                return
            await _ensure_trigger_recorded()
            room.active_direct += 1
            room.direct_idle.clear()
            try:
                async with room.lock:
                    if not _poke_sync_ok():
                        return
                    await self._execute_turn(
                        item.chat_type,
                        item.chat_id,
                        chat,
                        room,
                        direct=True,
                        target=item.event_id,
                        quote=None,
                        unknown_parent=None,
                        stop_seq=room.stop_seq,
                        direct_seq=room.direct_seq,
                        pinned_mode=item.pinned_mode,
                        corr_trace_id=item.trace_id,
                        skip_direct_prob=True,
                        allow_quote=False,
                        require_poke_enabled=True,
                        poke_epochs=(item.poke_policy_epoch, item.poke_live_epoch, item.arrival_seq),
                        extra_context_rows=(sent_preset_row,) if sent_preset_row else (),
                        allow_already_answered=bool(sent_preset_row),
                        turn_already_counted=bool(sent_preset_row),
                    )
            finally:
                room.active_direct -= 1
                if not room.active_direct:
                    room.direct_idle.set()
                    self._publish_batch_pending(chat, room)

    async def _execute_turn(
        self,
        chat_type: str,
        chat_id: str,
        chat: str,
        room: RoomState,
        *,
        direct: bool,
        target: str | None,
        quote: Quote,
        unknown_parent: str | None,
        stop_seq: int,
        direct_seq: int,
        batch_info: ProactiveBatch | None = None,
        pinned_mode: str = "live",
        backfilled_quote: bool = False,
        corr_trace_id: str = "",
        queued_at: tuple[float, float] | None = None,
        skip_direct_prob: bool = False,
        allow_quote: bool = True,
        require_poke_enabled: bool = False,
        poke_epochs: tuple[int, int, int] | None = None,
        extra_context_rows: tuple[tuple[str, str, str], ...] = (),
        allow_already_answered: bool = False,
        turn_already_counted: bool = False,
    ) -> None:
        private = chat_type == "private"
        is_dry_run = pinned_mode == "observe_dry_run"
        cur_task = asyncio.current_task()
        reserved_texts: set[str] = set()
        reserved_stickers: set[str] = set()
        tracer: TurnTraceBuilder | None = None
        trace_closed = False
        planned_bubbles: list[str] = []
        sent_bubbles: list[str] = []
        sent_mids: list[str] = []

        def _close_trace(
            outcome: str,
            *,
            reason: str = "",
            sticker_id: str = "",
            planned: list[str] | None = None,
            bubbles: list[str] | None = None,
            partial: bool = False,
            error: str = "",
        ) -> None:
            nonlocal trace_closed
            if tracer is None or trace_closed:
                return
            trace_closed = True
            room.active_trace_id = ""
            actual_sent = bubbles if bubbles is not None else sent_bubbles
            actual_planned = planned if planned is not None else planned_bubbles
            tracer.finalize(
                outcome=outcome,
                planned_bubbles=actual_planned,
                sent_bubbles=actual_sent,
                sent_mids=sent_mids,
                sticker_id=sticker_id,
                partial_delivery=partial,
                reason=reason,
                error=error,
            )
            self._safe_save_trace(tracer)
            self._safe_metric("turn_latency_ms", chat, float(tracer.trace.elapsed_ms))
            # One feed entry per delivered turn, including interruptions between bubbles.
            if actual_sent and not is_dry_run:
                status = "已部分发送" if partial else "已发送"
                self._safe_log_event(
                    "sent",
                    f"{status}（{'直连' if direct else '主动'} · {len(actual_sent)} 条）：{' / '.join(actual_sent)[:120]}",
                    chat_key=chat,
                    trace_id=tracer.trace_id,
                    detail={
                        "direct": direct,
                        "partial": partial,
                        "bubbles": list(actual_sent),
                        "message_ids": list(sent_mids),
                    },
                )

        def _sync_ok(t: float) -> bool:
            if self._stopped or not self._epoch_ok():
                return False
            if t < room.mute_until:
                return False
            if poke_epochs is not None:
                p_pol_ep, p_live_ep, p_arr = poke_epochs
                if room.latest_stop_arrival >= p_arr:
                    return False
                if room.poke_policy_epoch != p_pol_ep:
                    return False
                if not is_dry_run and room.poke_live_epoch != p_live_ep:
                    return False
            elif room.stop_seq != stop_seq:
                return False
            # Only proactive turns yield to newer direct/@ mentions; concurrent @ mentions queue and both reply.
            if not direct and (room.direct_seq != direct_seq or room.active_direct):
                return False
            return True

        async def ready(
            now: float,
            *,
            continuing: bool = False,
            action: dict[str, Any] | None = None,
        ) -> dict[str, Any] | None:
            if not _sync_ok(now):
                return None
            snap: dict[str, Any] | None = None
            if self.panel:
                snap = await asyncio.to_thread(self.panel.snapshot, chat)
                if private:
                    if not self._private_chat_allowed(chat_id, snap):
                        return None
                elif not snap.get("enabled"):
                    return None
                if require_poke_enabled and not (snap.get("poke_policy") or {}).get("enabled"):
                    return None
                if is_dry_run:
                    # Observe dry-run must NEVER escalate to live send even if live_reply was toggled mid-turn
                    if not snap.get("dry_run_in_observe", False) and not snap.get("live_reply", False):
                        return None
                else:
                    if not snap.get("live_reply", False):
                        return None
                if not direct and not continuing and snap.get("proactive_interval", 180) <= 0:
                    return None
                if action:
                    if action.get("source") == "ai_direct" and snap.get("reply_mode") != "ai":
                        return None
                    check_stk_ids: list[str] = []
                    if action.get("action") == "sticker" and action.get("id"):
                        check_stk_ids.append(str(action["id"]))
                    for it in action.get("items") or ():
                        if isinstance(it, dict) and it.get("type") == "sticker" and it.get("id"):
                            check_stk_ids.append(str(it["id"]))
                    if check_stk_ids:
                        labels_now = snap.get("labels", {})
                        if not snap.get("stickers_enabled") or any(
                            sid not in labels_now for sid in check_stk_ids
                        ):
                            return None
                        if hasattr(self.send, "stickers"):
                            self.send.stickers = dict(snap.get("keys") or {})
                if not _sync_ok(time.time()):
                    return None
            return snap or {}

        try:
            now = time.time()
            gw_pool = getattr(getattr(self.engine, "gateway", None), "acp_pool", None)
            turn_tool_epoch = gw_pool.tool_epoch(self.bot_id) if gw_pool is not None else None
            config = await ready(now)
            if config is None:
                return
            if not self.panel:
                config = None
            interval = config.get("proactive_interval", 180) if config else 180
            effective_interval = interval

            def skip_timer_batch(reason: str) -> None:
                # The timer already consumed its buffer. A rejected direct turn leaves it intact.
                if not direct and batch_info is not None:
                    self._record_batch(
                        chat, tracer, batch_info, effective_interval, now, [],
                        skipped_reason=reason, mode=pinned_mode,
                    )

            if target and not allow_already_answered and await asyncio.to_thread(self.store.answered, chat, target):
                skip_timer_batch("already_answered")
                return
            quiet_hours = config.get("quiet_hours") if config else None
            policy = (
                dict(config.get("reply_policy") or default_reply_policy_dict())
                if config
                else default_reply_policy_dict()
            )
            if config and hasattr(self.send, "stickers") and not is_dry_run:
                self.send.stickers = dict(config.get("keys") or {})

            policy_trace: dict[str, Any] = {
                "bubble_range": list(policy.get("bubble_range") or [2, 5]),
                "bubble_delay_range": list(policy.get("bubble_delay_range") or DEFAULT_BUBBLE_DELAY_RANGE),
            }
            if private:
                policy_trace.update(direct_reply_prob=1.0, rate_limit_exempt=True, private_chat=True)
            else:
                policy_trace.update(
                    direct_reply_prob=float(policy.get("direct_reply_prob", 1.0)),
                    hourly_direct_exempt=bool(policy.get("hourly_direct_exempt", False)),
                )

            # 1. Group direct/@ probabilistic reply gate
            if direct and not private and not skip_direct_prob:
                direct_prob = float(policy.get("direct_reply_prob", 1.0))
                if direct_prob < 1.0:
                    roll = self.rng.random()
                    policy_trace["direct_prob_roll"] = round(roll, 4)
                    if roll >= direct_prob:
                        pct = int(round(direct_prob * 100))
                        self._safe_metric("skip_direct_prob", chat)
                        rows_preview = await asyncio.to_thread(
                            self.store.recent, chat, target, group=True, limit=1
                        )
                        trig_sp = rows_preview[-1][1] if rows_preview else ""
                        trig_txt = rows_preview[-1][2] if rows_preview else ""
                        trig_mid = rows_preview[-1][0] if rows_preview else str(target or "")
                        tracer = TurnTraceBuilder(
                            trace_id=corr_trace_id,
                            bot_id=self.bot_id,
                            platform=self.platform,
                            chat_key=chat,
                            chat_name=self._chat_display_name(chat),
                            mode=pinned_mode,
                            direct=True,
                            trigger_mid=trig_mid,
                            trigger_speaker=trig_sp,
                            trigger_text=trig_txt,
                            bus=self.bus,
                            queued_at=queued_at,
                        )
                        tracer.record_policy({**policy_trace, "decision": "direct_prob_skip"})
                        _close_trace("skipped", reason="direct_prob_skip")
                        self._safe_log_event(
                            "skip",
                            f"被 @ 按概率略过（当前回复率 {pct}%）",
                            chat_key=chat,
                            trace_id=tracer.trace_id,
                            detail={"reason": "direct_prob_skip", "direct_reply_prob": direct_prob, "roll": round(roll, 4)},
                        )
                        return

            async def _maybe_send_rate_limit_notice(
                reason_code: str,
                *,
                for_bot_peer: bool = False,
            ) -> bool:
                """Send optional operator-configured rate-limit notice on direct @ mentions with 60s anti-spam cooldown."""
                if not direct or private or is_dry_run or self._stopped:
                    return False
                notice = str(policy.get("rate_limit_notice") or "").strip()
                if not notice:
                    return False
                now_n = time.time()
                # Anti-spam & anti-loop guard: at most 1 notice per 60s in a group (never ping-pong notices!).
                if room.last_rate_notice_ts > 0 and (now_n - room.last_rate_notice_ts) < 60.0:
                    return False
                if for_bot_peer and reason_code == "bot_peer_blocked":
                    return False
                # Never send a rate-limit notice to a blocked bot_peer (hourly_limit=0 means zero replies).
                if not for_bot_peer and config and target and hasattr(self.store, "message_uid"):
                    bp_accts = config.get("bot_peer_accounts") or ()
                    if bp_accts and int(config.get("bot_peer_hourly_limit", 3)) <= 0:
                        sender_uid_n = await asyncio.to_thread(self.store.message_uid, chat, str(target))
                        if sender_uid_n and str(sender_uid_n) in bp_accts:
                            return False
                # Quota checks and trace collection can overlap a global mute or a room edit.
                current = await ready(time.time())
                if current is None or (current.get("reply_policy") or {}).get("rate_limit_notice") != notice:
                    return False
                room.last_rate_notice_ts = time.time()
                try:
                    sent_mid = await self.send(
                        chat_type,
                        chat_id,
                        {"action": "reply", "bubbles": [notice], "source": "system_notice"},
                        notice,
                        0,
                    )
                    if target and hasattr(self.store, "mark_answered"):
                        await asyncio.to_thread(self.store.mark_answered, chat, str(target))
                    self._safe_log_event(
                        "sent",
                        f"已回复自定义限流提示：{notice[:100]}",
                        chat_key=chat,
                        trace_id=tracer.trace_id if tracer else "",
                        detail={"reason": reason_code, "rate_limit_notice": notice, "message_id": str(sent_mid or "")},
                    )
                    return True
                except Exception as exc:
                    log.debug("rate_limit_notice send failed: %s", type(exc).__name__)
                    return False

            # 2. Pre-LLM hourly rate-limit check
            if not private and self.panel:
                ok_rate, rate_reason, rate_detail = await asyncio.to_thread(
                    self._check_hourly_limits,
                    chat,
                    direct=direct,
                    private=private,
                    policy=policy,
                    now=now,
                    planned_bubbles=1,
                    **({"continuing": True} if turn_already_counted else {}),
                )
                policy_trace["hourly_usage"] = rate_detail
                if not ok_rate:
                    self._safe_metric("skip_rate_limit", chat)
                    msg = self._hourly_limit_message(rate_reason, rate_detail)
                    if direct or is_dry_run:
                        rows_preview = await asyncio.to_thread(
                            self.store.recent, chat, target, group=True, limit=1
                        )
                        trig_sp = rows_preview[-1][1] if rows_preview else ""
                        trig_txt = rows_preview[-1][2] if rows_preview else ""
                        trig_mid = rows_preview[-1][0] if rows_preview else str(target or "")
                        tracer = TurnTraceBuilder(
                            trace_id=corr_trace_id,
                            bot_id=self.bot_id,
                            platform=self.platform,
                            chat_key=chat,
                            chat_name=self._chat_display_name(chat),
                            mode=pinned_mode,
                            direct=direct,
                            trigger_mid=trig_mid,
                            trigger_speaker=trig_sp,
                            trigger_text=trig_txt,
                            bus=self.bus,
                            queued_at=queued_at,
                        )
                        tracer.record_policy({**policy_trace, "decision": rate_reason})
                    skip_timer_batch(rate_reason)
                    if tracer:
                        _close_trace("skipped", reason=rate_reason)
                    self._safe_log_event(
                        "skip",
                        msg,
                        chat_key=chat,
                        trace_id=tracer.trace_id if tracer else "",
                        detail={"reason": rate_reason, **rate_detail},
                    )
                    await _maybe_send_rate_limit_notice(rate_reason)
                    return

            # 2.5. Bot-peer anti-loop rate-limit (applies to BOTH direct @ and proactive turns; never exempt!)
            is_bot_peer_turn = False
            if not private and config and config.get("bot_peer_accounts"):
                bp_accounts = config.get("bot_peer_accounts") or ()
                trig_uid_early = ""
                if target and hasattr(self.store, "message_uid"):
                    trig_uid_early = await asyncio.to_thread(self.store.message_uid, chat, str(target))
                if not trig_uid_early:
                    rows_chk = await asyncio.to_thread(self.store.recent, chat, target, group=True, limit=1)
                    if rows_chk and hasattr(self.store, "message_uid"):
                        trig_uid_early = await asyncio.to_thread(self.store.message_uid, chat, rows_chk[-1][0])
                if trig_uid_early and str(trig_uid_early) in bp_accounts:
                    is_bot_peer_turn = True
                    bp_limit = int(config.get("bot_peer_hourly_limit", 3))
                    bp_cd = int(config.get("bot_peer_cooldown_sec", 300))
                    bp_reason = ""
                    bp_msg = ""
                    bp_detail: dict[str, Any] = {
                        "peer_uid": str(trig_uid_early),
                        "hourly_limit": bp_limit,
                        "cooldown_sec": bp_cd,
                    }
                    if bp_limit <= 0:
                        bp_reason = "bot_peer_blocked"
                        bp_msg = f"触发者 {trig_uid_early} 为已标注机器人账号，已禁止回复"
                    elif hasattr(self.store, "bot_peer_usage"):
                        bp_used, bp_last = await asyncio.to_thread(self.store.bot_peer_usage, chat, now)
                        bp_detail["hourly_used"] = bp_used
                        if bp_used >= bp_limit:
                            bp_reason = "bot_peer_hourly_limit"
                            bp_msg = f"本群近 1 小时回复机器人账号已达上限（{bp_used}/{bp_limit}）"
                        elif bp_cd > 0 and bp_last > 0 and (now - bp_last) < bp_cd:
                            rem_s = max(1, int(bp_cd - (now - bp_last)))
                            bp_detail["remaining_sec"] = rem_s
                            bp_reason = "bot_peer_cooldown"
                            bp_msg = f"机器人防互刷冷却中（还剩 {rem_s} 秒）"
                    if bp_reason:
                        self._safe_metric("skip_rate_limit", chat)
                        if direct or is_dry_run:
                            rows_preview = await asyncio.to_thread(
                                self.store.recent, chat, target, group=True, limit=1
                            )
                            trig_sp = rows_preview[-1][1] if rows_preview else ""
                            trig_txt = rows_preview[-1][2] if rows_preview else ""
                            trig_mid = rows_preview[-1][0] if rows_preview else str(target or "")
                            tracer = TurnTraceBuilder(
                                trace_id=corr_trace_id,
                                bot_id=self.bot_id,
                                platform=self.platform,
                                chat_key=chat,
                                chat_name=self._chat_display_name(chat),
                                mode=pinned_mode,
                                direct=direct,
                                trigger_mid=trig_mid,
                                trigger_uid=str(trig_uid_early),
                                trigger_speaker=trig_sp,
                                trigger_text=trig_txt,
                                bus=self.bus,
                                queued_at=queued_at,
                            )
                            tracer.record_policy({**policy_trace, "decision": bp_reason, "bot_peer": bp_detail})
                        skip_timer_batch(bp_reason)
                        if tracer:
                            _close_trace("skipped", reason=bp_reason)
                        self._safe_log_event(
                            "skip",
                            bp_msg,
                            chat_key=chat,
                            trace_id=tracer.trace_id if tracer else "",
                            detail={"reason": bp_reason, **bp_detail},
                        )
                        await _maybe_send_rate_limit_notice(bp_reason, for_bot_peer=True)
                        return

            options: set[str] | None = None
            if not direct:
                if not room.has_space(now):
                    skip_timer_batch("proactive_burst_limit")
                    return
                # 3. Dynamic mention-to-proactive suppression
                suppression = await asyncio.to_thread(self._suppression, chat, config or {}, now)
                policy_trace["mention_suppression"] = suppression
                effective_interval = suppression["effective_interval"]

                if not await asyncio.to_thread(
                    self.store.can_interject, chat, now, False, effective_interval, quiet_hours
                ):
                    if suppression["active"] and await asyncio.to_thread(
                        self.store.can_interject, chat, now, False, interval, quiet_hours
                    ):
                        skip_timer_batch("mention_suppress_interval")
                        self._safe_metric("skip_mention_suppress", chat)
                        self._safe_log_event(
                            "skip",
                            f"高频被 @ 动态抑频（近 {suppression['window_min']} 分钟被 @ {suppression['mentions']} 次，主动间隔 ×{suppression['multiplier']}）",
                            chat_key=chat,
                            detail={"reason": "mention_suppress_interval", **suppression},
                        )
                    else:
                        active = in_active_hours(datetime.fromtimestamp(now, TZ).hour, quiet_hours)
                        skip_timer_batch("proactive_cooldown" if active else "entered_quiet_hours")
                    return

                if suppression["active"] and suppression["proactive_pass_prob"] < 1.0:
                    pro_roll = self.rng.random()
                    policy_trace["proactive_suppress_roll"] = round(pro_roll, 4)
                    if pro_roll >= suppression["proactive_pass_prob"]:
                        skip_timer_batch("mention_suppress_prob")
                        self._safe_metric("skip_mention_suppress", chat)
                        self._safe_log_event(
                            "skip",
                            f"高频被 @ 动态抑频（近 {suppression['window_min']} 分钟被 @ {suppression['mentions']} 次，主动通过率 {int(round(suppression['proactive_pass_prob'] * 100))}%）",
                            chat_key=chat,
                            detail={"reason": "mention_suppress_prob", "roll": round(pro_roll, 4), **suppression},
                        )
                        return
                options = {"reply"}

            if not private:
                if direct:
                    suppression = await asyncio.to_thread(self._suppression, chat, config or {}, time.time())
                    effective_interval = suppression["effective_interval"]
                if await ready(time.time()) is None:
                    return
                if direct:
                    self._clear_batch_pending(chat, room)
                    batch_info = room.take_proactive_batch()
                    room.generation += 1
                    room.direct_seq += 1
                    room.cancel_running_proactive()
                watermark = time.time()
                await self._advance_watermark(chat, room, watermark, is_dry_run)

            if unknown_parent and quote is None:
                info = await self._resolve_unknown_parent(chat, unknown_parent, private=private)
                if info:
                    quote = (target or "", (info["mid"], info["speaker"], info["text"]))
                    backfilled_quote = True
                if await ready(time.time()) is None:
                    return

            buffered = batch_info.count if batch_info else 0
            limit = max(CONTEXT_LIMIT, min(buffered + 4, 30))
            rows = await asyncio.to_thread(self.store.recent, chat, target, group=not private, limit=limit)
            if not rows or (target and rows[-1][0] != str(target)):
                return
            if direct and batch_info and buffered:
                # recent() stops at the @. Include ordinary messages accepted during its
                # delay or gate checks, keeping the direct trigger last for the selector.
                recent_batch = batch_info.items[-(limit - 1):]
                seen = {row[0] for row in rows}
                if any(mid not in seen for mid, _, _ in recent_batch):
                    packed = {row[0] for row in recent_batch}
                    background = [row for row in rows[:-1] if row[0] not in packed]
                    ordinary = [row for row in recent_batch if not LINK_RE.search(row[2])]
                    rows = [*background, *ordinary, rows[-1]][-limit:]
            quoted_message = (quote[1][1], quote[1][2]) if quote else None
            quoted_context: list[tuple[str, str, str]] = []
            if quote and quote[1][0] and hasattr(self.store, "context_around"):
                recent_mids = {m for m, _, _ in rows}
                if str(quote[1][0]) not in recent_mids:
                    quoted_context = await asyncio.to_thread(
                        self.store.context_around,
                        chat,
                        str(quote[1][0]),
                        before=4,
                        after=2,
                        group=not private,
                    )
            trigger_row = rows[-1]
            timing = await asyncio.to_thread(self.store.timing, chat, rows)
            trig_uid = (
                await asyncio.to_thread(self.store.message_uid, chat, trigger_row[0])
                if hasattr(self.store, "message_uid")
                else ""
            )
            if extra_context_rows:
                seen_mids = {r[0] for r in rows}
                extra = [r for r in extra_context_rows if r[0] not in seen_mids]
                if extra:
                    rows = [*rows, *extra]

            # Start end-to-end DecisionTrace once context is anchored!
            turn_reply_mode = "ai" if (config or {}).get("reply_mode") == "ai" else "corpus"
            tracer = TurnTraceBuilder(
                trace_id=corr_trace_id,
                bot_id=self.bot_id,
                platform=self.platform,
                chat_key=chat,
                chat_name=self._chat_display_name(chat),
                mode=pinned_mode,
                direct=direct,
                trigger_mid=trigger_row[0],
                trigger_uid=trig_uid,
                trigger_speaker=trigger_row[1],
                trigger_text=trigger_row[2],
                bus=self.bus,
                queued_at=queued_at,
                reply_mode=turn_reply_mode,
            )
            tracer.record_policy(policy_trace)
            room.active_trace_id = tracer.trace_id
            if not private and batch_info is not None:
                self._record_batch(chat, tracer, batch_info, effective_interval, watermark, rows)

            with bind_log_context(bot_id=self.bot_id, chat_key=chat, trace_id=tracer.trace_id):
                link_request = (
                    not private
                    and direct
                    and (
                        LINK_RE.search(rows[-1][2])
                        or LINK_TOPIC_RE.search(rows[-1][2])
                        or (quote and LINK_RE.search(quote[1][2]))
                    )
                )
                visual: str | None = None
                turn_images: list[tuple[str, bytes]] = []
                vision_ms = 0
                use_separate_vision = bool(self.vision and getattr(self.engine, "vision", ""))
                use_inline_vision = bool(
                    self.vision
                    and not use_separate_vision
                    and hasattr(self.engine, "inline_vision_enabled")
                    and self.engine.inline_vision_enabled((config or {}).get("chat_model_override"))
                    and hasattr(self.vision, "fetch_images")
                )
                if (use_separate_vision or use_inline_vision) and not link_request:
                    quote_id = quote[1][0] if quote else unknown_parent
                    ref = await asyncio.to_thread(
                        self.store.media_for, chat, target, quote_id, rows[-1][2]
                    )
                    if not ref and unknown_parent and direct and not re.search(
                        r"发.{0,5}表情包", rows[-1][2]
                    ):
                        ref = (unknown_parent, [])
                    if ref:
                        image_mid, files = ref
                        t_vis = time.monotonic()
                        if use_separate_vision:
                            tracer.mark_stage("vision", model=getattr(self.engine, "vision", ""))
                            try:
                                visual = await self.vision.describe(
                                    chat, image_mid, files, lambda: _sync_ok(time.time())
                                )
                            except TimeoutError:
                                log.warning("vision timeout")
                            vision_ms = int((time.monotonic() - t_vis) * 1000)
                            if await ready(time.time()) is None:
                                _close_trace("preempted", reason="preempted_after_vision")
                                return
                            if not visual and not direct and image_mid == target:
                                _close_trace("skipped", reason="media_unavailable")
                                return
                        else:
                            try:
                                blobs = await self.vision.fetch_images(
                                    chat, image_mid, files, lambda: _sync_ok(time.time()), limit=2
                                )
                                turn_images = [
                                    (f"turn_image_{idx}.jpg", blob)
                                    for idx, blob in enumerate(blobs, 1)
                                ]
                            except TimeoutError:
                                log.warning("inline image fetch timeout")
                            vision_ms = int((time.monotonic() - t_vis) * 1000)
                            if await ready(time.time()) is None:
                                _close_trace("preempted", reason="preempted_after_vision")
                                return
                            if not turn_images and not direct and image_mid == target:
                                _close_trace("skipped", reason="media_unavailable")
                                return

                tracer.record_context(
                    window_count=len(rows),
                    quoted_message=quoted_message,
                    backfilled_quote=backfilled_quote,
                    visual_tags=visual or (f"[inline:{len(turn_images)}]" if turn_images else None),
                    vision_ms=vision_ms,
                )

                async with self._reserve_lock:
                    cur_pending_texts = set(self.pending_replies.get(chat) or ())
                    cur_pending_stickers = set(self.pending_stickers.get(chat) or ())

                # Observe dry-run must never execute real Harness tools or touch live ACP persistent sessions.
                turn_config = dict(config or {})
                turn_config["_sandbox"] = False
                if turn_tool_epoch is not None:
                    turn_config["_tool_epoch"] = turn_tool_epoch

                def _turn_tool_auth_ok(snap_now: dict[str, Any] | None) -> bool:
                    if not _sync_ok(time.time()):
                        return False
                    if snap_now is None:
                        return True
                    if not snap_now.get("live_reply"):
                        return False
                    if private:
                        return self._private_chat_allowed(chat_id, snap_now)
                    return bool(snap_now.get("enabled"))

                turn_config["_tool_auth_check"] = _turn_tool_auth_ok
                if is_dry_run:
                    turn_config["allow_harness_tools"] = False
                    turn_config["harness_workspace"] = ""
                    turn_config["_dry_run"] = True

                prepared = await self.coordinator.prepare_full_corpus(
                    panel=self.panel,
                    rows=rows,
                    bot_name=str(getattr(self.engine, "name", self.name) or self.name),
                    config=turn_config,
                    chat=chat,
                    quoted_message=quoted_message,
                    pending_texts=cur_pending_texts,
                    pending_stickers=cur_pending_stickers,
                    exclude_current=True,
                    tracer=tracer,
                )
                if await ready(time.time()) is None:
                    _close_trace("preempted", reason="preempted_after_prepare")
                    return

                action, _draft, critic_rep = await self.coordinator.run_prepared_selection(
                    prepared=prepared,
                    panel=self.panel,
                    engine=self.engine,
                    rows=rows,
                    direct=direct,
                    bot_id=self.bot_id,
                    chat_key=chat,
                    private=private,
                    config=turn_config,
                    options=options,
                    timing=timing,
                    quoted_message=quoted_message,
                    quoted_context=quoted_context,
                    visual=visual,
                    turn_images=turn_images,
                    tracer=tracer,
                )

                if critic_rep.verdict == "revise":
                    self._safe_metric("critic_revise", chat)
                elif critic_rep.verdict == "reject":
                    self._safe_metric("critic_reject", chat)

                if await ready(time.time(), action=action) is None:
                    _close_trace("preempted", reason="policy_or_sequence_revoked_before_send")
                    return

                if action["action"] == "silent":
                    self._safe_metric("silent", chat)
                    if critic_rep.verdict == "reject":
                        silent_reason = "critic_reject"
                    elif action.get("via") == "unavailable" or bool(_draft.error):
                        silent_reason = "select_unavailable"
                    else:
                        silent_reason = "model_silent"
                    _close_trace(
                        "silent",
                        reason=silent_reason,
                        error=_draft.error,
                    )
                    silent_detail: dict[str, Any] = {
                        "via": action.get("via", ""),
                        "tier": _draft.tier,
                        "critic": critic_rep.verdict,
                        "reason": silent_reason,
                    }
                    if _draft.model:
                        silent_detail["model"] = _draft.model
                    if _draft.error:
                        silent_detail["error"] = _draft.error
                    if _draft.error_detail:
                        silent_detail["error_detail"] = dict(_draft.error_detail)
                    self._safe_log_event(
                        "silent",
                        f"本轮保持静默（{rows[-1][1]}: {rows[-1][2][:40]}）",
                        chat_key=chat,
                        trace_id=tracer.trace_id,
                        detail=silent_detail,
                    )
                    return

                # Observe Dry-Run mode: NEVER send, NEVER mutate history/answered/cooldown/quota!
                if is_dry_run:
                    dry_bubbles = list(action.get("bubbles") or [])
                    stk_id = str(action.get("id") or action.get("sticker_id") or "")
                    self._safe_metric("dry_run", chat)
                    _close_trace(
                        "dry_run",
                        reason="observe_dry_run",
                        sticker_id=stk_id,
                        planned=dry_bubbles,
                        bubbles=[],
                    )
                    preview_parts = list(dry_bubbles)
                    if stk_id:
                        preview_parts.append(sticker_text(stk_id, (config or {}).get("labels") or {}))
                    preview = " / ".join(preview_parts)
                    self._safe_log_event(
                        "observe",
                        f"[观察试跑未实发] {preview[:120]}",
                        chat_key=chat,
                        trace_id=tracer.trace_id,
                        detail={"planned_bubbles": dry_bubbles, "sticker_id": stk_id},
                    )
                    return

                if target and not allow_already_answered and await asyncio.to_thread(self.store.answered, chat, target):
                    _close_trace("skipped", reason="already_answered")
                    return

                br = policy.get("bubble_range") or [2, 5]
                max_b = max(1, int(br[1])) if len(br) == 2 else 5
                send_items = _normalize_outbound_items(action, max_text=max_b)
                if not send_items:
                    _close_trace("skipped", reason="empty_outbound_items")
                    return

                relaxed_avoid = bool((action.get("meta") or {}).get("relaxed_avoid"))
                backup_candidates = list((action.get("meta") or {}).get("backup_candidates") or ())
                turn_is_ai_action = (
                    (config or {}).get("reply_mode") == "ai"
                    and action.get("source") == "ai_direct"
                    and is_trusted_ai_draft(_draft)
                )
                is_ai_action = turn_is_ai_action

                if self.panel:
                    # Atomic pre-send re-check & reservation under _reserve_lock (派经 d.2, f.1, h.1).
                    async with self._reserve_lock:
                        candidate_choices: list[list[dict[str, Any]]] = [send_items]
                        for b_cand in backup_candidates:
                            if isinstance(b_cand, dict) and b_cand.get("items"):
                                norm_b = _normalize_outbound_items({"items": b_cand["items"]}, max_text=max_b)
                                if norm_b:
                                    candidate_choices.append(norm_b)

                        chosen_items: list[dict[str, Any]] | None = None
                        block_reason = ""
                        fresh_snap = await asyncio.to_thread(self.panel.snapshot, chat)
                        fresh_stk_on = bool(fresh_snap.get("stickers_enabled"))
                        fresh_labels = dict(fresh_snap.get("labels") or {})
                        if turn_is_ai_action and fresh_snap.get("reply_mode") != "ai":
                            # Never downgrade an AI-generated turn into a corpus turn if mode switched mid-flight.
                            _close_trace("preempted", reason="reply_mode_switched_to_corpus")
                            return
                        fresh_ai_action = turn_is_ai_action
                        is_ai_action = fresh_ai_action
                        for choice_idx, cand_items in enumerate(candidate_choices):
                            cand_texts = [it["text"] for it in cand_items if it["type"] == "text"]
                            cand_stks = [it["id"] for it in cand_items if it["type"] == "sticker"]
                            # 1. Final pure-original DB & sticker allowlist verification before sending!
                            if cand_stks and (
                                not fresh_stk_on or any(sid not in fresh_labels for sid in cand_stks)
                            ):
                                if choice_idx == 0:
                                    block_reason = "sticker_disabled_or_unknown"
                                continue
                            if not fresh_ai_action and cand_texts and hasattr(self.panel, "has_exact_replies"):
                                exact_ok = await asyncio.to_thread(
                                    self.panel.has_exact_replies, cand_texts
                                )
                                if not exact_ok:
                                    if choice_idx == 0:
                                        block_reason = "non_original_utterance_blocked"
                                    continue
                            # 2. Check concurrent in-flight collisions for THIS chat!
                            chat_pending_t = self.pending_replies[chat]
                            chat_pending_s = self.pending_stickers[chat]
                            if (not fresh_ai_action and (set(cand_texts) & chat_pending_t)) or (
                                set(cand_stks) & chat_pending_s
                            ):
                                if choice_idx == 0:
                                    block_reason = "concurrent_duplicate_reply"
                                continue
                            # 3. Check per-chat avoidance window in panel.db!
                            if not relaxed_avoid:
                                cooling_hit = False
                                if not fresh_ai_action and cand_texts:
                                    cooling_hit = await asyncio.to_thread(
                                        lambda ts=cand_texts: any(
                                            self.panel.reply_cooling(
                                                t, chat=chat, reply_policy=fresh_snap.get("reply_policy")
                                            )
                                            for t in ts
                                        )
                                    )
                                if not cooling_hit and cand_stks and hasattr(self.panel, "sticker_cooling"):
                                    cooling_hit = await asyncio.to_thread(
                                        lambda ss=cand_stks: any(
                                            self.panel.sticker_cooling(sid, chat=chat) for sid in ss
                                        )
                                    )
                                if cooling_hit:
                                    if choice_idx == 0:
                                        block_reason = "reply_entered_cooldown"
                                    continue
                            chosen_items = cand_items
                            if not fresh_ai_action:
                                self.pending_replies[chat].update(cand_texts)
                                reserved_texts = set(cand_texts)
                            self.pending_stickers[chat].update(cand_stks)
                            reserved_stickers = set(cand_stks)
                            break

                        if chosen_items is None:
                            outcome = "error" if block_reason == "non_original_utterance_blocked" else "skipped"
                            _close_trace(outcome, reason=block_reason or "reply_entered_cooldown")
                            return
                        send_items = chosen_items

                planned_text_bubbles = [it["text"] for it in send_items if it["type"] == "text"]
                planned_bubbles = list(planned_text_bubbles)
                planned_stk_id = next(
                    (it["id"] for it in send_items if it["type"] == "sticker"), ""
                )

                tracer.mark_stage(
                    "sending",
                    detail=f"拟人连发 1/{len(send_items)} 条…",
                )
                for i, item in enumerate(send_items):
                    if i:
                        tracer.mark_stage(
                            "sending",
                            detail=f"拟人连发 {i + 1}/{len(send_items)} 条…",
                        )
                        if self._stopped:
                            self._safe_metric("sent", chat)
                            _close_trace(
                                "sent",
                                partial=True,
                                reason="bot_stopped_between_bubbles",
                            )
                            return
                        if not direct and cur_task is not None:
                            room.proactive_cancellable.add(cur_task)
                        pause = _bubble_pause_seconds(
                            item, delay_range=policy.get("bubble_delay_range"), rng=self.rng
                        )
                        await asyncio.sleep(pause)
                    now = time.time()
                    if not direct:
                        # This turn already owns the watermark. Recheck hours and quota
                        # without treating its first bubble as another proactive decision.
                        if not room.has_space(now, len(send_items) - i) or not await asyncio.to_thread(
                            self.store.can_interject, chat, now, True, interval, quiet_hours
                        ):
                            if sent_bubbles:
                                self._safe_metric("sent", chat)
                            _close_trace(
                                "sent" if sent_bubbles else "skipped",
                                partial=bool(sent_bubbles),
                                reason="proactive_quota_or_quiet_hours",
                            )
                            return

                    item_gate_action: dict[str, Any] = (
                        {
                            "action": "sticker",
                            "id": item["id"],
                            **({"source": "ai_direct"} if turn_is_ai_action else {}),
                        }
                        if item["type"] == "sticker"
                        else {
                            "action": "reply",
                            "bubbles": planned_text_bubbles,
                            **({"source": "ai_direct"} if turn_is_ai_action else {}),
                        }
                    )
                    fresh_cfg = await ready(time.time(), continuing=i > 0, action=item_gate_action)
                    if fresh_cfg is not None and not private and self.panel:
                        fresh_pol = dict(fresh_cfg.get("reply_policy") or policy)
                        ok_rate, rate_reason, rate_detail = await asyncio.to_thread(
                            self._check_hourly_limits,
                            chat,
                            direct=direct,
                            private=private,
                            policy=fresh_pol,
                            now=time.time(),
                            planned_bubbles=1,
                            continuing=(i > 0 or turn_already_counted),
                        )
                        if not ok_rate:
                            self._safe_metric("skip_rate_limit", chat)
                            if sent_bubbles:
                                self._safe_metric("sent", chat)
                            _close_trace(
                                "sent" if sent_bubbles else "skipped",
                                partial=bool(sent_bubbles),
                                reason=rate_reason,
                            )
                            self._safe_log_event(
                                "skip",
                                self._hourly_limit_message(rate_reason, rate_detail),
                                chat_key=chat,
                                trace_id=tracer.trace_id,
                                detail={"reason": rate_reason, "partial": bool(sent_bubbles), **rate_detail},
                            )
                            return
                        # A mute may have committed while the hourly usage query ran.
                        fresh_cfg = await ready(time.time(), continuing=i > 0, action=item_gate_action)
                    if fresh_cfg is None:
                        if sent_bubbles:
                            self._safe_metric("sent", chat)
                        _close_trace(
                            "sent" if sent_bubbles else "preempted",
                            partial=bool(sent_bubbles),
                            reason="preempted_before_bubble",
                        )
                        return
                    if not direct:
                        cur_qh = (
                            fresh_cfg.get("quiet_hours", quiet_hours) if fresh_cfg else quiet_hours
                        )
                        if not in_active_hours(
                            datetime.fromtimestamp(time.time(), TZ).hour, cur_qh
                        ):
                            if sent_bubbles:
                                self._safe_metric("sent", chat)
                            _close_trace(
                                "sent" if sent_bubbles else "skipped",
                                partial=bool(sent_bubbles),
                                reason="entered_quiet_hours",
                            )
                            return

                    if item["type"] == "sticker":
                        outgoing = {"action": "sticker", "id": item["id"]}
                        line: str | None = None
                    else:
                        line = item["text"]
                        if (
                            i == 0
                            and allow_quote
                            and not private
                            and target
                            and (direct or len(send_items) > 1)
                        ):
                            outgoing = {
                                "action": "quote_reply",
                                "target": target,
                                "bubbles": planned_text_bubbles,
                            }
                        else:
                            outgoing = {
                                "action": "reply",
                                "bubbles": planned_text_bubbles,
                            }

                    # Enter non-cancellable atomic send + bookkeeping phase.
                    if not direct and cur_task is not None:
                        room.proactive_cancellable.discard(cur_task)
                    if cur_task is not None:
                        self.non_interruptible_sends.add(cur_task)

                    try:
                        async with asyncio.timeout(18.0):
                            mid = await self.send(chat_type, chat_id, outgoing, line, i)
                        labels_map = (fresh_cfg or config or {}).get("labels") or {}
                        saved = (
                            sticker_text(outgoing["id"], labels_map)
                            if outgoing["action"] == "sticker"
                            else line or ""
                        )
                        if hasattr(self.store, "record_sent_bubble"):
                            self.store.record_sent_bubble(
                                chat=chat,
                                mid=str(mid),
                                text=saved,
                                proactive=(not direct and i == 0),
                                mark_target=(target if i == 0 else None),
                            )
                        else:
                            if i == 0:
                                self.store.mark_answered(chat, target)
                            self.store.add(
                                mid, chat, BOT_SPEAKER, saved, proactive=(not direct and i == 0)
                            )
                        room.last_sent = time.time()
                        if not direct:
                            room.proactive_sent.append(room.last_sent)
                        if not private:
                            if i == 0 and not turn_already_counted:
                                self._record_rate_event(
                                    chat,
                                    "direct_turn" if direct else "proactive_turn",
                                    ts=room.last_sent,
                                )
                                if is_bot_peer_turn:
                                    self._record_rate_event(chat, "bot_peer_reply", ts=room.last_sent)
                            self._record_rate_event(chat, "bubble", count=1, ts=room.last_sent)
                        sent_bubbles.append(saved)
                        sent_mids.append(str(mid))
                        if not private:
                            await self._advance_watermark(chat, room, room.last_sent, False)
                        tracer.mark_stage("sending", event="sent", detail=f"已发送 {i + 1}/{len(send_items)} 条")
                        if self.panel:
                            try:
                                if outgoing["action"] == "sticker" and hasattr(self.panel, "record_sticker_usage"):
                                    await asyncio.to_thread(
                                        self.panel.record_sticker_usage, chat, outgoing["id"]
                                    )
                                elif line and not is_ai_action:
                                    await asyncio.to_thread(
                                        self.panel.record_corpus_usage, chat, line
                                    )
                            except Exception as exc:
                                log.warning(
                                    "record_usage skipped: %s", type(exc).__name__
                                )
                    finally:
                        if cur_task is not None:
                            self.non_interruptible_sends.discard(cur_task)

                    # Immediately stop multi-bubble loop if bot was paused while this bubble was in flight!
                    if self._stopped and i + 1 < len(send_items):
                        self._safe_metric("sent", chat)
                        _close_trace(
                            "sent",
                            partial=True,
                            reason="bot_stopped_after_bubble",
                        )
                        return

                self._safe_metric("sent", chat)
                _close_trace("sent", sticker_id=planned_stk_id)
        except asyncio.CancelledError:
            if sent_bubbles:
                self._safe_metric("sent", chat)
            _close_trace(
                "sent" if sent_bubbles else "preempted",
                partial=bool(sent_bubbles),
                reason="task_cancelled",
            )
            raise
        except Exception as exc:
            log.warning("response failed: %s", type(exc).__name__)
            self._safe_metric("error", chat)
            if sent_bubbles:
                self._safe_metric("sent", chat)
            _close_trace(
                "error",
                partial=bool(sent_bubbles),
                reason="partial_send_error" if sent_bubbles else "turn_error",
                error=type(exc).__name__,
            )
            self._safe_log_event(
                "error",
                f"回合执行异常：{type(exc).__name__}",
                level="error",
                chat_key=chat,
                trace_id=tracer.trace_id if tracer else "",
                detail={"partial_sent": list(sent_bubbles)},
            )
        finally:
            if not trace_closed and tracer is not None:
                _close_trace("skipped", reason="early_exit")
            if cur_task is not None:
                self.non_interruptible_sends.discard(cur_task)
                if not direct:
                    room.proactive_cancellable.discard(cur_task)
            if reserved_texts:
                self.pending_replies[chat].difference_update(reserved_texts)
                if not self.pending_replies[chat]:
                    self.pending_replies.pop(chat, None)
            if reserved_stickers:
                self.pending_stickers[chat].difference_update(reserved_stickers)
                if not self.pending_stickers[chat]:
                    self.pending_stickers.pop(chat, None)


Bot = BotEngine
