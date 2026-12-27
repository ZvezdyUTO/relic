"""One ACP process per enabled harness, with independently serialized chat sessions."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from relic.domain.harness import HarnessEntry, validate_harness_config, validate_harness_entry
from relic.domain.inference import (
    BackendTimeoutError, InferenceError, InferenceRequest, InferenceResponse, QuotaExceededError,
    RouteTarget, ToolCallRejectedError, compute_system_digest, render_full_prompt_text, render_user_text,
)
from relic.providers.acp_client import AcpConnection


def _error_summary(exc: BaseException) -> str:
    return str(exc) if isinstance(exc, InferenceError) else type(exc).__name__


@dataclass
class _HarnessRuntime:
    cfg: HarnessEntry
    conn: AcpConnection | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    status: str = "offline"
    started_at: float = 0
    last_error: str = ""
    stats: dict[str, int] = field(default_factory=lambda: dict(tool_rejections=0, timeouts=0, quota_errors=0))

    def rejected(self, session_id: str) -> None:
        self.stats["tool_rejections"] += 1

    def snapshot(self) -> dict:
        conn = self.conn
        alive = conn and conn.alive
        return {
            "id": self.cfg["id"], "name": self.cfg["name"],
            "status": "offline" if self.status == "connected" and not alive else self.status,
            "pid": conn.process.pid if alive else None, "started_at": self.started_at,
            "agent_info": conn.agent_info if conn else {}, "capabilities": conn.capabilities if conn else {},
            "catalog": dict(conn.catalog) if conn else {}, "last_error": self.last_error,
            "stats": dict(self.stats),
        }


@dataclass
class _Session:
    session_key: str
    harness_id: str
    bot_id: str
    bot_name: str
    chat_key: str
    max_turns: int
    store: str
    acp_session_id: str = ""
    system_digest: str = ""
    model: str = ""
    effort: str = ""
    turns: int = 0
    sent_avoid: set[str] | None = None
    resumed: bool = False
    state: str = "idle"
    detail: str = ""
    last_latency_ms: int = 0
    last_used: float = field(default_factory=time.time)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    conn: AcpConnection | None = None

    def snapshot(self) -> dict:
        return {
            "session_key": self.session_key, "harness_id": self.harness_id,
            "bot_id": self.bot_id, "bot_name": self.bot_name, "chat_key": self.chat_key,
            "conv_id_short": self.acp_session_id[:8], "alive": bool(self.conn and self.conn.alive),
            "model": self.model, "effort": self.effort, "turns": self.turns, "max_turns": self.max_turns,
            "resumed": self.resumed, "state": self.state, "detail": self.detail,
            "last_latency_ms": self.last_latency_ms, "last_used": self.last_used,
        }


def _store_entry(path: str, key: str, update: dict | None = None) -> dict:
    file = Path(path)
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if update is None:
        return data.get(key) or {}
    if update:
        data[key] = update
    else:
        data.pop(key, None)
    file.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=file.parent, delete=False, encoding="utf-8") as tmp:
        try:
            json.dump(data, tmp)
            tmp.flush()
            os.replace(tmp.name, file)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return update


class AcpHarnessPool:
    def __init__(self, cfg: dict | None = None, *, on_event: Callable[[dict], None] | None = None) -> None:
        self.on_event = on_event
        self._runtimes: dict[str, _HarnessRuntime] = {}
        self._sessions: dict[tuple[str, str], _Session] = {}
        self._store_lock = asyncio.Lock()
        self._config = validate_harness_config(cfg) if cfg else None
        if self._config:
            for entry in self._config["harnesses"]:
                if entry["enabled"]:
                    self._runtimes[entry["id"]] = _HarnessRuntime(entry)

    def _emit(self, kind: str, **payload: Any) -> None:
        if self.on_event:
            self.on_event({"type": kind, **payload})

    def _state(self, session: _Session, state: str, detail: str = "") -> None:
        session.state, session.detail = state, detail
        self._emit("session", **session.snapshot())

    def supports_image(self, harness_id: str) -> bool:
        rt = self._runtimes.get(harness_id)
        # The first image-bearing turn can precede initialize. Recheck before serializing.
        return not rt or not rt.conn or not rt.conn.alive or rt.conn.capabilities["image"]

    def runtime_snapshot(self) -> dict:
        return {"harnesses": [rt.snapshot() for rt in self._runtimes.values()],
                "active_sessions": [s.snapshot() for s in self._sessions.values()]}

    async def _connect(self, rt: _HarnessRuntime) -> AcpConnection:
        async with rt.lock:
            if rt.conn and rt.conn.alive:
                return rt.conn
            if rt.conn:
                await rt.conn.close()
            rt.status = "starting"
            self._emit("harness", **rt.snapshot())
            conn = AcpConnection(rt.cfg, on_permission_rejected=rt.rejected)
            try:
                await conn.start()
                await conn.discover_catalog()
            except BaseException as exc:
                rt.status, rt.last_error = "degraded", _error_summary(exc)
                await conn.close()
                self._emit("harness", **rt.snapshot())
                raise
            rt.conn = conn
            rt.status, rt.last_error, rt.started_at = "connected", "", time.time()
            self._emit("harness", **rt.snapshot())
            return conn

    async def probe_harness(self, cfg: dict) -> dict:
        if "harnesses" in cfg:
            entries = validate_harness_config(cfg)["harnesses"]
            if not entries:
                raise ValueError("请选择 Harness")
            cfg = entries[0]
        entry = validate_harness_entry(cfg)
        if not entry["command"]:
            raise ValueError("请填写命令")
        start = time.monotonic()
        conn = AcpConnection(entry)
        try:
            async with asyncio.timeout(30):
                await conn.start()
                catalog = await conn.discover_catalog()
            return {"ok": True, "agent_info": conn.agent_info, "capabilities": conn.capabilities,
                    "catalog": catalog, "resolved_binary": shutil.which(entry["command"]) or "",
                    "latency_ms": int((time.monotonic() - start) * 1000)}
        except Exception as exc:
            return {"ok": False, "error": _error_summary(exc)}
        finally:
            await conn.close()

    async def refresh_harness(self, harness_id: str) -> dict:
        rt = self._runtimes[harness_id]
        async with asyncio.timeout(30):
            if rt.conn and rt.conn.alive:
                await rt.conn.discover_catalog()
            else:
                await self._connect(rt)
        self._emit("harness", **rt.snapshot())
        return rt.snapshot()

    async def model_efforts(self, harness_id: str, model_id: str) -> list[dict]:
        rt = self._runtimes[harness_id]
        async with asyncio.timeout(30):
            conn = await self._connect(rt)
            cache = conn.catalog["efforts_by_model"]
            if model_id in cache:
                return cache[model_id]
            if not model_id:
                return conn.catalog["efforts"]
            sid = (await conn.create_session(conn.cwd))["sessionId"]
            try:
                await conn.set_config_option(sid, conn.catalog["model_config_id"], model_id)
                return cache.setdefault(model_id, [])
            finally:
                await conn.close_session(sid)

    async def apply_config_hot(self, new_cfg: dict) -> None:
        if self._config == new_cfg:
            return
        self._config = validate_harness_config(new_cfg)
        enabled = {h["id"]: h for h in self._config["harnesses"] if h["enabled"]}
        retired = []
        for hid, rt in list(self._runtimes.items()):
            entry = enabled.get(hid)
            if entry and all(rt.cfg[k] == entry[k] for k in ("command", "args", "transport", "session_mode")):
                rt.cfg = entry
                continue
            retired.append(self._runtimes.pop(hid))
        for hid, entry in enabled.items():
            if hid not in self._runtimes:
                self._runtimes[hid] = _HarnessRuntime(entry)
        for rt in retired:
            await self._retire(rt)
        self._emit("config", harness_ids=list(enabled))

    async def _retire(self, rt: _HarnessRuntime) -> None:
        async with rt.lock:
            if rt.conn:
                await rt.conn.close()
            for key, session in list(self._sessions.items()):
                if session.harness_id == rt.cfg["id"] and session.conn is rt.conn:
                    self._sessions.pop(key)
            self._emit("harness", id=rt.cfg["id"], status="offline")

    async def _store(self, s: _Session, update: dict | None = None) -> dict:
        if not s.store:
            return {}
        async with self._store_lock:
            try:
                return await asyncio.to_thread(_store_entry, s.store, f"{s.harness_id}:{s.session_key}", update)
            except OSError:
                return {}

    async def _prepare(self, s: _Session, conn: AcpConnection, req: InferenceRequest) -> None:
        digest = req.system_digest or compute_system_digest(req.system_instruction, req.corpus_block)
        if s.conn is conn and s.acp_session_id and digest == s.system_digest and s.turns < s.max_turns:
            return
        if s.acp_session_id and s.conn is conn:
            await self._discard(s)
        s.conn, s.system_digest = conn, digest
        s.sent_avoid = None
        s.resumed, s.turns, s.model, s.effort, s.acp_session_id = False, 0, "", "", ""
        if conn.capabilities["resume"] and s.store:
            saved = await self._store(s)
            if (isinstance(saved, dict) and saved.get("system_digest") == digest
                    and type(saved.get("turns")) is int and 0 < saved["turns"] < s.max_turns
                    and saved.get("acp_session_id")):
                try:
                    await conn.resume_session(saved["acp_session_id"], conn.cwd)
                except InferenceError:
                    await self._store(s, {})
                else:
                    s.acp_session_id, s.resumed, s.turns = saved["acp_session_id"], True, saved["turns"]
                    s.model, s.effort = saved.get("model", ""), saved.get("effort", "")
                    return
        s.acp_session_id = (await conn.create_session(conn.cwd))["sessionId"]

    async def _discard(self, s: _Session) -> None:
        if s.conn and s.acp_session_id:
            await s.conn.close_session(s.acp_session_id)
        s.acp_session_id = ""
        await self._store(s, {})

    async def _evict(self, rt: _HarnessRuntime, current: _Session) -> None:
        sessions = [s for s in self._sessions.values() if s.harness_id == current.harness_id]
        idle = sorted((s for s in sessions if s is not current and not s.lock.locked()), key=lambda s: s.last_used)
        evicted = []
        for s in idle:
            if len(sessions) - len(evicted) <= rt.cfg["max_sessions"] and time.time() - s.last_used < rt.cfg["session_idle_sec"]:
                break
            self._sessions.pop((s.session_key, s.harness_id))
            evicted.append(s)
        for s in evicted:
            await self._discard(s)
            self._emit("session_closed", session_key=s.session_key, harness_id=s.harness_id)

    async def infer(
        self, target: RouteTarget, req: InferenceRequest, *, on_progress: Callable[[str], None] | None = None,
    ) -> InferenceResponse:
        hid = target.backend.removeprefix("acp:")
        rt = self._runtimes.get(hid)
        if not rt:
            raise InferenceError("ACP harness unavailable")
        persistent = bool(req.session_key and rt.cfg["session_mode"] == "persistent")
        key = (req.session_key, hid)
        s = self._sessions.get(key) if persistent else None
        if s is None:
            s = _Session(req.session_key, hid, req.bot_id, req.bot_name, req.chat_key,
                         rt.cfg["session_max_turns"], req.session_store_path if persistent else "")
            if persistent:
                self._sessions[key] = s
        async with s.lock:
            start = time.monotonic()
            s.max_turns = rt.cfg["session_max_turns"]
            self._state(s, "loading")
            try:
                async with asyncio.timeout(min(req.timeout, target.timeout)):
                    conn = await self._connect(rt)
                    if persistent:
                        await self._evict(rt, s)
                        if time.time() - s.last_used >= rt.cfg["session_idle_sec"]:
                            await self._discard(s)
                    await self._prepare(s, conn, req)
                    for name in ("model", "effort"):
                        if name == "effort" and not conn.catalog.get("effort_config_id"):
                            continue
                        value = getattr(target, name) or conn.defaults.get(name, "")
                        if value and value != getattr(s, name):
                            cid = conn.catalog[name + "_config_id"]
                            await conn.set_config_option(s.acp_session_id, cid, value)
                            setattr(s, name, value)
                    reply = await self._prompt(s, target, req, on_progress)
                    rt.status, rt.last_error = "connected", ""
                    return reply
            except (TimeoutError, BackendTimeoutError) as exc:
                rt.stats["timeouts"] += 1
                raise BackendTimeoutError("ACP timed out") from exc
            except QuotaExceededError:
                rt.stats["quota_errors"] += 1
                raise
            except (asyncio.CancelledError, ToolCallRejectedError):
                raise
            except Exception as exc:
                rt.status, rt.last_error = "degraded", _error_summary(exc)
                if isinstance(exc, InferenceError):
                    raise
                raise InferenceError(type(exc).__name__) from exc
            finally:
                if not persistent:
                    await self._discard(s)
                s.last_latency_ms = int((time.monotonic() - start) * 1000)
                s.last_used = time.time()
                self._state(s, "idle")
                self._emit("harness", **rt.snapshot())

    async def _prompt(self, s: _Session, target: RouteTarget, req: InferenceRequest, progress) -> InferenceResponse:
        if req.images and not (target.supports_image and s.conn.capabilities["image"]):
            req = replace(req, images=())
        if s.turns:
            # Expiry, policy edits and resumed sessions can invalidate earlier exclusions.
            if s.sent_avoid is None or not s.sent_avoid.issubset(req.avoid_lines):
                text = "此前的避重清单已失效，本轮只以本次列出的清单为准，未列出时清单为空。\n" + render_user_text(req)
            else:
                delta = [line for line in req.avoid_lines if line not in s.sent_avoid]
                text = render_user_text(req, avoid_lines=delta, followup=True)
        else:
            text = render_full_prompt_text(req)
        blocks = [{"type": "text", "text": text}]
        blocks.extend({"type": "image", "data": base64.b64encode(img.data).decode(), "mimeType": img.mime_type}
                      for img in req.images)

        last_sent = time.monotonic()

        def update(detail: str) -> None:
            nonlocal last_sent
            state = "thinking" if "思考" in detail else "generating"
            now = time.monotonic()
            if state != s.state or now - last_sent >= 0.3:
                self._state(s, state, detail)
                last_sent = now
            if progress:
                progress(detail)

        self._state(s, "thinking")
        reply = await s.conn.prompt(s.acp_session_id, blocks, req.timeout, update, allow_tools=req.allow_tools)
        s.turns += 1
        s.sent_avoid = set(req.avoid_lines)
        if s.store and s.conn.capabilities["resume"]:
            await self._store(s, {"acp_session_id": s.acp_session_id, "system_digest": s.system_digest,
                                  "turns": s.turns, "model": s.model, "effort": s.effort})
        return InferenceResponse(reply, s.model, s.effort, target.backend, s.acp_session_id)

    async def cancel_session(self, session_key: str, harness_id: str) -> bool:
        s = self._sessions.get((session_key, harness_id))
        if not s or not s.conn or s.state not in ("thinking", "generating"):
            return False
        self._state(s, "cancelling")
        await s.conn.cancel(s.acp_session_id)
        return True

    async def close_session(self, session_key: str, harness_id: str) -> bool:
        key = (session_key, harness_id)
        s = self._sessions.get(key)
        if not s:
            return False
        await self.cancel_session(*key)
        async with s.lock:
            if self._sessions.get(key) is not s:
                return False
            self._sessions.pop(key)
            await self._discard(s)
            self._emit("session_closed", session_key=session_key, harness_id=harness_id)
            return True

    async def close_all_sessions(self) -> int:
        return sum(await asyncio.gather(*(self.close_session(*key) for key in list(self._sessions))))

    async def close(self) -> None:
        # Shutdown preserves completed handles for session/resume across restarts.
        await asyncio.gather(*(self._retire(rt) for rt in self._runtimes.values()))
        self._config = None
        self._runtimes.clear()
        self._sessions.clear()
