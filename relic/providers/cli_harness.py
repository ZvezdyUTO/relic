"""Generic pluggable CLI agent harness provider (unconfigured by default; supports mainstream & custom CLIs).

Supported built-in presets (opt-in via RELIC_HARNESS_PRESET + RELIC_HARNESS_BIN / RELIC_HARNESS_* env vars):
- `claude`: Claude Code CLI (`claude -p --output-format stream-json --verbose --model <model>`)
- `codex`: OpenAI Codex CLI (`codex exec --model <model> -`)
- `gemini`: Gemini CLI (`gemini --model <model> --output-format json`)
- `stream_json`: Generic NDJSON stream-json CLI reading plain-text prompt from stdin
- `generic`: Any custom CLI command reading prompt from stdin and writing reply text to stdout
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from typing import Any, Callable, Sequence

_TOOL_EVENT_TYPES = frozenset(
    {
        "tool_use",
        "tool_call",
        "permission_request",
        "ask_permission",
        "tool_execution",
        "function_call",
    }
)
_SAFE_STEP_TYPES = frozenset(
    {
        "",
        "user_input",
        "agent_response",
        "assistant",
        "thinking",
        "reasoning",
        "status",
    }
)
_QUOTA_TEXT_RE = re.compile(
    r"(?:quota|rate[\s_-]?limit|too many requests|insufficient[_\s]quota|"
    r"429|limit reached|usage limit|额度用完|配额|超出限额|达到上限)",
    re.IGNORECASE,
)


class HarnessToolCallError(RuntimeError):
    """Raised when a CLI agent harness attempts to invoke tools or request permissions."""


class HarnessQuotaError(RuntimeError):
    """Raised when a CLI agent harness reports quota exhaustion or rate limiting."""

    status_code = 429


@dataclass(frozen=True, slots=True)
class HarnessPreset:
    """Descriptor building argv, stdin bytes, and optional session cleanup for a CLI harness."""

    preset_id: str
    default_bin: str
    protocol: str  # "stream_json" | "claude_stream_json" | "json_stdout" | "plain_stdout"
    build_argv: Callable[[str, str, float, list[str]], list[str]]
    build_cleanup_argv: Callable[[str, str], list[str]] | None = None


def _build_stream_json_argv(
    binary: str, model: str, timeout: float, extra: list[str]
) -> list[str]:
    argv = [
        binary,
        "--input-format",
        "text",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
    ]
    if model:
        argv.extend(["--model", model])
    if timeout > 0:
        argv.extend(["--print-timeout", f"{max(5, int(timeout))}s"])
    argv.extend(extra)
    return argv


def _build_claude_argv(
    binary: str, model: str, timeout: float, extra: list[str]
) -> list[str]:
    _ = timeout
    argv = [binary, "-p", "--output-format", "stream-json", "--verbose"]
    if model:
        argv.extend(["--model", model])
    argv.extend(extra)
    return argv


def _build_codex_argv(
    binary: str, model: str, timeout: float, extra: list[str]
) -> list[str]:
    _ = timeout
    argv = [binary, "exec"]
    if model:
        argv.extend(["--model", model])
    argv.extend(extra)
    argv.append("-")
    return argv


def _build_gemini_argv(
    binary: str, model: str, timeout: float, extra: list[str]
) -> list[str]:
    _ = timeout
    argv = [binary, "--output-format", "json"]
    if model:
        argv.extend(["--model", model])
    argv.extend(extra)
    return argv


def _build_generic_argv(
    binary: str, model: str, timeout: float, extra: list[str]
) -> list[str]:
    out = [binary]
    for tok in extra:
        out.append(
            tok.replace("{model}", model).replace("{timeout}", str(max(5, int(timeout))))
        )
    return out


DEFAULT_HARNESS_PRESETS: dict[str, HarnessPreset] = {
    "stream_json": HarnessPreset(
        preset_id="stream_json",
        default_bin="",
        protocol="stream_json",
        build_argv=_build_stream_json_argv,
    ),
    "claude": HarnessPreset(
        preset_id="claude",
        default_bin="claude",
        protocol="claude_stream_json",
        build_argv=_build_claude_argv,
    ),
    "codex": HarnessPreset(
        preset_id="codex",
        default_bin="codex",
        protocol="plain_stdout",
        build_argv=_build_codex_argv,
    ),
    "gemini": HarnessPreset(
        preset_id="gemini",
        default_bin="gemini",
        protocol="json_stdout",
        build_argv=_build_gemini_argv,
    ),
    "generic": HarnessPreset(
        preset_id="generic",
        default_bin="",
        protocol="plain_stdout",
        build_argv=_build_generic_argv,
    ),
}


def format_messages_for_cli(messages: Sequence[dict[str, Any]]) -> str:
    """Flatten OpenAI-style system/user messages into a single safe plain-text stdin prompt."""
    sys_parts: list[str] = []
    user_parts: list[str] = []
    for msg in messages:
        role = str(msg.get("role") or "user").strip().lower()
        content = str(msg.get("content") or "").strip()
        if not content:
            continue
        if role == "system":
            sys_parts.append(content)
        else:
            user_parts.append(content)

    # Always keep the first line fixed and non-slash so CLI harnesses never interpret it as a slash command.
    sections: list[str] = ["以下是需要你接话的任务与语料（请勿调用任何工具，直接按要求输出候选回复）："]
    if sys_parts:
        sections.append("\n\n".join(sys_parts))
    if user_parts:
        sections.append("\n\n".join(user_parts))
    return "\n\n".join(sections) + "\n"


def _event_requests_tool(obj: dict[str, Any]) -> bool:
    ev_type = str(obj.get("event") or obj.get("type") or "").strip().lower()
    if ev_type in _TOOL_EVENT_TYPES or "permission" in ev_type or "tool" in ev_type:
        return True
    if ev_type == "step_update":
        su = obj.get("step_update")
        if isinstance(su, dict):
            st = str(su.get("step_type") or "").strip().lower()
            if st and st not in _SAFE_STEP_TYPES:
                return True
    if ev_type == "assistant":
        msg = obj.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            for block in msg["content"]:
                if isinstance(block, dict) and str(block.get("type") or "").lower() in _TOOL_EVENT_TYPES:
                    return True
    return False


def _extract_stream_response(
    events: Sequence[dict[str, Any]],
    *,
    protocol: str,
) -> tuple[str, str, str]:
    """Return (response_text, conversation_id, error_text) from parsed NDJSON stream events."""
    conv_id = ""
    deltas: list[str] = []
    final_text = ""
    error_text = ""

    for obj in events:
        if not conv_id and isinstance(obj.get("conversation_id"), str):
            conv_id = obj["conversation_id"]
        if not conv_id and isinstance(obj.get("session_id"), str):
            conv_id = obj["session_id"]

        ev = str(obj.get("event") or obj.get("type") or "").strip().lower()
        if protocol == "stream_json":
            if ev == "step_update":
                su = obj.get("step_update")
                if isinstance(su, dict):
                    if not conv_id and isinstance(su.get("conversation_id"), str):
                        conv_id = su["conversation_id"]
                    if str(su.get("step_type") or "").lower() == "agent_response":
                        td = su.get("text_delta")
                        if isinstance(td, str) and td:
                            deltas.append(td)
            elif ev == "result":
                res = obj.get("result")
                if isinstance(res, dict):
                    if not conv_id and isinstance(res.get("conversation_id"), str):
                        conv_id = res["conversation_id"]
                    status = str(res.get("status") or "").upper()
                    err = str(res.get("error") or "").strip()
                    resp = str(res.get("response") or "")
                    if status == "ERROR" or err:
                        error_text = err or resp or "harness_error"
                    elif resp:
                        final_text = resp
        elif protocol == "claude_stream_json":
            if ev == "assistant":
                msg = obj.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                    for block in msg["content"]:
                        if isinstance(block, dict) and block.get("type") == "text":
                            txt = block.get("text")
                            if isinstance(txt, str) and txt:
                                deltas.append(txt)
            elif ev == "result":
                if obj.get("is_error"):
                    error_text = str(obj.get("result") or obj.get("error") or "harness_error")
                elif isinstance(obj.get("result"), str) and obj["result"].strip():
                    final_text = obj["result"]

    text = final_text or "".join(deltas)
    return text.strip(), conv_id, error_text


def _extract_json_stdout(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    try:
        obj = json.loads(text)
    except ValueError:
        return text
    if isinstance(obj, dict):
        for key in ("response", "result", "text", "content", "output"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return text


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:
        return
    except Exception:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except Exception:
        pass


class CliHarnessClient:
    """Runs an external CLI coding agent in an isolated empty directory as a single-turn text completion backend."""

    def __init__(
        self,
        *,
        preset: HarnessPreset,
        binary: str,
        extra_args: list[str] | None = None,
        cleanup_args: list[str] | None = None,
    ) -> None:
        self.preset = preset
        self.binary = binary
        self.extra_args = list(extra_args or [])
        self.cleanup_args = list(cleanup_args or [])

    async def _run_cleanup(self, conv_id: str) -> None:
        if not conv_id or not self.cleanup_args:
            return
        argv = [self.binary, *[tok.replace("{conversation_id}", conv_id) for tok in self.cleanup_args]]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=10.0)
        except Exception:
            pass

    async def complete(
        self,
        *,
        messages: Sequence[dict[str, Any]],
        model: str,
        timeout: float = 120.0,
    ) -> str:
        prompt_text = format_messages_for_cli(messages)
        argv = self.preset.build_argv(self.binary, model, timeout, self.extra_args)
        conv_id = ""

        with tempfile.TemporaryDirectory(prefix="relic-harness-") as empty_cwd:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=empty_cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                proc.stdin.write(prompt_text.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()

                if self.preset.protocol in ("stream_json", "claude_stream_json"):
                    events: list[dict[str, Any]] = []
                    raw_lines: list[str] = []

                    async def _consume_stream() -> None:
                        nonlocal conv_id
                        assert proc.stdout is not None
                        while True:
                            raw_line = await proc.stdout.readline()
                            if not raw_line:
                                break
                            line = raw_line.decode("utf-8", errors="replace").strip()
                            if not line:
                                continue
                            raw_lines.append(line)
                            try:
                                obj = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(obj, dict):
                                continue
                            if not conv_id and isinstance(obj.get("conversation_id"), str):
                                conv_id = obj["conversation_id"]
                            if _event_requests_tool(obj):
                                await _terminate_process(proc)
                                raise HarnessToolCallError("cli_harness_tool_call_rejected")
                            events.append(obj)

                    await asyncio.wait_for(_consume_stream(), timeout=timeout)
                    stderr_bytes = await asyncio.wait_for(proc.stderr.read(), timeout=5.0)
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

                    text, parsed_conv, err_text = _extract_stream_response(
                        events, protocol=self.preset.protocol
                    )
                    conv_id = conv_id or parsed_conv
                    combined_err = " ".join(filter(None, (err_text, stderr_text)))
                    if err_text:
                        if _QUOTA_TEXT_RE.search(combined_err):
                            raise HarnessQuotaError(combined_err[:240])
                        raise RuntimeError(err_text[:240])
                    if not text and proc.returncode != 0:
                        if _QUOTA_TEXT_RE.search(combined_err):
                            raise HarnessQuotaError(combined_err[:240])
                        raise RuntimeError(combined_err[:240] or f"harness_exit_{proc.returncode}")
                    if text and _QUOTA_TEXT_RE.search(text) and len(text) < 200 and "回复1" not in text:
                        raise HarnessQuotaError(text[:240])
                    return text

                out_bytes, err_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                stdout_text = out_bytes.decode("utf-8", errors="replace").strip()
                stderr_text = err_bytes.decode("utf-8", errors="replace").strip()
                if proc.returncode != 0 and not stdout_text:
                    if _QUOTA_TEXT_RE.search(stderr_text):
                        raise HarnessQuotaError(stderr_text[:240])
                    raise RuntimeError(stderr_text[:240] or f"harness_exit_{proc.returncode}")
                text = (
                    _extract_json_stdout(stdout_text)
                    if self.preset.protocol == "json_stdout"
                    else stdout_text
                )
                if text and _QUOTA_TEXT_RE.search(text) and len(text) < 200 and "回复1" not in text:
                    raise HarnessQuotaError(text[:240])
                return text
            except asyncio.CancelledError:
                await _terminate_process(proc)
                raise
            except Exception:
                await _terminate_process(proc)
                raise
            finally:
                await _terminate_process(proc)
                if conv_id and self.cleanup_args:
                    asyncio.create_task(self._run_cleanup(conv_id))


def load_cli_harness_specs_from_env(
    *,
    env_float: Callable[[str, float], float],
) -> list[dict[str, Any]]:
    """Build optional CLI harness tier specs from RELIC_HARNESS_* env vars (disabled by default)."""
    preset_name = (os.getenv("RELIC_HARNESS_PRESET") or "").strip().lower()
    raw_bin = (os.getenv("RELIC_HARNESS_BIN") or "").strip()
    if not preset_name and not raw_bin:
        return []

    preset = DEFAULT_HARNESS_PRESETS.get(preset_name or "generic")
    if preset is None:
        return []

    binary = raw_bin or preset.default_bin
    if not binary:
        return []
    resolved = shutil.which(binary) or (binary if os.path.isfile(binary) and os.access(binary, os.X_OK) else "")
    if not resolved:
        return []

    extra_raw = (os.getenv("RELIC_HARNESS_ARGS") or "").strip()
    extra_args = shlex.split(extra_raw) if extra_raw else []
    cleanup_raw = (os.getenv("RELIC_HARNESS_CLEANUP_ARGS") or "").strip()
    cleanup_args = shlex.split(cleanup_raw) if cleanup_raw else []

    client = CliHarnessClient(
        preset=preset,
        binary=resolved,
        extra_args=extra_args,
        cleanup_args=cleanup_args,
    )

    primary_model = (os.getenv("RELIC_HARNESS_PRIMARY_MODEL") or "").strip()
    fast_model = (os.getenv("RELIC_HARNESS_FAST_MODEL") or "").strip()
    backup_model = (os.getenv("RELIC_HARNESS_BACKUP_MODEL") or "").strip()

    primary_pool = (os.getenv("RELIC_HARNESS_PRIMARY_POOL") or "harness_primary").strip()
    fast_pool = (os.getenv("RELIC_HARNESS_FAST_POOL") or primary_pool).strip()
    backup_pool = (os.getenv("RELIC_HARNESS_BACKUP_POOL") or "harness_backup").strip()

    primary_to = env_float("RELIC_PRIMARY_TIMEOUT", 120.0)
    fast_to = env_float("RELIC_FAST_TIMEOUT", 45.0)
    backup_to = env_float("RELIC_BACKUP_TIMEOUT", 60.0)

    specs: list[dict[str, Any]] = [
        {
            "tier": "primary",
            "pool": primary_pool,
            "kind": "cli_harness",
            "client": client,
            "model": primary_model or preset.preset_id,
            "timeout": primary_to,
            "fast_mode": False,
        }
    ]
    if fast_model:
        specs.append(
            {
                "tier": "fast",
                "pool": fast_pool,
                "kind": "cli_harness",
                "client": client,
                "model": fast_model,
                "timeout": fast_to,
                "fast_mode": True,
            }
        )
    if backup_model:
        specs.append(
            {
                "tier": "backup",
                "pool": backup_pool,
                "kind": "cli_harness",
                "client": client,
                "model": backup_model,
                "timeout": backup_to,
                "fast_mode": False,
            }
        )
    return specs
