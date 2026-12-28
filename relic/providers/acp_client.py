"""Agent Client Protocol v1 over newline-delimited JSON-RPC on isolated stdio."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import signal
import tempfile
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Callable

from relic import APP_VERSION
from relic.domain.harness import HarnessEntry
from relic.domain.inference import BackendTimeoutError, InferenceError, ToolCallRejectedError
from relic.providers.quota import classify_error


class _RpcError(InferenceError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"ACP RPC error {code} {message[:120]}".rstrip())
        self.code = code


@dataclass
class _Prompt:
    progress: Callable[[str], None] | None
    allow_tools: bool
    is_tool_allowed: Callable[[], bool] | None = None
    on_tool_activity: Callable[[], None] | None = None
    revoked: bool = False
    abort: asyncio.Future[BaseException] = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    chunks: list[str] = field(default_factory=list)
    chars: int = 0

    def tools_active(self) -> bool:
        if not self.allow_tools or self.revoked or self.abort.done():
            return False
        if self.is_tool_allowed is not None:
            try:
                return bool(self.is_tool_allowed())
            except Exception:
                return False
        return True


def _choices(options: list[dict]) -> list[dict[str, str]]:
    result = []
    for opt in options:
        if "options" in opt:
            result.extend(_choices(opt["options"]))
            continue
        value = opt.get("value") or opt.get("modelId") or opt.get("model_id")
        if isinstance(value, str):
            result.append({"id": value, "name": opt.get("name") or value})
    return result


def _pick_allow_permission_option(params: dict[str, Any]) -> str:
    """Select ONLY an explicit single-use `allow_once` optionId when tools are enabled for the turn."""
    raw_opts = params.get("options")
    if not isinstance(raw_opts, list):
        return ""
    for opt in raw_opts:
        if not isinstance(opt, dict):
            continue
        opt_id = opt.get("optionId") or opt.get("option_id") or opt.get("id")
        if not isinstance(opt_id, str) or not opt_id:
            continue
        kind = str(opt.get("kind") or "").lower()
        if kind == "allow_once":
            return opt_id
    return ""


class AcpConnection:
    def __init__(
        self, cfg: HarnessEntry, *, on_permission_rejected: Callable[[str], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self._web_search_only = cfg.get("web_search_only", False)
        self.on_permission_rejected = on_permission_rejected
        self.agent_info: dict = {}
        self.capabilities: dict = {}
        self.catalog: dict = {
            "models": [], "efforts": [], "model_config_id": "model", "effort_config_id": "",
            "defaults": {}, "efforts_by_model": {},
        }
        self.defaults: dict[str, str] = {}
        self.stderr: deque[str] = deque(maxlen=32)
        self.process: asyncio.subprocess.Process | None = None
        self._dir: tempfile.TemporaryDirectory | None = None
        self._readers: list[asyncio.Task] = []
        self._serial = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._prompt_rpcs: dict[int, _Prompt] = {}
        self._prompts: dict[str, _Prompt] = {}
        self._session_models: dict[str, str] = {}

    @property
    def alive(self) -> bool:
        return bool(self.process and self.process.returncode is None and self._readers and not self._readers[0].done())

    @property
    def cwd(self) -> str:
        return self._dir.name

    async def start(self) -> None:
        self._dir = tempfile.TemporaryDirectory(prefix="relic-acp-")
        try:
            self.process = await asyncio.create_subprocess_exec(
                self.cfg["command"], *shlex.split(self.cfg["args"]), cwd=self.cwd,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=4 * 1024 * 1024, start_new_session=True,
            )
            self._readers = [asyncio.create_task(self._read()), asyncio.create_task(self._read_stderr())]
            await self.initialize()
        except BaseException:
            await self.close()
            raise

    async def initialize(self) -> None:
        result = await self._rpc("initialize", {
            # Without notice support, some agents emit startup warnings as assistant text.
            "protocolVersion": 1, "clientCapabilities": {"session": {"notices": {}}},
            "clientInfo": {"name": "relic", "version": APP_VERSION},
        })
        self.agent_info = result.get("agentInfo", result.get("agent_info", {}))
        caps = result.get("agentCapabilities", result.get("agent_capabilities", {}))
        prompt = caps.get("promptCapabilities", caps.get("prompt_capabilities", {}))
        sessions = caps.get("sessionCapabilities", caps.get("session_capabilities", {}))
        self.capabilities = {
            "image": bool(prompt.get("image")),
            **{key: key in sessions and sessions[key] not in (None, False) for key in ("resume", "close")},
        }

    async def _write(self, data: dict) -> None:
        if not self.alive:
            raise InferenceError("ACP offline")
        stream = self.process.stdin
        stream.write(json.dumps({"jsonrpc": "2.0", **data}, ensure_ascii=False).encode() + b"\n")
        await stream.drain()

    async def _rpc(self, method: str, params: dict, *, prompt_turn: _Prompt | None = None) -> dict:
        self._serial += 1
        key = self._serial
        future = self._pending[key] = asyncio.get_running_loop().create_future()
        if prompt_turn is not None:
            self._prompt_rpcs[key] = prompt_turn
        try:
            await self._write({"method": method, "params": params, "id": key})
            return await future
        finally:
            self._pending.pop(key, None)
            self._prompt_rpcs.pop(key, None)

    async def _read_stderr(self) -> None:
        async for line in self.process.stderr:
            self.stderr.append(line.decode(errors="replace").strip()[-2048:])

    def _error(self, error: dict) -> InferenceError:
        # stderr can contain prompts and credentials. Only use it for classification.
        exc = classify_error(RuntimeError(f"{error.get('message', '')} {error.get('data', '')}"))
        if type(exc) is InferenceError and error.get("code") != -32601:
            exc = classify_error(RuntimeError("\n".join(self.stderr)))
        if type(exc) is InferenceError:
            return _RpcError(error.get("code", -1), str(error.get("message") or ""))
        return exc

    async def _read(self) -> None:
        try:
            while True:
                try:
                    line = await self.process.stdout.readline()
                    if not line:
                        break
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" in msg:
                    await self._server_message(msg)
                    continue
                req_id = msg.get("id")
                future = self._pending.get(req_id)
                if future is None or future.done():
                    continue
                # Synchronously close tool approval the moment the prompt RPC settles,
                # before reading any subsequent message queued in the same pipe buffer.
                settled_turn = self._prompt_rpcs.pop(req_id, None)
                if settled_turn is not None:
                    settled_turn.revoked = True
                if msg.get("error"):
                    future.set_exception(self._error(msg["error"]))
                else:
                    future.set_result(msg.get("result") or {})
        except ConnectionError:
            pass
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(self._error({}))

    def _reject_tool(self, sid: str, turn: _Prompt | None) -> None:
        if turn and turn.abort.done():
            return
        if self.on_permission_rejected:
            with suppress(Exception):
                self.on_permission_rejected(sid)
        if turn and (not turn.allow_tools or self._web_search_only):
            turn.abort.set_result(ToolCallRejectedError("ACP tool call rejected"))

    async def _server_message(self, msg: dict) -> None:
        params = msg.get("params") or {}
        sid = params.get("sessionId", params.get("session_id", ""))
        turn = self._prompts.get(sid)
        if "id" in msg:
            if msg["method"] == "session/request_permission":
                if turn and turn.tools_active() and not self._web_search_only:
                    opt_id = _pick_allow_permission_option(params)
                    if opt_id:
                        # Record tool side-effect BEFORE writing bytes so a drain/write error can never replay.
                        if turn.on_tool_activity:
                            with suppress(Exception):
                                turn.on_tool_activity()
                        await self._write({
                            "id": msg["id"],
                            "result": {"outcome": {"outcome": "selected", "optionId": opt_id}},
                        })
                        if turn.progress:
                            with suppress(Exception):
                                turn.progress("正在调用工具…")
                    else:
                        await self._write({"id": msg["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                else:
                    await self._write({"id": msg["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                    if self._web_search_only or not (turn and turn.allow_tools):
                        self._reject_tool(sid, turn)
            else:
                await self._write({"id": msg["id"], "error": {"code": -32601, "message": "Method not found"}})
            return
        if msg["method"] != "session/update":
            return
        update = params.get("update", {})
        kind = update.get("sessionUpdate", update.get("session_update"))
        if kind in ("config_option_update", "config_options_update"):
            if "configOption" in update:
                update = {"configOptions": [update["configOption"]]}
            self._update_catalog(update, model=self._session_models.get(sid, ""))
        elif turn:
            content = update.get("content", {})
            if kind == "agent_message_chunk" and content.get("type") == "text":
                text = content.get("text", "")
                turn.chunks.append(text)
                turn.chars += len(text)
                if turn.progress:
                    with suppress(Exception):
                        turn.progress(f"正在生成回复（已输出 {turn.chars} 字）…")
            elif kind == "agent_thought_chunk" and turn.progress:
                with suppress(Exception):
                    turn.progress("模型深度思考中…")
            elif kind == "tool_call":
                # Codex reports server-side web searches without requesting local permissions.
                # A generic "search" can also be a workspace or MCP query.
                raw = update.get("rawInput")
                web_search = (
                    update.get("kind") == "search" and isinstance(raw, dict) and raw.get("type") == "webSearch"
                )
                if turn.tools_active() and (not self._web_search_only or web_search):
                    if turn.on_tool_activity:
                        with suppress(Exception):
                            turn.on_tool_activity()
                    if turn.progress:
                        with suppress(Exception):
                            turn.progress("正在调用工具…")
                else:
                    self._reject_tool(sid, turn)

    def _update_catalog(self, data: dict, *, probe: bool = False, model: str = "") -> None:
        options = data.get("configOptions", data.get("config_options", []))
        efforts = None
        for opt in options:
            cid = opt.get("id")
            if opt.get("category") == "model" or cid == "model":
                key = "model"
            elif opt.get("category") == "thought_level" or cid in ("thought_level", "reasoning_effort", "effort"):
                key = "effort"
            else:
                continue
            self.catalog[key + "_config_id"] = cid
            self.catalog[key + "s"] = _choices(opt.get("options", []))
            current = opt.get("currentValue", opt.get("current_value", ""))
            if key == "model":
                model = model or current
            else:
                efforts = self.catalog["efforts"]
            if probe:
                self.defaults[key] = current
        models = data.get("models") or {}
        if not options and models:
            self.catalog["models"] = _choices(models.get("availableModels", models.get("available_models", [])))
            if probe:
                self.defaults["model"] = models.get("currentModelId", models.get("current_model_id", ""))
        if probe:
            self.catalog["defaults"] = dict(self.defaults)
            model = self.defaults.get("model", "")
        if model and (probe or efforts is not None):
            self.catalog["efforts_by_model"][model] = efforts or []

    async def discover_catalog(self) -> dict:
        data = await self.create_session(self.cwd)
        try:
            self._update_catalog(data, probe=True)
            return self.catalog
        finally:
            await self.close_session(data["sessionId"])

    async def create_session(self, cwd: str) -> dict:
        result = await self._rpc("session/new", {"cwd": cwd, "mcpServers": []})
        if "sessionId" not in result:
            result["sessionId"] = result["session_id"]
        return result

    async def resume_session(self, session_id: str, cwd: str) -> dict:
        return await self._rpc("session/resume", {"sessionId": session_id, "cwd": cwd, "mcpServers": []})

    async def set_config_option(self, session_id: str, config_id: str, value: str) -> None:
        is_model = config_id == self.catalog["model_config_id"]
        if is_model:
            # Some agents announce effort choices before acknowledging the model switch.
            self._session_models[session_id] = value
        try:
            result = await self._rpc("session/set_config_option", {
                "sessionId": session_id, "configId": config_id, "value": value,
            })
        except _RpcError as exc:
            if exc.code != -32601 or not is_model:
                raise
            result = await self._rpc("session/set_model", {"sessionId": session_id, "modelId": value})
        self._update_catalog(result, model=value if is_model else "")

    async def prompt(
        self, session_id: str, blocks: list[dict], timeout: float,
        on_update: Callable[[str], None] | None = None, *, allow_tools: bool = False,
        is_tool_allowed: Callable[[], bool] | None = None,
        on_tool_activity: Callable[[], None] | None = None,
    ) -> str:
        turn = self._prompts[session_id] = _Prompt(
            on_update, allow_tools, is_tool_allowed=is_tool_allowed, on_tool_activity=on_tool_activity,
        )
        rpc = asyncio.create_task(
            self._rpc("session/prompt", {"sessionId": session_id, "prompt": blocks}, prompt_turn=turn)
        )
        try:
            done, _ = await asyncio.wait((rpc, turn.abort), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if turn.abort.done():
                turn.revoked = True
                raise turn.abort.result()
            if not done:
                turn.revoked = True
                raise BackendTimeoutError("ACP prompt timed out")
            result = rpc.result()
            if result.get("stopReason") == "cancelled":
                raise InferenceError("ACP prompt cancelled")
            return "".join(turn.chunks)
        except (asyncio.CancelledError, BackendTimeoutError, ToolCallRejectedError):
            turn.revoked = True
            with suppress(Exception):
                async with asyncio.timeout(3):
                    await self._write({"method": "session/cancel", "params": {"sessionId": session_id}})
                    await asyncio.shield(rpc)
            raise
        finally:
            turn.revoked = True
            self._prompts.pop(session_id, None)
            if not rpc.done():
                rpc.cancel()
            await asyncio.gather(rpc, return_exceptions=True)

    async def cancel(self, session_id: str) -> None:
        turn = self._prompts.get(session_id)
        if turn:
            turn.revoked = True
            if not turn.abort.done():
                turn.abort.set_result(asyncio.CancelledError())
        else:
            await self._write({"method": "session/cancel", "params": {"sessionId": session_id}})

    async def close_session(self, session_id: str) -> None:
        self._session_models.pop(session_id, None)
        if self.alive and self.capabilities.get("close"):
            with suppress(InferenceError, TimeoutError, ConnectionError):
                async with asyncio.timeout(3):
                    await self._rpc("session/close", {"sessionId": session_id})

    async def close(self) -> None:
        proc = self.process
        if proc and proc.returncode is None:
            proc.stdin.close()
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
        for reader in self._readers:
            reader.cancel()
        await asyncio.gather(*self._readers, return_exceptions=True)
        if self._dir:
            self._dir.cleanup()
