"""Relic: single-process FastAPI multi-character QQ bot server, NapCat bridge, and console API."""

import argparse
import asyncio
import base64
import fcntl
import hmac
import json
import os
import re
import sys
import time
import webbrowser
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse

import engine as engine_mod
from bot import Bot, Store, search_corpus_for_rows
from engine import OWNER_SPEAKER, Engine, test_api_connection
from importer import (
    extract_pairs,
    extract_solo_entries,
    extract_solo_entries_with_stats,
    is_solo_speaker_records,
    parse_chat_log,
)
from media import Vision, poster, save_sticker_bytes
from napcat import NapCatWebUIClient, OneBotBridge, OneBotSender
from panel_store import Panel
from registry import ROOT, Registry, env_first, url_origin
from retrieval import build_persona_memory, enrich_corpus, vector_model_key

MAX_API_JSON_BYTES = 524_288
MAX_IMPORT_TEXT_BYTES = 10 * 1024 * 1024
MAX_IMPORT_BYTES = 24 * 1024 * 1024
WEB_IMPORT_MAX_PAIRS = 20_000
APP_VERSION = "2.0"


@dataclass
class BotRuntime:
    bot_id: str
    panel: Panel
    store: Store
    eng: Engine
    bridge: OneBotBridge
    sender: OneBotSender
    bot: Bot
    task: asyncio.Task


class EnrichmentJob:
    """In-process asyncio corpus enrichment job (manual batch or background auto-card)."""

    def __init__(self, auto_id=None):
        self.auto_id = auto_id
        self.stop_event = asyncio.Event()
        self.done = False
        self.last_error = ""
        self.task = None

    @property
    def running(self):
        return (not self.done) and (self.task is not None) and (not self.task.done())

    def cancel(self):
        self.stop_event.set()
        if self.task and not self.task.done():
            self.task.cancel()

    def start(self, store, cfg, options, *, should_save=None):
        self.task = asyncio.create_task(self._run(store, cfg, options, should_save=should_save))

    async def _run(self, store, cfg, options, *, should_save=None):
        client = None
        try:
            if self.stop_event.is_set() or (should_save is not None and not should_save()):
                return
            client = engine_mod.make_openai_client(cfg["api_key"], cfg["base_url"])
            await enrich_corpus(
                store,
                client,
                cfg,
                stop=self.stop_event,
                auto_id=self.auto_id,
                should_save=should_save,
                **options,
            )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.last_error = type(exc).__name__
            if self.auto_id is not None:
                try:
                    await asyncio.to_thread(store.defer_card, self.auto_id)
                except Exception:
                    pass
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass
            if self.auto_id is not None:
                print(
                    "auto card",
                    self.auto_id,
                    self.last_error or ("cancelled" if self.stop_event.is_set() else "done"),
                )
            self.done = True


class BotManager:
    """Runs multiple isolated Relic characters concurrently inside one asyncio event loop."""

    def __init__(self, reg: Registry, napcat: NapCatWebUIClient, *, auto_connect=True):
        self.reg = reg
        self.napcat = napcat
        self.auto_connect = auto_connect
        self.runtimes: dict[str, BotRuntime] = {}
        self.enrichment_jobs: dict[str, EnrichmentJob] = {}
        self.persona_tasks: dict[str, set[asyncio.Task]] = {}
        self._panels: dict[str, Panel] = {}
        self._bot_locks: dict[str, asyncio.Lock] = {}
        self._bot_epochs: dict[str, int] = {}
        self._auto_card_task: asyncio.Task | None = None
        self._stopping = False

    def epoch_for(self, bot_id: str) -> int:
        return self._bot_epochs.get(bot_id, 1)

    def bump_epoch(self, bot_id: str) -> int:
        nxt = self._bot_epochs.get(bot_id, 1) + 1
        self._bot_epochs[bot_id] = nxt
        return nxt

    def lock_for(self, bot_id: str) -> asyncio.Lock:
        lock = self._bot_locks.get(bot_id)
        if lock is None:
            lock = self._bot_locks[bot_id] = asyncio.Lock()
        return lock

    def get_panel_cached(self, bot_id: str) -> Panel:
        rt = self.runtimes.get(bot_id)
        if rt:
            self._panels[bot_id] = rt.panel
            return rt.panel
        panel = self._panels.get(bot_id)
        if panel is not None:
            if not self.reg.get(bot_id):
                self._panels.pop(bot_id, None)
                raise KeyError(bot_id)
            return panel
        panel = self.reg.panel(bot_id)
        self._panels[bot_id] = panel
        return panel

    def register_persona_task(self, bot_id: str, task: asyncio.Task):
        bucket = self.persona_tasks.setdefault(bot_id, set())
        bucket.add(task)
        task.add_done_callback(lambda t: bucket.discard(t))

    async def start_background(self):
        if self.auto_connect:
            for card in self.reg.cards():
                if card["active"]:
                    await self.start_bot(card["bot_id"])
            if self._auto_card_task is None or self._auto_card_task.done():
                self._auto_card_task = asyncio.create_task(self._auto_card_loop())

    async def start_bot(self, bot_id: str):
        async with self.lock_for(bot_id):
            await self._start_bot_unlocked(bot_id)

    async def _start_bot_unlocked(self, bot_id: str):
        if self._stopping:
            return
        entry = self.reg.get(bot_id)
        if not entry:
            return
        await self._stop_bot_unlocked(bot_id, update_db=False)
        self.reg.set_active(bot_id, True, "连接中")
        if not self.auto_connect or self._stopping:
            return
        entry = self.reg.get(bot_id)
        if entry and entry["active"]:
            self._spawn_runtime(entry)

    def _spawn_runtime(self, entry):
        bot_id = entry["bot_id"]
        panel = self.get_panel_cached(bot_id)
        store = Store(panel.folder / "state.db")
        eng = Engine(entry["name"], self.reg.get_api_config)

        holder = {}

        async def verify_connection(probe):
            try:
                info = await probe("get_login_info", timeout=10)
            except Exception as exc:
                print(f"[{bot_id}] get_login_info failed:", type(exc).__name__)
                self.reg.status(bot_id, "登录校验失败，重试中")
                return False
            uid = str(info.get("user_id") or "") if isinstance(info, dict) else ""
            if not uid:
                self.reg.status(bot_id, "未获取到 QQ 账号，重试中")
                return False
            async with self.lock_for(bot_id):
                cur_rt = self.runtimes.get(bot_id)
                if not cur_rt or cur_rt.bridge is not holder.get("bridge"):
                    return False
                ok, bound = await asyncio.to_thread(self.reg.bind_identity, bot_id, uid)
                if not ok:
                    if bound:
                        self.reg.status(bot_id, f"QQ 账号不匹配（期望 {bound}，实际 {uid}）")
                    return False
                bot_obj = holder.get("bot")
                if bot_obj:
                    bot_obj.self_id = uid
                return True

        async def on_connected():
            sender_obj = holder.get("sender")
            if not sender_obj:
                return
            try:
                rooms = await sender_obj.get_group_list()
                if rooms:
                    await asyncio.to_thread(panel.sync_rooms, rooms)
            except Exception as exc:
                print(f"[{bot_id}] sync group list skipped:", type(exc).__name__)

        def on_event(ev):
            bot_obj = holder.get("bot")
            if bot_obj:
                bot_obj.receive(ev)

        bridge = OneBotBridge(
            entry["ws_url"],
            http_url=entry["http_url"] or "",
            access_token=entry["access_token"] or "",
            on_event=on_event,
            on_status=lambda st: self.reg.status(bot_id, st),
            on_connected=on_connected,
            verify_connection=verify_connection,
        )
        sender = OneBotSender(bridge, panel.folder / "stickers")
        bot = Bot(
            store,
            eng,
            sender,
            owner=entry["owner"],
            self_id=entry["self_id"] or "",
            name=entry["name"],
        )
        bot.panel = panel
        bot.vision = Vision(sender.download, sender.lookup, eng.describe)
        holder["bridge"] = bridge
        holder["sender"] = sender
        holder["bot"] = bot

        task = asyncio.create_task(self._run_bridge(bot_id, bridge))
        self.runtimes[bot_id] = BotRuntime(
            bot_id=bot_id,
            panel=panel,
            store=store,
            eng=eng,
            bridge=bridge,
            sender=sender,
            bot=bot,
            task=task,
        )

    async def _run_bridge(self, bot_id: str, bridge: OneBotBridge):
        try:
            await bridge.run()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[{bot_id}] bridge crashed:", type(exc).__name__)
            self.reg.status(bot_id, "已断开，请重连")

    async def _stop_bot_unlocked(self, bot_id: str, *, update_db=True, cancel_all_jobs=False):
        if update_db and self.reg.get(bot_id):
            self.reg.set_active(bot_id, False, "已暂停")
        job = self.enrichment_jobs.get(bot_id)
        if job and (cancel_all_jobs or job.auto_id is not None) and job.running:
            job.cancel()
            if job.task:
                await asyncio.gather(job.task, return_exceptions=True)
        if cancel_all_jobs:
            self.enrichment_jobs.pop(bot_id, None)
            ptasks = list(self.persona_tasks.pop(bot_id, ()))
            for pt in ptasks:
                pt.cancel()
            if ptasks:
                await asyncio.gather(*ptasks, return_exceptions=True)

        rt = self.runtimes.pop(bot_id, None)
        if not rt:
            return
        rt.bridge.stop()
        if not rt.task.done():
            rt.task.cancel()
            try:
                await rt.task
            except asyncio.CancelledError:
                pass
        for t in list(rt.bot.jobs | rt.bot.bg_jobs):
            t.cancel()
        await asyncio.gather(*(rt.bot.jobs | rt.bot.bg_jobs), return_exceptions=True)
        await rt.eng.close()
        try:
            rt.store.db.close()
        except Exception:
            pass

    async def stop_bot(self, bot_id: str, *, update_db=True):
        async with self.lock_for(bot_id):
            await self._stop_bot_unlocked(bot_id, update_db=update_db)

    async def delete_bot(self, bot_id: str):
        async with self.lock_for(bot_id):
            if not self.reg.get(bot_id):
                return False
            # Bump epoch & delete registry row first so any in-flight background DB write aborts even if re-registered.
            self.bump_epoch(bot_id)
            deleted = self.reg.delete_bot(bot_id)
            await self._stop_bot_unlocked(bot_id, update_db=False, cancel_all_jobs=True)
            self._panels.pop(bot_id, None)
            return deleted

    async def sync_groups(self, bot_id: str):
        entry = self.reg.get(bot_id)
        if not entry:
            raise KeyError(bot_id)
        panel = self.get_panel_cached(bot_id)
        rooms = []
        rt = self.runtimes.get(bot_id)
        if rt and rt.bridge.connected:
            rooms = await rt.sender.get_group_list()
        elif entry["http_url"]:
            expected_sid = self.reg.get_bound_account(bot_id) or entry["self_id"] or ""
            rooms = await self.napcat.fetch_group_list(
                http_url=entry["http_url"],
                access_token=entry["access_token"],
                expected_self_id=expected_sid,
            )
        else:
            raise ConnectionError("尚未连接 NapCat")
        if rooms:
            await asyncio.to_thread(panel.sync_rooms, rooms)
        return await asyncio.to_thread(panel.list_rooms), len(rooms)

    async def auto_card_tick(self):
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
                        should_save=lambda ep=epoch, bid=bot_id: self.epoch_for(bid) == ep and bool(self.reg.get(bid)),
                    )
            except Exception as exc:
                print("auto card scan failed:", type(exc).__name__)

    async def _auto_card_loop(self):
        while not self._stopping:
            try:
                await self.auto_card_tick()
            except Exception as exc:
                print("auto card loop error:", type(exc).__name__)
            await asyncio.sleep(10)

    def runtime_summary(self, bot_id: str):
        rt = self.runtimes.get(bot_id)
        return {"connected": bool(rt and rt.bridge.connected)}

    async def stop_all(self):
        self._stopping = True
        if self._auto_card_task and not self._auto_card_task.done():
            self._auto_card_task.cancel()
            try:
                await self._auto_card_task
            except asyncio.CancelledError:
                pass
        all_ids = set(self.runtimes) | set(self.enrichment_jobs) | set(self.persona_tasks)
        for bot_id in list(all_ids):
            async with self.lock_for(bot_id):
                await self._stop_bot_unlocked(bot_id, update_db=False, cancel_all_jobs=True)


def create_app(
    reg: Registry,
    origin: str,
    *,
    api_tester=test_api_connection,
    napcat_client=None,
    auto_connect=True,
    admin_token="",
) -> FastAPI:
    napcat = napcat_client or NapCatWebUIClient()
    manager = BotManager(reg, napcat, auto_connect=auto_connect)
    expected_host = urlsplit(origin).netloc
    token_required = (admin_token or env_first("RELIC_ADMIN_TOKEN", "TUNER_ADMIN_TOKEN")).strip()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await manager.start_background()
        try:
            yield
        finally:
            await manager.stop_all()

    app = FastAPI(title="Relic Console", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.registry = reg
    app.state.manager = manager
    app.state.napcat = napcat

    @app.middleware("http")
    async def security_gate(request: Request, call_next):
        host = request.headers.get("host", "")
        if host != expected_host:
            return JSONResponse({"error": "Host 不匹配"}, status_code=403)
        path = request.url.path
        is_large = path.endswith(("/import/preview", "/import/apply", "/sticker/upload"))
        cl = request.headers.get("content-length")
        if cl and cl.isdigit():
            limit = MAX_IMPORT_BYTES if is_large else MAX_API_JSON_BYTES
            if int(cl) > limit:
                return JSONResponse({"error": "请求体积超出限制"}, status_code=413)
        if request.method in ("POST", "PUT", "DELETE"):
            req_origin = request.headers.get("origin")
            if req_origin is not None and req_origin != origin:
                return JSONResponse({"error": "Origin 不匹配"}, status_code=403)
            if request.headers.get("x-relic") != "1":
                return JSONResponse({"error": "缺少安全请求头"}, status_code=403)
        if token_required and path.startswith("/api/"):
            supplied = request.headers.get("x-admin-token", "").strip()
            if not hmac.compare_digest(supplied, token_required):
                return JSONResponse({"error": "未授权，请提供 X-Admin-Token"}, status_code=401)
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'"
        )
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    async def read_json(request: Request, *, max_bytes=MAX_API_JSON_BYTES):
        """Stream-read request body with hard peak-memory cap (handles chunked transfer encoding)."""
        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise HTTPException(status_code=413, detail="请求体积超出限制")
        if not buf:
            return {}
        try:
            body = json.loads(buf.decode("utf-8"))
        except Exception:
            raise HTTPException(status_code=400, detail="请求必须是 JSON 对象")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="请求必须是 JSON 对象")
        return body

    def get_panel(bot_id: str) -> Panel:
        try:
            return manager.get_panel_cached(bot_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="角色不存在")

    def enrichment_payload(bot_id: str, store: Panel):
        cfg = reg.get_api_config()
        vkey = vector_model_key(cfg.get("base_url", ""), cfg.get("embedding_model", ""))
        entry = reg.get(bot_id)
        job = manager.enrichment_jobs.get(bot_id)
        return dict(
            store.enrichment_status(vkey),
            auto_cards=bool(entry and entry["auto_cards_after"] is not None),
            auto_running=bool(job and job.auto_id is not None and job.running),
            running=bool(job and job.running),
            last_error=job.last_error if job else "",
        )

    @app.exception_handler(HTTPException)
    async def http_err_handler(_request: Request, exc: HTTPException):
        return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code)

    # ---- Static UI ----
    @app.get("/")
    async def index():
        return FileResponse(ROOT / "panel.html")

    @app.get("/ui.js")
    async def script():
        return FileResponse(ROOT / "panel.js", media_type="text/javascript")

    # ---- Overview & Shared API Config ----
    @app.get("/api/overview")
    async def overview():
        def _collect():
            api_pub = reg.api_config_public()
            bots = []
            for card in reg.cards():
                rt = manager.runtime_summary(card["bot_id"])
                try:
                    p = manager.get_panel_cached(card["bot_id"])
                    _, st = p.state()
                    batch_info = p.list_batches()
                    mem = p.get_persona_memory()
                    extra = {
                        "connected": rt["connected"],
                        "live_reply": st["live_reply"],
                        "enabled_group_count": len(st["enabled_groups"]),
                        "corpus_total": batch_info["total_pairs"],
                        "has_persona_memory": bool(mem.get("summary")),
                    }
                except Exception:
                    extra = {
                        "connected": rt["connected"],
                        "live_reply": False,
                        "enabled_group_count": 0,
                        "corpus_total": 0,
                        "has_persona_memory": False,
                    }
                bots.append({**card, **extra})
            return {"version": APP_VERSION, "bots": bots, "api": api_pub}

        return await asyncio.to_thread(_collect)

    @app.get("/api/api-config")
    async def get_api_config():
        return await asyncio.to_thread(reg.api_config_public)

    @app.post("/api/api-config")
    async def save_api_config(request: Request):
        body = await read_json(request)
        try:
            pub = await asyncio.to_thread(
                reg.save_api_config,
                body.get("base_url", ""),
                body.get("api_key"),
                body.get("chat_model", ""),
                body.get("vision_model", ""),
                body.get("embedding_model"),
                clear_key=bool(body.get("clear_key")),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return {"api": pub}

    @app.post("/api/api-config/test")
    async def test_api_config(request: Request):
        body = await read_json(request)
        current = await asyncio.to_thread(reg.get_api_config)
        provided_key = (body.get("api_key") or "").strip()
        provided_base = str(body.get("base_url") or "").strip()
        model = (body.get("chat_model") or current["chat_model"]).strip()
        if provided_key:
            if not provided_base:
                return JSONResponse({"error": "测试新 API Key 时必须明确填写 API Base URL"}, status_code=400)
            base_url, api_key = provided_base, provided_key
        else:
            base_url = provided_base if "base_url" in body else current["base_url"]
            if current["api_key"] and base_url and (
                not current["base_url"] or url_origin(base_url) != url_origin(current["base_url"])
            ):
                return JSONResponse(
                    {"error": "更换或首次指定 API 域名/端口时不能复用旧 Key，请先填写新的 API Key"},
                    status_code=400,
                )
            api_key = current["api_key"]
        if not (base_url and api_key and model):
            return JSONResponse({"error": "请先填写 Base URL、API Key 和对话模型名称"}, status_code=400)
        if not re.match(r"^https?://", base_url, re.IGNORECASE):
            return JSONResponse({"error": "Base URL 需以 http:// 或 https:// 开头"}, status_code=400)
        try:
            return await api_tester(base_url, api_key, model)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            detail = f"{type(exc).__name__} (HTTP {status})" if status else type(exc).__name__
            return JSONResponse({"error": f"接口测试失败：{detail}"}, status_code=502)

    # ---- Multi-Character Management ----
    @app.post("/api/bots")
    async def create_or_update_bot(request: Request):
        body = await read_json(request)
        bot_id = (body.get("bot_id") or "").strip()
        name = (body.get("name") or "").strip()
        ws_url = (body.get("ws_url") or "").strip()
        http_url = (body.get("http_url") or "").strip()
        access_token = body.get("access_token") or ""
        webui_url = (body.get("webui_url") or "").strip()
        webui_token = body.get("webui_token") or ""
        self_id = (body.get("self_id") or "").strip()
        owner = (body.get("owner") or "").strip() or None
        clear_owner = "owner" in body and owner is None
        if not isinstance(access_token, str) or len(access_token) > 256:
            return JSONResponse({"error": "Access Token 长度超出限制"}, status_code=400)
        if not isinstance(webui_token, str) or len(webui_token) > 256:
            return JSONResponse({"error": "WebUI Token 长度超出限制"}, status_code=400)
        if not bot_id:
            if self_id and re.fullmatch(r"[1-9][0-9]{4,14}", self_id):
                bot_id = "qq_" + self_id
            else:
                return JSONResponse({"error": "请填写角色 ID 或机器人 QQ 号"}, status_code=400)
        bot_id_norm = bot_id.strip().lower()
        async with manager.lock_for(bot_id_norm):
            try:
                bot_id = await asyncio.to_thread(
                    reg.register,
                    bot_id_norm,
                    name or bot_id_norm,
                    ws_url,
                    http_url=http_url,
                    access_token=access_token,
                    webui_url=webui_url,
                    webui_token=webui_token,
                    self_id=self_id,
                    owner=owner,
                    clear_owner=clear_owner,
                )
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            await manager._start_bot_unlocked(bot_id)
        return {"bot_id": bot_id}

    @app.post("/api/bots/{bot_id}/switch")
    async def switch_bot(bot_id: str, request: Request):
        body = await read_json(request)
        enabled = body.get("enabled")
        if not reg.get(bot_id) or type(enabled) is not bool:
            raise HTTPException(status_code=400, detail="参数无效")
        if enabled:
            await manager.start_bot(bot_id)
        else:
            await manager.stop_bot(bot_id, update_db=True)
        return {"ok": True}

    @app.delete("/api/bots/{bot_id}")
    async def delete_bot(bot_id: str):
        if not await manager.delete_bot(bot_id):
            raise HTTPException(status_code=404, detail="角色不存在")
        return {"ok": True}

    # ---- Per-Character State, Whitelist & Settings ----
    @app.get("/api/bots/{bot_id}/state")
    async def bot_state(bot_id: str):
        def _read():
            store = get_panel(bot_id)
            entry = reg.get(bot_id)
            if not entry:
                raise HTTPException(status_code=404, detail="角色不存在")
            rev, data = store.state()
            with store.db() as db:
                groups = dict(db.execute("SELECT chat, name FROM rooms ORDER BY name, chat"))
                assets = [
                    {"id": k, "time": ts}
                    for k, ts in db.execute("SELECT id, ts FROM assets ORDER BY ts DESC")
                ]
            bot_info = {
                "bot_id": entry["bot_id"],
                "name": entry["name"],
                "self_id": entry["self_id"],
                "ws_url": entry["ws_url"],
                "http_url": entry["http_url"],
                "webui_url": entry["webui_url"],
                "owner": entry["owner"] or "",
                "active": bool(entry["active"]),
                "status": entry["status"],
                "has_token": bool(entry["access_token"]),
                "has_webui_token": bool(entry["webui_token"]),
                **manager.runtime_summary(bot_id),
            }
            return {
                "bot": bot_info,
                "rev": rev,
                "state": data,
                "groups": groups,
                "assets": assets,
                "corpus": store.list_batches(),
                "persona_memory": store.get_persona_memory(),
                "enrichment": enrichment_payload(bot_id, store),
            }

        return await asyncio.to_thread(_read)

    @app.post("/api/bots/{bot_id}/save")
    async def save_state(bot_id: str, request: Request):
        body = await read_json(request)
        store = get_panel(bot_id)
        try:
            rev = await asyncio.to_thread(store.save, body.get("rev"), body.get("state"))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return {"rev": rev, "groups": await asyncio.to_thread(store.list_rooms)}

    @app.post("/api/bots/{bot_id}/groups/sync")
    async def sync_groups(bot_id: str):
        get_panel(bot_id)
        try:
            groups, synced = await manager.sync_groups(bot_id)
            return {"ok": True, "synced": synced, "groups": groups}
        except Exception as exc:
            return JSONResponse({"error": f"同步群列表失败：{type(exc).__name__}"}, status_code=502)

    # ---- NapCat WebUI Status & QR Login ----
    @app.get("/api/bots/{bot_id}/napcat/status")
    async def napcat_status(bot_id: str):
        entry = reg.get(bot_id)
        if not entry:
            raise HTTPException(status_code=404, detail="角色不存在")
        return await napcat.probe_status(
            webui_url=entry["webui_url"],
            webui_token=entry["webui_token"],
            http_url=entry["http_url"],
            access_token=entry["access_token"],
            cached_self_id=entry["self_id"],
        )

    @app.post("/api/bots/{bot_id}/napcat/refresh-qr")
    async def napcat_refresh_qr(bot_id: str):
        entry = reg.get(bot_id)
        if not entry:
            raise HTTPException(status_code=404, detail="角色不存在")
        try:
            return await napcat.refresh_qrcode(
                webui_url=entry["webui_url"],
                webui_token=entry["webui_token"],
                http_url=entry["http_url"],
                access_token=entry["access_token"],
                cached_self_id=entry["self_id"],
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.post("/api/bots/{bot_id}/napcat/quick-login")
    async def napcat_quick_login(bot_id: str, request: Request):
        body = await read_json(request)
        entry = reg.get(bot_id)
        if not entry:
            raise HTTPException(status_code=404, detail="角色不存在")
        try:
            return await napcat.quick_login(
                webui_url=entry["webui_url"],
                webui_token=entry["webui_token"],
                uin=body.get("uin", ""),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": f"快速登录失败：{type(exc).__name__}"}, status_code=502)

    @app.post("/api/bots/{bot_id}/napcat/config")
    async def napcat_config(bot_id: str, request: Request):
        body = await read_json(request)
        try:
            res = await asyncio.to_thread(
                reg.update_webui,
                bot_id,
                body.get("webui_url", ""),
                body.get("webui_token"),
                clear_token=bool(body.get("clear_token")),
            )
            return {"ok": True, **res}
        except KeyError:
            raise HTTPException(status_code=404, detail="角色不存在")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    # ---- Persona Memory ----
    @app.get("/api/bots/{bot_id}/persona-memory")
    async def get_persona_memory(bot_id: str):
        store = get_panel(bot_id)
        return await asyncio.to_thread(store.get_persona_memory)

    @app.post("/api/bots/{bot_id}/persona-memory/build")
    async def build_persona_memory_api(bot_id: str, request: Request):
        body = await read_json(request)
        try:
            sample_limit = min(max(int(body.get("sample_limit") or 480), 40), 800)
        except (TypeError, ValueError):
            return JSONResponse({"error": "抽样条数无效"}, status_code=400)

        async with manager.lock_for(bot_id):
            if not reg.get(bot_id):
                raise HTTPException(status_code=404, detail="角色不存在")
            store = get_panel(bot_id)
            cfg = reg.get_api_config()
            if not (cfg["base_url"] and cfg["api_key"] and cfg["chat_model"]):
                return JSONResponse({"error": "请先配置 API 地址、密钥和对话模型"}, status_code=400)

            epoch = manager.epoch_for(bot_id)

            async def _build():
                client = engine_mod.make_openai_client(cfg["api_key"], cfg["base_url"], timeout=45)
                try:
                    return await build_persona_memory(
                        store,
                        client,
                        cfg["chat_model"],
                        sample_limit=sample_limit,
                        should_save=lambda: manager.epoch_for(bot_id) == epoch and bool(reg.get(bot_id)),
                    )
                finally:
                    await client.close()

            task = asyncio.create_task(_build())
            manager.register_persona_task(bot_id, task)

        try:
            mem = await task
            return {"ok": True, "persona_memory": mem}
        except asyncio.CancelledError:
            return JSONResponse({"error": "角色已删除或任务已取消"}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": f"生成人物记忆失败：{type(exc).__name__}"}, status_code=502)

    # ---- Stickers (Opt-in) ----
    @app.get("/api/bots/{bot_id}/asset/{key}")
    async def get_asset(bot_id: str, key: str):
        store = get_panel(bot_id)
        rec = await asyncio.to_thread(store.get_asset, key)
        if not rec or not rec[4]:
            raise HTTPException(status_code=404, detail="资源不存在")
        stickers_root = (store.folder / "stickers").resolve()
        full_path = (stickers_root / rec[4]).resolve()
        if stickers_root not in full_path.parents or not full_path.is_file():
            raise HTTPException(status_code=404, detail="资源不存在")
        try:
            jpeg = await asyncio.to_thread(poster, full_path.read_bytes())
        except Exception:
            raise HTTPException(status_code=404, detail="图片无法解析")
        return Response(content=jpeg, media_type="image/jpeg")

    @app.post("/api/bots/{bot_id}/sticker/upload")
    async def upload_sticker(bot_id: str, request: Request):
        body = await read_json(request, max_bytes=MAX_IMPORT_BYTES)
        store = get_panel(bot_id)
        data_b64 = body.get("data_base64")
        if not isinstance(data_b64, str) or not data_b64:
            return JSONResponse({"error": "缺少图片数据"}, status_code=400)
        if "," in data_b64 and data_b64.startswith("data:"):
            data_b64 = data_b64.split(",", 1)[1]
        try:
            raw = base64.b64decode(data_b64, validate=True)
            asset_id, filename = await asyncio.to_thread(save_sticker_bytes, store.folder, raw)
        except Exception:
            return JSONResponse({"error": "图片格式无效或体积超过限制"}, status_code=400)
        await asyncio.to_thread(store.add_asset, asset_id, filename, "upload", int(time.time()), filename)
        return {"id": asset_id}

    # ---- Corpus Import & Semantic Enrichment ----
    @app.post("/api/bots/{bot_id}/import/preview")
    async def import_preview(bot_id: str, request: Request):
        body = await read_json(request, max_bytes=MAX_IMPORT_BYTES)
        get_panel(bot_id)
        content = body.get("content", "")
        fmt = body.get("format", "auto")
        filename = str(body.get("filename") or "")
        target_speaker = str(body.get("target_speaker") or "")
        if not isinstance(content, str) or not content.strip():
            return JSONResponse({"error": "请先粘贴聊天记录或选择文件"}, status_code=400)
        if len(content.encode("utf-8")) > MAX_IMPORT_TEXT_BYTES:
            return JSONResponse(
                {"error": "网页单次导入文本上限 10MB，更大文件请使用 ./start import"},
                status_code=413,
            )
        detected, records = await asyncio.to_thread(parse_chat_log, content, fmt, filename)
        if not records:
            return JSONResponse(
                {"error": "未能识别到有效聊天记录，请确认格式为 QQ 导出 TXT / JSON / JSONL / CSV"},
                status_code=400,
            )
        speaker_counts = Counter((r.speaker, r.user_id) for r in records)
        top_speakers = [
            {
                "label": f"{name} ({uid})" if uid else name,
                "name": name,
                "user_id": uid,
                "count": cnt,
            }
            for (name, uid), cnt in speaker_counts.most_common(15)
        ]
        pairs_all = extract_pairs(records, target_speakers=target_speaker, max_pairs=WEB_IMPORT_MAX_PAIRS + 1)
        corpus_mode = "pairs"
        if not pairs_all and is_solo_speaker_records(records):
            pairs_all = extract_solo_entries(
                records, target_speakers=target_speaker, max_entries=WEB_IMPORT_MAX_PAIRS + 1
            )
            corpus_mode = "solo"
        truncated = len(pairs_all) > WEB_IMPORT_MAX_PAIRS
        pairs = pairs_all[:WEB_IMPORT_MAX_PAIRS]
        return {
            "format": detected,
            "corpus_mode": corpus_mode,
            "record_count": len(records),
            "pair_count": len(pairs),
            "truncated": truncated,
            "max_web_pairs": WEB_IMPORT_MAX_PAIRS,
            "speakers": top_speakers,
            "sample_pairs": [{"trigger": t, "reply": r, "speaker": sp} for t, r, sp, _ in pairs[:12]],
        }

    @app.post("/api/bots/{bot_id}/import/apply")
    async def import_apply(bot_id: str, request: Request):
        body = await read_json(request, max_bytes=MAX_IMPORT_BYTES)
        store = get_panel(bot_id)
        content = body.get("content", "")
        fmt = body.get("format", "auto")
        filename = str(body.get("filename") or "聊天记录")
        target_speaker = str(body.get("target_speaker") or "").strip()
        if not isinstance(content, str) or not content.strip():
            return JSONResponse({"error": "请先粘贴聊天记录或选择文件"}, status_code=400)
        if len(content.encode("utf-8")) > MAX_IMPORT_TEXT_BYTES:
            return JSONResponse(
                {"error": "网页单次导入文本上限 10MB，更大文件请使用 ./start import"},
                status_code=413,
            )
        detected, records = await asyncio.to_thread(parse_chat_log, content, fmt, filename)
        if not records:
            return JSONResponse({"error": "未解析出有效聊天记录"}, status_code=400)
        pairs_all = extract_pairs(records, target_speakers=target_speaker, max_pairs=WEB_IMPORT_MAX_PAIRS + 1)
        corpus_mode = "pairs"
        if not pairs_all and is_solo_speaker_records(records):
            pairs_all = extract_solo_entries(
                records, target_speakers=target_speaker, max_entries=WEB_IMPORT_MAX_PAIRS + 1
            )
            corpus_mode = "solo"
        truncated = len(pairs_all) > WEB_IMPORT_MAX_PAIRS
        pairs = pairs_all[:WEB_IMPORT_MAX_PAIRS]
        if not pairs:
            return JSONResponse(
                {"error": "筛选后没有可导入的有效原话（可清空目标发言人或检查内容）"},
                status_code=400,
            )
        batch_name = Path(filename).name[:60] if filename else "手动粘贴"
        batch_id, pairs_added = await asyncio.to_thread(
            store.apply_import_atomic, batch_name, detected, pairs, target_speaker
        )
        return {
            "ok": True,
            "format": detected,
            "corpus_mode": corpus_mode,
            "batch_id": batch_id,
            "pairs_added": pairs_added,
            "truncated": truncated,
            "max_web_pairs": WEB_IMPORT_MAX_PAIRS,
            "corpus": await asyncio.to_thread(store.list_batches),
        }

    @app.post("/api/bots/{bot_id}/corpus/delete")
    async def delete_corpus_batch(bot_id: str, request: Request):
        body = await read_json(request)
        store = get_panel(bot_id)
        batch_id = body.get("batch_id")
        if not isinstance(batch_id, str) or not batch_id:
            return JSONResponse({"error": "缺少批次 ID"}, status_code=400)
        if not await asyncio.to_thread(store.delete_batch, batch_id):
            return JSONResponse({"error": "未找到该导入批次"}, status_code=404)
        return {"ok": True, "corpus": await asyncio.to_thread(store.list_batches)}

    @app.get("/api/bots/{bot_id}/corpus/enrich")
    async def get_enrichment(bot_id: str):
        store = get_panel(bot_id)
        return await asyncio.to_thread(enrichment_payload, bot_id, store)

    @app.post("/api/bots/{bot_id}/corpus/enrich/auto")
    async def set_auto_cards(bot_id: str, request: Request):
        body = await read_json(request)
        enabled = body.get("enabled")
        if type(enabled) is not bool:
            return JSONResponse({"error": "自动标注设置无效"}, status_code=400)
        async with manager.lock_for(bot_id):
            if not reg.get(bot_id):
                raise HTTPException(status_code=404, detail="角色不存在")
            store = get_panel(bot_id)
            await asyncio.to_thread(reg.set_auto_cards, bot_id, enabled)
            job = manager.enrichment_jobs.get(bot_id)
            if not enabled and job and job.auto_id is not None and job.running:
                job.cancel()
            return {"ok": True, **(await asyncio.to_thread(enrichment_payload, bot_id, store))}

    @app.post("/api/bots/{bot_id}/corpus/enrich")
    async def start_enrichment(bot_id: str, request: Request):
        body = await read_json(request)
        cards, vectors = body.get("do_cards", False), body.get("do_vectors", False)
        batch_id, limit = body.get("batch_id", ""), body.get("limit", 200)
        if type(cards) is not bool or type(vectors) is not bool or not (cards or vectors):
            return JSONResponse({"error": "请选择语义卡片或向量增强"}, status_code=400)
        if type(limit) is not int or not 1 <= limit <= WEB_IMPORT_MAX_PAIRS:
            return JSONResponse({"error": "单次增强条数需为 1–20000 的整数"}, status_code=400)
        if not isinstance(batch_id, str):
            return JSONResponse({"error": "批次 ID 格式有误"}, status_code=400)

        async with manager.lock_for(bot_id):
            if not reg.get(bot_id):
                raise HTTPException(status_code=404, detail="角色不存在")
            store = get_panel(bot_id)
            cfg = reg.get_api_config()
            if (
                not (cfg["base_url"] and cfg["api_key"])
                or (cards and not cfg["chat_model"])
                or (vectors and not cfg["embedding_model"])
            ):
                return JSONResponse({"error": "请先配置 API 地址、密钥和所需的对话或向量模型"}, status_code=400)
            if batch_id:
                batches = (await asyncio.to_thread(store.list_batches))["batches"]
                if not any(b["id"] == batch_id for b in batches):
                    return JSONResponse({"error": "未找到该导入批次"}, status_code=404)
            existing = manager.enrichment_jobs.get(bot_id)
            if existing and existing.running:
                return JSONResponse({"error": "该角色正在增强语料"}, status_code=409)
            job = manager.enrichment_jobs[bot_id] = EnrichmentJob()
            epoch = manager.epoch_for(bot_id)
            job.start(
                store,
                cfg,
                dict(do_cards=cards, do_vectors=vectors, batch_id=batch_id, limit=limit),
                should_save=lambda ep=epoch, bid=bot_id: manager.epoch_for(bid) == ep and bool(reg.get(bid)),
            )
            return {"ok": True, **(await asyncio.to_thread(enrichment_payload, bot_id, store))}

    @app.post("/api/bots/{bot_id}/corpus/enrich/stop")
    async def stop_enrichment(bot_id: str):
        async with manager.lock_for(bot_id):
            job = manager.enrichment_jobs.get(bot_id)
            if job and job.running:
                job.cancel()
            if not reg.get(bot_id):
                return {"ok": True, "running": False, "total": 0, "cards_done": 0, "vectors_done": 0, "last_error": ""}
            return {"ok": True, **(await asyncio.to_thread(enrichment_payload, bot_id, get_panel(bot_id)))}

    # ---- Live Simulator ----
    @app.post("/api/bots/{bot_id}/simulate")
    async def simulate(bot_id: str, request: Request):
        body = await read_json(request)
        store = get_panel(bot_id)
        message = str(body.get("message") or "").strip()
        if not message or len(message) > 500:
            return JSONResponse({"error": "请输入 1-500 字的模拟消息"}, status_code=400)
        direct = bool(body.get("direct", True))
        use_model = body.get("use_model", True) is True
        history = body.get("history")
        quoted = body.get("quoted_message")
        quoted_message = None
        rows = []
        if isinstance(quoted, list) and len(quoted) == 2 and str(quoted[1]).strip():
            quoted_message = (str(quoted[0])[:20] or "群友", str(quoted[1]).strip()[:1200])
        if isinstance(history, list):
            for idx, item in enumerate(history[-24:]):
                if isinstance(item, list) and len(item) == 2:
                    rows.append((f"sim_h{idx}", str(item[0])[:20], str(item[1])[:300]))
        rows.append(("sim_cur", OWNER_SPEAKER, message))

        cfg = await asyncio.to_thread(store.snapshot, "sim")
        bot_card = reg.get(bot_id)
        bot_name = bot_card["name"] if bot_card else "Relic"
        provider = reg.get_api_config if use_model else (lambda: {})
        eng = Engine(bot_name, provider)
        try:
            attempted = bool(eng.model)
            corpus_hits, meta = await search_corpus_for_rows(
                store, rows, eng, direct, cfg, "sim", quoted_message=quoted_message
            )
            action = await eng.decide(
                rows,
                direct,
                config=cfg,
                corpus_hits=corpus_hits,
                options={"reply"},
                quoted_message=quoted_message,
            )
        finally:
            await eng.close()
        via = action.get("via", "local")
        used_model = via == "model"
        return {
            "action": action,
            "used_model": used_model,
            "unavailable": bool(attempted and via == "unavailable"),
            "fallback": bool(attempted and via == "local"),
            "corpus_hits": corpus_hits[:5],
            "retrieval_meta": meta,
        }

    return app


def cli_import(reg, bot_id, file_path, speaker="", mode="auto", offline_dir=""):
    path = Path(file_path)
    if not path.is_file():
        sys.exit(f"找不到文件：{path}")
    store = Panel(Path(offline_dir)) if offline_dir else reg.panel(bot_id)
    raw = path.read_text(encoding="utf-8", errors="replace")
    detected, records = parse_chat_log(raw, fmt="auto", filename=path.name)
    if not records:
        sys.exit("未解析到有效聊天记录")
    if mode == "solo" or (mode == "auto" and is_solo_speaker_records(records)):
        pairs, stats = extract_solo_entries_with_stats(records, target_speakers=speaker, max_entries=None)
        used_mode = "solo"
    else:
        pairs = extract_pairs(records, target_speakers=speaker, max_pairs=None)
        stats = None
        used_mode = "pairs"
    batch_id, pairs_added = store.apply_import_atomic(path.name, detected, pairs, target_speaker=speaker)
    extra = (
        f"，过滤={stats['filtered_total']}({stats['filtered_reasons']})，批内去重={stats['duplicate_count']}"
        if stats
        else ""
    )
    print(
        f"导入完成（模式={used_mode}，全量无截断）：格式={detected}，原始消息={len(records)}，"
        f"入库样本={pairs_added}{extra}，批次={batch_id or '-'}"
    )


def main():
    os.umask(0o077)
    load_dotenv(ROOT / ".env", interpolate=False)
    parser = argparse.ArgumentParser(description="Relic · 纯原话多角色 QQ 记忆体控制台")
    sub = parser.add_subparsers(dest="command")

    p_run = sub.add_parser("run", help="启动 Relic 管理台与所有已启用的 QQ 角色")
    p_run.add_argument("--no-open", action="store_true", help="只打印地址，不自动打开浏览器")

    sub.add_parser("test", help="运行离线单元测试")

    p_imp = sub.add_parser("import", help="命令行导入大体积 QQ 聊天记录文件")
    p_imp.add_argument("bot_id", help="目标角色 ID（配合 --offline-dir 可写独立离线目录）")
    p_imp.add_argument("file", help="聊天记录文件路径（TXT/JSON/JSONL/CSV）")
    p_imp.add_argument("--speaker", default="", help="重点模仿的昵称或 QQ 号（逗号分隔，可留空）")
    p_imp.add_argument("--mode", choices=["auto", "pairs", "solo"], default="auto", help="导入模式")
    p_imp.add_argument("--offline-dir", default="", help="独立未联网本地语料库目录")

    p_prof = sub.add_parser("profile", help="根据语料库提炼并写入本地人物记忆档案")
    p_prof.add_argument("bot_id", help="目标角色 ID（例如 qq_main）")
    p_prof.add_argument("--samples", type=int, default=480, help="抽样发言条数（默认 480）")

    argv = sys.argv[1:]
    if not argv or argv[0].startswith("-"):
        argv = ["run", *argv]
    args = parser.parse_args(argv)

    if args.command == "test":
        os.execv(sys.executable, [sys.executable, "-m", "unittest", "discover", "-v"])

    port = int(env_first("RELIC_PORT", "TUNER_PORT", default="18785"))
    origin = env_first("RELIC_ORIGIN", "TUNER_ORIGIN", default=f"http://127.0.0.1:{port}").rstrip("/")
    if not (
        origin == f"http://127.0.0.1:{port}"
        or re.fullmatch(r"https://[a-zA-Z0-9.-]+(:\d+)?", origin)
    ):
        sys.exit("RELIC_ORIGIN 应为不含路径的独立 HTTPS 域名")

    if args.command == "import" and args.offline_dir:
        cli_import(None, args.bot_id, args.file, args.speaker, mode=args.mode, offline_dir=args.offline_dir)
        return

    reg = Registry(ROOT / "data")
    if args.command == "import":
        cli_import(reg, args.bot_id, args.file, args.speaker, mode=args.mode)
        return
    if args.command == "profile":
        cfg = reg.get_api_config()
        if not (cfg["base_url"] and cfg["api_key"] and cfg["chat_model"]):
            sys.exit("请先在面板或 .env 中配置 API Base URL、API Key 和对话模型")
        store = reg.panel(args.bot_id)

        async def _cli_profile():
            client = engine_mod.make_openai_client(cfg["api_key"], cfg["base_url"], timeout=60)
            try:
                return await build_persona_memory(
                    store, client, cfg["chat_model"], sample_limit=args.samples
                )
            finally:
                await client.close()

        mem = asyncio.run(_cli_profile())
        print(
            f"人物记忆已写入 {store.folder / 'persona_memory.md'} 与 panel.db "
            f"（抽样 {mem['sample_count']}/{mem['corpus_total']} 条，特征 {len(mem['traits'])} 个，"
            f"兴趣 {len(mem['interests'])} 个，表达习惯 {len(mem['catchphrases'])} 个）"
        )
        return

    lock = (reg.folder / "server.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"Relic 服务已在运行，直接打开 {origin}")

    app = create_app(reg, origin)
    print(f"Relic 已启动：{origin}")
    if sys.stdout.isatty() and not getattr(args, "no_open", False) and (
        sys.platform == "darwin" or os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")
    ):
        webbrowser.open(origin)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
