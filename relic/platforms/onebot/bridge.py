"""Forward OneBot v11 WebSocket client + HTTP fallback RPC with same-origin redirect guard."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Callable

import httpx
from websockets.asyncio.client import connect as ws_client_connect
from websockets.exceptions import SecurityError

from relic.observability.logger import get_logger
from relic.storage.registry_repo import url_origin

log = get_logger("platforms.onebot.bridge")


class _SameOriginWSConnect(ws_client_connect):
    """Block cross-origin WebSocket redirects so bearer tokens never leak."""

    def process_redirect(self, exc: Any) -> Any:
        res = super().process_redirect(exc)
        if isinstance(res, str) and url_origin(res) != url_origin(self.uri):
            return SecurityError("cross-origin WebSocket redirect blocked")
        return res


class OneBotBridge:
    """Forward OneBot v11 WebSocket client + HTTP fallback RPC."""

    def __init__(
        self,
        ws_url: str,
        *,
        http_url: str = "",
        access_token: str = "",
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_connected: Callable[[], Any] | None = None,
        verify_connection: Callable[[Callable[..., Any]], Any] | None = None,
    ) -> None:
        self.ws_url = ws_url
        self.http_url = http_url.rstrip("/") if http_url else ""
        self.access_token = access_token or ""
        self.on_event = on_event
        self.on_status = on_status
        self.on_connected = on_connected
        self.verify_connection = verify_connection
        self._ws: Any = None
        self._conn_pending: dict[Any, dict[str, asyncio.Future[Any]]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def _spawn_bg(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        return task

    @property
    def connected(self) -> bool:
        return self._ws is not None

    def nudge_reconnect(self) -> None:
        if not self.connected and not self._stop.is_set():
            self._wake.set()

    async def initial_online(self) -> bool | None:
        # Only the verified socket can attest to its account. Never fall back to HTTP here.
        ws = self._ws
        if ws is None or ws not in self._conn_pending:
            return None
        try:
            result = await self._call_on_ws(ws, self._conn_pending[ws], "get_status", timeout=3.0)
        except Exception as exc:
            log.debug("initial OneBot status unavailable: %s", type(exc).__name__)
            return None
        online = result.get("online") if isinstance(result, dict) else None
        return online if self._ws is ws and isinstance(online, bool) else None

    def _set_status(self, text: str) -> None:
        if self.on_status:
            try:
                self.on_status(text)
            except Exception:
                pass

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.access_token}"} if self.access_token else {}

    async def _call_on_ws(
        self,
        ws: Any,
        pending: dict[str, asyncio.Future[Any]],
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> Any:
        echo = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        pending[echo] = fut
        try:
            await ws.send(json.dumps({"action": action, "params": params or {}, "echo": echo}))
            resp = await asyncio.wait_for(fut, timeout=timeout)
            if isinstance(resp, dict) and resp.get("status") in ("ok", "async"):
                return resp.get("data")
            retcode = resp.get("retcode") if isinstance(resp, dict) else None
            raise RuntimeError(f"OneBot API {action} failed ({retcode})")
        finally:
            pending.pop(echo, None)

    async def _call_http(
        self, action: str, params: dict[str, Any] | None = None, timeout: float = 15.0
    ) -> Any:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            r = await client.post(
                f"{self.http_url}/{action}",
                json=params or {},
                headers=self._headers(),
            )
            r.raise_for_status()
            resp = r.json()
            if isinstance(resp, dict) and resp.get("status") in ("ok", "async"):
                return resp.get("data")
            retcode = resp.get("retcode") if isinstance(resp, dict) else None
            raise RuntimeError(f"OneBot HTTP API {action} failed ({retcode})")

    async def call_api(
        self, action: str, params: dict[str, Any] | None = None, timeout: float = 15.0
    ) -> Any:
        params = params or {}
        ws = self._ws
        if ws is not None:
            pending = self._conn_pending.get(ws)
            if pending is not None:
                return await self._call_on_ws(ws, pending, action, params, timeout=timeout)
        if self.http_url:
            if self.verify_connection is not None and action != "get_login_info":
                ok = await self.verify_connection(self._call_http)
                if not ok:
                    raise PermissionError("OneBot HTTP QQ 账号校验失败")
            return await self._call_http(action, params, timeout=timeout)
        raise ConnectionError("OneBot WebSocket 尚未连接")

    async def _handle_ws(self, ws: Any) -> None:
        pending: dict[str, asyncio.Future[Any]] = {}
        self._conn_pending[ws] = pending
        verified = self.verify_connection is None
        buffered_events: list[dict[str, Any]] = []

        async def _run_verify() -> None:
            nonlocal verified

            async def probe(action: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> Any:
                return await self._call_on_ws(ws, pending, action, params, timeout=timeout)

            try:
                assert self.verify_connection is not None
                ok = await self.verify_connection(probe)
            except Exception as exc:
                log.warning("connection verification error: %s", type(exc).__name__)
                ok = False
            if not ok or self._stop.is_set():
                try:
                    await ws.close(1008, "identity mismatch")
                except Exception:
                    pass
                return
            prev = self._ws
            self._ws = ws
            self._wake.clear()
            if prev is not None and prev is not ws:
                try:
                    await prev.close(1000, "replaced")
                except Exception:
                    pass
            if self._ws is not ws or self._stop.is_set():
                return
            self._set_status("已连接")
            if self.on_connected and not self._stop.is_set():
                self._spawn_bg(self._safe_on_connected())
            if self.on_event and not self._stop.is_set():
                while buffered_events:
                    if self._ws is not ws or self._stop.is_set():
                        break
                    ev = buffered_events.pop(0)
                    try:
                        self.on_event(ev)
                    except Exception as exc:
                        log.warning("event handler error: %s", type(exc).__name__)
            buffered_events.clear()
            verified = True

        if verified:
            prev = self._ws
            self._ws = ws
            self._wake.clear()
            if prev is not None and prev is not ws:
                try:
                    await prev.close(1000, "replaced")
                except Exception:
                    pass
            self._set_status("已连接")
            if self.on_connected and not self._stop.is_set():
                self._spawn_bg(self._safe_on_connected())
            verify_task = None
        else:
            verify_task = asyncio.create_task(_run_verify())

        try:
            async for raw in ws:
                if self._stop.is_set() or (verified and self._ws is not ws):
                    break
                if not isinstance(raw, str):
                    continue
                try:
                    data = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                echo = data.get("echo")
                if echo and echo in pending:
                    fut = pending.get(echo)
                    if fut and not fut.done():
                        fut.set_result(data)
                    continue
                if data.get("post_type") and self.on_event and not self._stop.is_set():
                    if not verified:
                        if len(buffered_events) < 32:
                            buffered_events.append(data)
                        continue
                    try:
                        self.on_event(data)
                    except Exception as exc:
                        log.warning("event handler error: %s", type(exc).__name__)
        finally:
            if verify_task is not None:
                if not verify_task.done():
                    verify_task.cancel()
                try:
                    await verify_task
                except (asyncio.CancelledError, Exception):
                    pass
            buffered_events.clear()
            self._conn_pending.pop(ws, None)
            if self._ws is ws:
                self._ws = None
            for fut in list(pending.values()):
                if not fut.done():
                    fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
                    fut.set_exception(ConnectionError("WebSocket disconnected"))
                elif not fut.cancelled():
                    try:
                        fut.exception()
                    except Exception:
                        pass
            pending.clear()

    async def _safe_on_connected(self) -> None:
        if not self.on_connected:
            return
        try:
            await self.on_connected()
        except Exception as exc:
            log.warning("on_connected error: %s", type(exc).__name__)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        backoff = 1.5
        try:
            while not self._stop.is_set():
                try:
                    self._set_status("连接中")
                    async with _SameOriginWSConnect(
                        self.ws_url,
                        additional_headers=self._headers(),
                        proxy=None,
                        ping_interval=20,
                        ping_timeout=20,
                        max_size=16 * 1024 * 1024,
                    ) as ws:
                        backoff = 1.5
                        if self._stop.is_set():
                            await ws.close(1000, "stopping")
                            break
                        await self._handle_ws(ws)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if not self._stop.is_set():
                        log.warning("OneBot WS connect error: %s", type(exc).__name__)
                if not self._stop.is_set():
                    self._set_status("重连中")
                    await self._wait_for_reconnect(backoff)
                    if self._wake.is_set():
                        self._wake.clear()
                        backoff = 1.5
                    else:
                        backoff = min(backoff * 1.8, 30.0)
        finally:
            bg = list(self._bg_tasks)
            for t in bg:
                if not t.done():
                    t.cancel()
            if bg:
                await asyncio.gather(*bg, return_exceptions=True)

    async def _wait_for_reconnect(self, backoff: float) -> None:
        waiters = [asyncio.create_task(signal.wait()) for signal in (self._stop, self._wake)]
        try:
            await asyncio.wait(waiters, timeout=backoff, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)

    def stop(self) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                self._spawn_bg(ws.close(1000, "stopping"))
            except RuntimeError:
                if self._loop and self._loop.is_running():
                    asyncio.run_coroutine_threadsafe(ws.close(1000, "stopping"), self._loop)
