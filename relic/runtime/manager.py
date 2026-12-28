"""Multi-character, multi-platform BotManager with per-bot locks, epoch isolation, and ObservabilityHub."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from relic.domain.ports import PlatformConnection, PlatformDriver, PlatformSender
from relic.domain.settings import GENERIC_USER_ID_RE
from relic.domain.trace import EventLogEntry
from relic.observability.bus import ModelMonitorBus, ObservabilityHub
from relic.observability.logger import get_logger
from relic.pipeline.decision.coordinator import CharacterEngine
from relic.platforms.onebot import NapCatWebUIClient, OneBotBridge
from relic.platforms.onebot.login import login_policy
from relic.platforms.onebot.provisioning import stop_napcat_instance
from relic.platforms.registry import PlatformRegistry, DEFAULT_PLATFORM_REGISTRY
from relic.providers.acp_pool import AcpHarnessPool
from relic.providers.media import VisionRecognizer
from relic.providers.gateway import OpenAICompatGateway, QuotaCircuitBreaker
from relic.runtime.bot_engine import BotEngine
from relic.runtime.jobs import EnrichmentJob
from relic.storage.chat_state_repo import ChatStateRepo
from relic.storage.observability_repo import ObservabilityRepo
from relic.storage.panel import CharacterPanel
from relic.storage.registry_repo import RegistryRepo, UNBOUND_ACCOUNT_STATUS, is_account_unbound

log = get_logger("runtime.manager")


async def _await_uninterruptible_task(task: asyncio.Task[Any]) -> Any:
    """Wait for a critical lock-held task to finish even under outer cancellation."""
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


@dataclass
class BotRuntime:
    bot_id: str
    platform: str
    config_rev: int
    epoch: int
    driver: PlatformDriver
    panel: CharacterPanel
    store: ChatStateRepo
    obs: ObservabilityRepo
    eng: CharacterEngine
    bridge: PlatformConnection
    sender: PlatformSender
    bot: BotEngine
    task: asyncio.Task[None]
    account_online: bool | None = None
    offline_since: float | None = None
    retry_after: float = 0.0
    recovery_pending: bool = False


class BotManager:
    """Runs multiple isolated Relic characters across heterogeneous platforms inside one asyncio loop."""

    def __init__(
        self,
        reg: RegistryRepo,
        napcat: NapCatWebUIClient | None = None,
        *,
        platforms: PlatformRegistry | None = None,
        auto_connect: bool = True,
    ) -> None:
        self.reg = reg
        self.napcat = napcat or NapCatWebUIClient()
        self.platforms = platforms or DEFAULT_PLATFORM_REGISTRY
        self.auto_connect = auto_connect
        self.obs_hub = ObservabilityHub()
        self.model_bus = ModelMonitorBus()
        self.quota_breaker = QuotaCircuitBreaker()
        self.acp_pool = AcpHarnessPool(on_event=self.model_bus.emit)
        self.runtimes: dict[str, BotRuntime] = {}
        self.enrichment_jobs: dict[str, EnrichmentJob] = {}
        self.persona_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        self._panels: dict[str, CharacterPanel] = {}
        self._state_stores: dict[str, tuple[ChatStateRepo, ObservabilityRepo]] = {}
        self._bot_locks: dict[str, asyncio.Lock] = {}
        self._bot_epochs: dict[str, int] = {}
        self._conn_epochs: dict[str, int] = {}
        self._webhook_seen: dict[str, OrderedDict[str, float]] = {}
        self._auto_card_task: asyncio.Task[None] | None = None
        self._stopping = False

    @staticmethod
    def _norm_id(bot_id: str) -> str:
        return (bot_id or "").strip().lower()

    def epoch_for(self, bot_id: str) -> int:
        return self._bot_epochs.get(self._norm_id(bot_id), 1)

    def bump_epoch(self, bot_id: str) -> int:
        bid = self._norm_id(bot_id)
        nxt = self._bot_epochs.get(bid, 1) + 1
        self._bot_epochs[bid] = nxt
        return nxt

    def conn_epoch_for(self, bot_id: str) -> int:
        return self._conn_epochs.get(self._norm_id(bot_id), 1)

    def bump_conn_epoch(self, bot_id: str) -> int:
        bid = self._norm_id(bot_id)
        nxt = self._conn_epochs.get(bid, 1) + 1
        self._conn_epochs[bid] = nxt
        return nxt

    def lock_for(self, bot_id: str) -> asyncio.Lock:
        bid = self._norm_id(bot_id)
        lock = self._bot_locks.get(bid)
        if lock is None:
            lock = self._bot_locks[bid] = asyncio.Lock()
        return lock

    def get_panel_cached(self, bot_id: str) -> CharacterPanel:
        bid = self._norm_id(bot_id)
        rt = self.runtimes.get(bid)
        if rt:
            self._panels[bid] = rt.panel
            return rt.panel
        panel = self._panels.get(bid)
        if panel is not None:
            if not self.reg.get(bid):
                self._panels.pop(bid, None)
                raise KeyError(bid)
            return panel
        panel = self.reg.panel(bid)
        self._panels[bid] = panel
        return panel

    def get_observability_repo(self, bot_id: str) -> ObservabilityRepo:
        bid = self._norm_id(bot_id)
        rt = self.runtimes.get(bid)
        if rt:
            return rt.obs
        cached = self._state_stores.get(bid)
        if cached is not None:
            if not self.reg.get(bid):
                store, obs_cached = self._state_stores.pop(bid)
                obs_cached.close()
                store.close()
                raise KeyError(bid)
            if not cached[0].closed and not cached[1]._closed:
                return cached[1]
            self._state_stores.pop(bid, None)
        panel = self.get_panel_cached(bid)
        store = ChatStateRepo(panel.folder / "state.db")
        obs = ObservabilityRepo(store)
        self._state_stores[bid] = (store, obs)
        return obs

    def register_persona_task(self, bot_id: str, task: asyncio.Task[Any]) -> None:
        bid = self._norm_id(bot_id)
        bucket = self.persona_tasks.setdefault(bid, set())
        bucket.add(task)
        task.add_done_callback(lambda t: bucket.discard(t))

    async def start_background(self) -> None:
        await self.acp_pool.apply_config_hot(await asyncio.to_thread(self.reg.get_harness_config))
        if self.auto_connect:
            for card in self.reg.cards():
                if is_account_unbound(card):
                    continue
                bid = card["bot_id"]
                try:
                    await self.start_bot(bid)
                except Exception as exc:
                    log.error("[%s] startup failed: %s", bid, type(exc).__name__)
                    try:
                        self.reg.set_active(bid, False, f"启动失败（{type(exc).__name__}）")
                    except Exception:
                        pass
            if self._auto_card_task is None or self._auto_card_task.done():
                self._auto_card_task = asyncio.create_task(self._auto_card_loop())

    async def start_bot(self, bot_id: str) -> None:
        bid = self._norm_id(bot_id)
        async with self.lock_for(bid):
            await self._start_bot_unlocked(bid)

    async def connect_bot(self, bot_id: str) -> dict[str, Any]:
        """Idempotently start or reconnect an existing character under its per-bot lock."""
        bid = self._norm_id(bot_id)
        async with self.lock_for(bid):
            entry = await asyncio.to_thread(self.reg.get, bid)
            if not entry:
                raise KeyError(bid)
            rt = self.runtimes.get(bid)
            if (
                entry["active"]
                and rt is not None
                and rt.config_rev == int(entry["config_rev"])
                and not rt.task.done()
                and not rt.bot.stopped
            ):
                return {
                    "ok": True,
                    "bot_id": bid,
                    "active": True,
                    "status": str(entry["status"]),
                    "config_rev": int(entry["config_rev"]),
                    "account_unbound": False,
                }
            await self._start_bot_unlocked(bid)
            updated = await asyncio.to_thread(self.reg.get, bid)
            return {
                "ok": True,
                "bot_id": bid,
                "active": bool(updated["active"]) if updated else False,
                "status": str(updated["status"]) if updated else "",
                "config_rev": int(updated["config_rev"]) if updated else int(entry["config_rev"]),
                "account_unbound": is_account_unbound(updated),
            }

    def nudge_bridge_reconnect(self, bot_id: str) -> bool:
        rt = self.runtimes.get(self._norm_id(bot_id))
        if self._stopping or rt is None or rt.task.done() or rt.bot.stopped or rt.bridge.connected:
            return False
        nudge = getattr(rt.bridge, "nudge_reconnect", None)
        if nudge is None:
            return False
        nudge()
        return True

    async def _start_bot_unlocked(self, bot_id: str) -> None:
        bid = self._norm_id(bot_id)
        if self._stopping:
            return
        entry = self.reg.get(bid)
        if not entry:
            return
        await self._stop_bot_unlocked(bid, update_db=False)
        driver = self.platforms.get(entry["platform"])
        init_status = "Webhook 就绪" if driver.supports_webhook_ingress and not entry["ws_url"] else "连接中"
        self.reg.set_active(bid, True, init_status)
        if not self.auto_connect or self._stopping:
            return
        entry = self.reg.get(bid)
        if entry and entry["active"]:
            try:
                await self._spawn_runtime(entry)
            except Exception as exc:
                self.reg.set_active(bid, False, f"启动失败（{type(exc).__name__}）")
                raise

    async def _spawn_runtime(self, entry: dict[str, Any]) -> None:
        bot_id = entry["bot_id"]
        platform = entry["platform"]
        config_rev = int(entry.get("config_rev") or 1)
        spawn_epoch = self.epoch_for(bot_id)
        spawn_conn_epoch = self.conn_epoch_for(bot_id)
        driver = self.platforms.get(platform)
        panel = self.get_panel_cached(bot_id)

        cached_pair = self._state_stores.pop(bot_id, None)
        if cached_pair is not None and not cached_pair[0].closed and not cached_pair[1]._closed:
            store, obs = cached_pair
        else:
            if cached_pair is not None:
                try:
                    cached_pair[1].close()
                    cached_pair[0].close()
                except Exception:
                    pass
            store = ChatStateRepo(panel.folder / "state.db")
            obs = ObservabilityRepo(store)

        eng = CharacterEngine(
            entry["name"], self.reg.get_api_config, acp_pool=self.acp_pool,
            quota_breaker=self.quota_breaker, monitor_bus=self.model_bus,
        )
        bus = self.obs_hub.bus_for(bot_id)
        bus.bind_loop()

        def epoch_ok() -> bool:
            return (
                not self._stopping
                and self.epoch_for(bot_id) == spawn_epoch
                and self.conn_epoch_for(bot_id) == spawn_conn_epoch
                and bool(self.reg.get(bot_id))
            )

        holder: dict[str, Any] = {}

        async def verify_identity(uid: str) -> bool:
            async with self.lock_for(bot_id):
                cur_rt = self.runtimes.get(bot_id)
                if (
                    not cur_rt
                    or cur_rt.bridge is not holder.get("bridge")
                    or self.epoch_for(bot_id) != spawn_epoch
                    or self.conn_epoch_for(bot_id) != spawn_conn_epoch
                ):
                    return False
                ok, bound = await asyncio.to_thread(self.reg.bind_identity, bot_id, uid)
                if not ok:
                    if bound:
                        self.reg.status(bot_id, f"账号不匹配（期望 {bound}，实际 {uid}）")
                    return False
                cur_rt.account_online = None
                cur_rt.offline_since = None
                bot_obj = holder.get("bot")
                if bot_obj:
                    bot_obj.self_id = uid
                if epoch_ok():
                    bus.emit("platform_status", {"status": "已验证", "self_id": uid})
                return True

        async def on_connected() -> None:
            sender_obj = holder.get("sender")
            if not sender_obj or not epoch_ok():
                return
            rt = self.runtimes.get(bot_id)
            if rt and isinstance(rt.bridge, OneBotBridge) and rt.account_online is None:
                online = await rt.bridge.initial_online()
                if not epoch_ok():
                    return
                # A heartbeat received during the probe takes precedence.
                if rt.account_online is None:
                    self._account_status(rt, online)
            try:
                rooms = await sender_obj.get_group_list()
                if rooms and epoch_ok():
                    async with self.lock_for(bot_id):
                        if epoch_ok():
                            write_task = asyncio.create_task(asyncio.to_thread(panel.sync_rooms, rooms))
                            await _await_uninterruptible_task(write_task)
            except Exception as exc:
                log.debug("[%s] sync group list skipped: %s", bot_id, type(exc).__name__)
            bot_obj = holder.get("bot")
            if bot_obj and epoch_ok():
                bot_obj.schedule_history_backfill(reason="connected")

        def on_raw_event(ev: dict[str, Any]) -> None:
            bot_obj = holder.get("bot")
            if not bot_obj or not epoch_ok():
                return
            if (
                platform == "onebot_v11"
                and ev.get("post_type") == "meta_event"
                and ev.get("meta_event_type") == "heartbeat"
            ):
                rt = self.runtimes.get(bot_id)
                status = ev.get("status")
                if (
                    rt and rt.bot is bot_obj and bot_obj.self_id
                    and str(ev.get("self_id")) == bot_obj.self_id
                    and isinstance(status, dict) and isinstance(status.get("online"), bool)
                ):
                    prev_online = rt.account_online
                    self._account_status(rt, status["online"])
                    if prev_online is False and status["online"] is True:
                        bot_obj.schedule_history_backfill(reason="account_online", force=True)
                return
            bot_obj.receive(ev)

        def on_status(st: str) -> None:
            if epoch_ok():
                self.reg.status(bot_id, st)
                bus.emit("platform_status", {"status": st})

        try:
            bridge, sender = driver.create_runtime_transport(
                entry=entry,
                stickers_dir=panel.folder / "stickers",
                on_raw_event=on_raw_event,
                on_status=on_status,
                on_connected=on_connected,
                verify_identity=verify_identity,
            )
            bot = BotEngine(
                store,
                eng,
                sender,
                owner=entry["owner"],
                self_id=entry["self_id"] or "",
                name=entry["name"],
                aliases=tuple((entry.get("platform_config_dict") or {}).get("mention_aliases") or ()),
                bot_id=bot_id,
                platform=platform,
                driver=driver,
                obs_repo=obs,
                live_bus=bus,
                should_save=epoch_ok,
            )
            bot.panel = panel
            bot.vision = VisionRecognizer(
                sender.download,
                sender.lookup if hasattr(sender, "lookup") else None,
                eng.describe,
            )
            holder["bridge"] = bridge
            holder["sender"] = sender
            holder["bot"] = bot

            task = asyncio.create_task(self._run_bridge(bot_id, bridge))
            self.runtimes[bot_id] = BotRuntime(
                bot_id=bot_id,
                platform=platform,
                config_rev=config_rev,
                epoch=spawn_epoch,
                driver=driver,
                panel=panel,
                store=store,
                obs=obs,
                eng=eng,
                bridge=bridge,
                sender=sender,
                bot=bot,
                task=task,
            )
        except Exception:
            await eng.close()
            try:
                store.close()
            except Exception:
                pass
            raise

    def _account_status(self, rt: BotRuntime, online: bool | None) -> None:
        previous = rt.account_online
        rt.account_online = online
        if previous is not online:
            self.obs_hub.bus_for(rt.bot_id).emit("platform_status", {"status": "已连接", "online": online})
        if online is not False:
            rt.offline_since = None
            return
        now = time.monotonic()
        if rt.offline_since is None:
            rt.offline_since = now
        elif now - rt.offline_since >= 90 and now >= rt.retry_after and not rt.recovery_pending:
            rt.recovery_pending = True
            rt.bot._track(self._recover_login(rt, rt.offline_since), background=True)

    async def _recover_login(self, rt: BotRuntime, since: float) -> None:
        bid = rt.bot_id

        def still_offline() -> bool:
            return (
                not self._stopping and self.runtimes.get(bid) is rt and rt.bridge.connected
                and rt.account_online is False and rt.offline_since == since
                and not any(
                    other is not rt and other.platform == "onebot_v11"
                    and other.bot.self_id == rt.bot.self_id and other.bridge.connected
                    and other.account_online is True for other in self.runtimes.values()
                )
            )

        try:
            rt.retry_after = time.monotonic() + 90
            if not still_offline():
                return
            entry = await asyncio.to_thread(self.reg.get, bid)
            if (not entry or not entry["active"] or entry["self_id"] != rt.bot.self_id
                    or not (await asyncio.to_thread(login_policy, self.reg, entry)).auto):
                return
            url, token = entry["webui_url"], entry["webui_token"]
            if not await self.napcat.stalled_login(url, token, rt.bot.self_id):
                return

            # Recheck after I/O. A new connection, settings change or recovery cancels the action.
            async with self.lock_for(bid):
                current = await asyncio.to_thread(self.reg.get, bid)
                if (not current or not current["active"] or current["config_rev"] != entry["config_rev"]
                        or not (await asyncio.to_thread(login_policy, self.reg, current)).auto
                        or not still_offline()):
                    return
                rt.retry_after = time.monotonic() + 1800
                await self.napcat.restart_login_worker(url, token)
                log.warning("[%s] QQ 持续离线，已请求 NapCat 重启登录服务", bid)
        except Exception as exc:
            log.warning("[%s] NapCat 登录恢复检查失败 (%s)", bid, type(exc).__name__)
        finally:
            rt.recovery_pending = False

    async def _run_bridge(self, bot_id: str, bridge: PlatformConnection) -> None:
        try:
            await bridge.run()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.warning("[%s] bridge crashed: %s", bot_id, type(exc).__name__)
            if not self._stopping:
                try:
                    self.reg.status(bot_id, "已断开，请重连")
                except Exception:
                    pass

    async def _stop_bot_unlocked(
        self,
        bot_id: str,
        *,
        update_db: bool = True,
        cancel_all_jobs: bool = False,
    ) -> None:
        bid = self._norm_id(bot_id)
        rt = self.runtimes.pop(bid, None)
        # 1. Immediately close runtime stop gate BEFORE any async awaits so multi-bubble turns stop right away!
        if rt is not None:
            rt.bot.request_stop()

        if update_db and self.reg.get(bid):
            self.reg.set_active(bid, False, "已停止")

        if rt is not None:
            # 2. Cancel tasks NOT inside an atomic single-bubble send, then let any single in-flight send finish
            # BEFORE closing the platform WebSocket so its delivery receipt is never severed mid-flight.
            # Guarantee bridge/task/store cleanup in finally even if interrupted mid-drain.
            try:
                active_sends = set(rt.bot.non_interruptible_sends)
                cancellable_now = [
                    t for t in list(rt.bot.jobs) if not t.done() and t not in active_sends
                ]
                for t in cancellable_now:
                    t.cancel()

                in_flight_sends = [t for t in list(active_sends) if not t.done()]
                if in_flight_sends:
                    await asyncio.wait(in_flight_sends, timeout=3.0)
            finally:
                rt.bridge.stop()
                if not rt.task.done():
                    rt.task.cancel()
                    try:
                        await asyncio.shield(rt.task)
                    except (asyncio.CancelledError, Exception):
                        pass

                remaining_jobs = [t for t in list(rt.bot.jobs) if not t.done()]
                for t in remaining_jobs:
                    t.cancel()
                if remaining_jobs:
                    await asyncio.gather(*remaining_jobs, return_exceptions=True)

                bg_pending = [t for t in list(rt.bot.bg_jobs) if not t.done()]
                if bg_pending:
                    done_bg, still_bg = await asyncio.wait(bg_pending, timeout=1.5)
                    _ = done_bg
                    for t in still_bg:
                        t.cancel()
                    if still_bg:
                        await asyncio.gather(*still_bg, return_exceptions=True)

                try:
                    await rt.eng.close()
                except Exception:
                    pass
                try:
                    rt.obs.close()
                except Exception:
                    pass
                try:
                    rt.store.close()
                except Exception:
                    pass

        # 3. Clean up background enrichment / persona tasks and any cached idle stores.
        job = self.enrichment_jobs.get(bid)
        if job and (cancel_all_jobs or job.auto_id is not None) and job.running:
            job.cancel()
            if job.task:
                await asyncio.gather(job.task, return_exceptions=True)
        if cancel_all_jobs:
            self.enrichment_jobs.pop(bid, None)
            ptasks = list(self.persona_tasks.pop(bid, ()))
            for pt in ptasks:
                pt.cancel()
            if ptasks:
                await asyncio.gather(*ptasks, return_exceptions=True)
            idle_pair = self._state_stores.pop(bid, None)
            if idle_pair is not None:
                try:
                    idle_pair[1].close()
                except Exception:
                    pass
                try:
                    idle_pair[0].close()
                except Exception:
                    pass

    async def stop_bot(self, bot_id: str, *, update_db: bool = True) -> None:
        bid = self._norm_id(bot_id)
        async with self.lock_for(bid):
            await self._stop_bot_unlocked(bid, update_db=update_db)

    async def unbind_account(self, bot_id: str, *, expected_self_id: str = "") -> dict[str, Any]:
        """Detach the bound account while preserving the character, engaging safety lock, and stopping local NapCat."""
        bid = self._norm_id(bot_id)
        expected = str(expected_self_id or "").strip()
        async with self.lock_for(bid):
            entry = await asyncio.to_thread(self.reg.get, bid)
            if not entry:
                raise KeyError(bid)
            bound = str(entry.get("self_id") or "") or await asyncio.to_thread(
                self.reg.get_bound_account, bid
            )
            if expected and bound != expected:
                raise RuntimeError("绑定账号已变更，请刷新后重试")
            if not bound:
                raise ValueError("当前角色尚未绑定账号")

            # Invalidate only connection-scoped callbacks so manual corpus/persona jobs keep running.
            self.bump_conn_epoch(bid)
            await self._stop_bot_unlocked(bid, update_db=False, cancel_all_jobs=False)
            self._webhook_seen.pop(bid, None)
            store_path = str(self.reg.folder / bid / "acp_sessions.json")
            await self.acp_pool.revoke_bot_tools(bid, store_path=store_path)

            panel = self.get_panel_cached(bid)

            def _engage_safety_lock() -> tuple[int, bool]:
                rev, state = panel.state()
                was_live = bool(state.get("live_reply"))
                state["live_reply"] = False
                # Always bump settings rev so any queued pre-unbind save trying to re-enable live_reply hits 409.
                return panel.save(rev, state), was_live

            try:
                panel_rev, safety_engaged = await asyncio.to_thread(_engage_safety_lock)
                unbound = await asyncio.to_thread(
                    self.reg.unbind_account, bid, expected_self_id=bound
                )
            except Exception:
                try:
                    await asyncio.to_thread(self.reg.set_active, bid, False, "已停止")
                except Exception:
                    pass
                raise

            napcat_res: dict[str, Any] = {
                "local": False,
                "auto_login_cleared": False,
                "stopped": False,
                "killed_pids": [],
                "systemd_unit": "",
                "warning": "",
            }
            napcat_warning = ""
            if entry["platform"] == "onebot_v11":
                try:
                    napcat_res = await asyncio.to_thread(
                        stop_napcat_instance,
                        bid,
                        webui_url=str(entry.get("webui_url") or ""),
                        ws_url=str(entry.get("ws_url") or ""),
                        http_url=str(entry.get("http_url") or ""),
                        clear_auto_login=True,
                        data_dir=self.reg.folder,
                    )
                    napcat_warning = str(napcat_res.get("warning") or "")
                except Exception as exc:
                    napcat_warning = f"本机 NapCat 停止异常（{type(exc).__name__}），请手动检查网关进程"

            bus = self.obs_hub.bus_for(bid)
            bus.emit("platform_status", {"status": UNBOUND_ACCOUNT_STATUS})
            self.model_bus.emit("config", {})
            try:
                obs = self.get_observability_repo(bid)
                label = "QQ" if unbound["platform"] == "onebot_v11" else "账号"
                await asyncio.to_thread(
                    obs.log_event,
                    EventLogEntry(
                        kind="config",
                        summary=f"已解绑 {label} {unbound['previous_self_id']}（已开启全局保险并断开连接）",
                        detail={
                            "previous_self_id": unbound["previous_self_id"],
                            "live_reply": False,
                            "safety_engaged": safety_engaged,
                            "local_napcat_stopped": bool(napcat_res.get("stopped")),
                            "auto_login_cleared": bool(napcat_res.get("auto_login_cleared")),
                        },
                    ),
                )
            except Exception:
                pass

            return {
                "ok": True,
                "bot_id": bid,
                "platform": unbound["platform"],
                "previous_self_id": unbound["previous_self_id"],
                "config_rev": unbound["config_rev"],
                "account_unbound": True,
                "rev": panel_rev,
                "live_reply": False,
                "safety_engaged": safety_engaged,
                "napcat": {
                    k: v
                    for k, v in napcat_res.items()
                    if k in ("local", "auto_login_cleared", "stopped", "killed_pids", "systemd_unit")
                },
                "napcat_warning": napcat_warning,
            }

    async def delete_bot(self, bot_id: str) -> bool:
        bid = self._norm_id(bot_id)
        async with self.lock_for(bid):
            if not self.reg.get(bid):
                return False
            self.bump_epoch(bid)
            self.bump_conn_epoch(bid)
            deleted = self.reg.delete_bot(bid)
            store_path = str(self.reg.folder / bid / "acp_sessions.json")
            await self.acp_pool.revoke_bot_tools(bid, store_path=store_path)
            await self._stop_bot_unlocked(bid, update_db=False, cancel_all_jobs=True)
            self._panels.pop(bid, None)
            self._webhook_seen.pop(bid, None)
            self.obs_hub.remove(bid)
            return deleted

    def _check_and_mark_webhook_event(self, bot_id: str, event_id: str, now: float) -> bool:
        """Return True if event_id is fresh for bot_id within a 10-minute bounded replay window."""
        cache = self._webhook_seen.setdefault(bot_id, OrderedDict())
        cutoff = now - 600.0
        while cache:
            oldest_k, oldest_ts = next(iter(cache.items()))
            if oldest_ts < cutoff or len(cache) >= 2048:
                cache.pop(oldest_k, None)
            else:
                break
        if event_id in cache:
            return False
        cache[event_id] = now
        return True

    async def ingest_webhook_event_locked(
        self,
        bot_id: str,
        raw_event: dict[str, Any],
        *,
        expected_config_rev: int | None = None,
    ) -> dict[str, Any]:
        """Validate, atomically bind identity ONLY on valid events, and dispatch under per-bot lock."""
        bid = self._norm_id(bot_id)
        rt = self.runtimes.get(bid)
        if not rt or not rt.bridge.connected or rt.bot.stopped:
            raise RuntimeError("该角色未处于活跃运行态")
        if expected_config_rev is not None and rt.config_rev != expected_config_rev:
            raise RuntimeError("角色配置正在更新，请重试")
        if not rt.driver.supports_webhook_ingress:
            raise ValueError("该角色平台不支持 Webhook 入站")

        ev_self = str(raw_event.get("self_id") or "").strip()
        bound_now = rt.bot.self_id or self.reg.get_bound_account(bid)
        if not bound_now:
            if not ev_self or not GENERIC_USER_ID_RE.fullmatch(ev_self):
                return {"ok": True, "accepted": False, "reason": "missing_or_invalid_self_id"}
        elif not ev_self or ev_self != bound_now:
            if ev_self and ev_self != bound_now:
                raise PermissionError(f"账号不匹配（已绑定 {bound_now}）")
            return {"ok": True, "accepted": False, "reason": "missing_self_id"}

        # Parse and validate full event BEFORE ever committing first-time identity binding!
        ev = rt.driver.parse_raw_event(
            raw_event,
            bound_self_id=bound_now or ev_self,
            bot_name=rt.bot.name,
        )
        if ev is None:
            return {"ok": True, "accepted": False, "reason": "ignored_or_invalid_event"}

        now = time.time()
        if ev.timestamp is not None:
            if ev.timestamp > now + 60 or now - ev.timestamp > 300:
                return {"ok": True, "accepted": False, "reason": "timestamp_out_of_range"}

        dedup_key = f"{ev.chat_key}:{ev.message_id}"
        if not self._check_and_mark_webhook_event(bid, dedup_key, now):
            return {"ok": True, "accepted": False, "reason": "duplicate_event"}

        if not bound_now:
            if self.runtimes.get(bid) is not rt:
                raise RuntimeError("角色运行时已变更")
            ok, bound = await asyncio.to_thread(self.reg.bind_identity, bid, ev_self)
            if not ok:
                raise PermissionError(f"账号不匹配（已绑定 {bound}）")
            rt.bot.self_id = bound

        accepted = rt.bot.receive(ev)
        return {"ok": True, "accepted": bool(accepted), "chat_key": ev.chat_key}

    async def ingest_webhook_event(self, bot_id: str, raw_event: dict[str, Any]) -> dict[str, Any]:
        """Deliver a verified inbound webhook payload to an active Generic Webhook bot runtime."""
        bid = self._norm_id(bot_id)
        async with self.lock_for(bid):
            return await self.ingest_webhook_event_locked(bid, raw_event)

    async def sync_groups(self, bot_id: str) -> tuple[dict[str, str], int]:
        bid = self._norm_id(bot_id)
        async with self.lock_for(bid):
            epoch = self.epoch_for(bid)
            conn_epoch = self.conn_epoch_for(bid)
            entry = await asyncio.to_thread(self.reg.get, bid)
            if not entry:
                raise KeyError(bid)
            panel = self.get_panel_cached(bid)
            driver = self.platforms.get(entry["platform"])
            cfg_rev = int(entry["config_rev"])
            expected_sid = await asyncio.to_thread(self.reg.get_bound_account, bid) or entry["self_id"] or ""
            rt = self.runtimes.get(bid)
            live_sender = rt.sender if (rt and rt.bridge.connected) else None
            if live_sender is None and (not entry["active"] or not expected_sid):
                raise ConnectionError("角色未连接或尚未绑定账号")

        rooms: list[tuple[str, str]] = []
        if live_sender is not None:
            rooms = await live_sender.get_group_list()
        else:
            rooms = await driver.fetch_offline_rooms(
                entry,
                expected_self_id=expected_sid,
                webui_client=self.napcat,
            )

        async with self.lock_for(bid):
            cur = await asyncio.to_thread(self.reg.get, bid)
            if not cur or self.epoch_for(bid) != epoch:
                raise KeyError(bid)
            cur_sid = await asyncio.to_thread(self.reg.get_bound_account, bid) or cur["self_id"] or ""
            if (
                not cur["active"]
                or self.conn_epoch_for(bid) != conn_epoch
                or int(cur["config_rev"]) != cfg_rev
                or (expected_sid and cur_sid != expected_sid)
            ):
                raise ConnectionError("角色连接状态已变更，请重试")
            if rooms:
                write_task = asyncio.create_task(asyncio.to_thread(panel.sync_rooms, rooms))
                await _await_uninterruptible_task(write_task)
            return await asyncio.to_thread(panel.list_rooms), len(rooms)

    async def auto_card_tick(self) -> None:
        bots = await asyncio.to_thread(self.reg.auto_card_bots)
        for bot_id, after in bots:
            try:
                async with self.lock_for(bot_id):
                    entry = self.reg.get(bot_id)
                    if not entry or not entry["active"] or entry["auto_cards_after"] != after:
                        continue
                    job = self.enrichment_jobs.get(bot_id)
                    if job and job.running:
                        continue
                    store = self.get_panel_cached(bot_id)
                    _, st_mode = await asyncio.to_thread(store.state)
                    if st_mode.get("reply_mode") == "ai":
                        continue
                    cid = await asyncio.to_thread(store.next_auto_card, after)
                    if cid is None:
                        continue
                    cfg = self.reg.get_api_config()
                    if not (cfg["api_key"] and cfg["base_url"] and cfg["chat_model"]):
                        continue
                    job = self.enrichment_jobs[bot_id] = EnrichmentJob(auto_id=cid)
                    epoch = self.epoch_for(bot_id)
                    job.start(
                        store,
                        cfg,
                        dict(do_cards=True, do_vectors=False),
                        should_save=lambda ep=epoch, bid=bot_id: self.epoch_for(bid) == ep
                        and bool(self.reg.get(bid)),
                    )
            except Exception as exc:
                log.warning("auto card scan failed: %s", type(exc).__name__)

    async def _auto_card_loop(self) -> None:
        while not self._stopping:
            try:
                await self.auto_card_tick()
            except Exception as exc:
                log.warning("auto card loop error: %s", type(exc).__name__)
            await asyncio.sleep(10)

    async def harness_runtime_summary(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        if cfg is None:
            cfg = await asyncio.to_thread(self.reg.get_api_config)
        await self.acp_pool.apply_config_hot(cfg["harness"])
        if self.runtimes:
            snapshot = next(iter(self.runtimes.values())).eng.gateway.routing_snapshot(cfg)
        else:
            preview = OpenAICompatGateway(lambda: cfg, acp_pool=self.acp_pool, quota_breaker=self.quota_breaker)
            try:
                snapshot = preview.routing_snapshot(cfg)
            finally:
                await preview.close()
        return {**snapshot, "bot_count": len(self.runtimes)}

    async def reset_harness_sessions(self) -> int:
        return await self.acp_pool.close_all_sessions()

    def runtime_summary(self, bot_id: str) -> dict[str, Any]:
        bid = self._norm_id(bot_id)
        rt = self.runtimes.get(bid)
        connected = bool(rt and rt.bridge.connected)
        # NapCat can stay connected after the QQ account itself goes offline.
        online = connected
        if rt and rt.platform == "onebot_v11":
            online = connected and rt.account_online is True
        return {"connected": connected, "online": online}

    async def stop_all(self) -> None:
        self._stopping = True
        if self._auto_card_task and not self._auto_card_task.done():
            self._auto_card_task.cancel()
            try:
                await self._auto_card_task
            except asyncio.CancelledError:
                pass
        all_ids = (
            set(self.runtimes)
            | set(self.enrichment_jobs)
            | set(self.persona_tasks)
            | set(self._state_stores)
        )
        for bot_id in list(all_ids):
            async with self.lock_for(bot_id):
                await self._stop_bot_unlocked(bot_id, update_db=False, cancel_all_jobs=True)
        await self.acp_pool.close()
        self.model_bus.close()
