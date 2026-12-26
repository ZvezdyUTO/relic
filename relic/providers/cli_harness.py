"""Generic pluggable CLI agent harness provider (unconfigured by default; supports mainstream & custom CLIs).

Supported built-in presets (opt-in via panel or RELIC_HARNESS_* environment variables):
- `claude`: Claude Code CLI (`claude -p --output-format stream-json --verbose --model <model>`)
- `codex`: OpenAI Codex CLI (`codex exec --model <model> -`)
- `gemini`: Gemini CLI (`gemini --model <model> --output-format json`)
- `stream_json`: Generic NDJSON stream-json CLI (supports both `oneshot` and `persistent` per-chat sessions)
- `generic`: Any custom CLI command reading prompt from stdin and writing reply text to stdout
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

_SUBPROCESS_STREAM_LIMIT = 4 * 1024 * 1024  # 4 MiB per NDJSON line to prevent 64 KiB LimitOverrunError
_SESSION_STORE_LOCK = threading.Lock()

from relic.domain.harness import harness_from_env, validate_harness_config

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
        "checkpoint",
    }
)
_ALLOWED_VISION_READ_TOOLS = frozenset({"read_file", "view_file", "read"})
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
    """Descriptor building argv and protocol metadata for a CLI harness."""

    preset_id: str
    default_bin: str
    protocol: str  # "stream_json" | "claude_stream_json" | "json_stdout" | "plain_stdout"
    build_argv: Callable[[str, str, float, list[str]], list[str]]
    build_persistent_argv: Callable[[str, str, str, list[str]], list[str]] | None = None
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


def _build_stream_json_persistent_argv(
    binary: str, model: str, resume_id: str, extra: list[str]
) -> list[str]:
    argv = [
        binary,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
    ]
    if model:
        argv.extend(["--model", model])
    if resume_id:
        argv.extend(["--resume", resume_id])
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


def _build_claude_persistent_argv(
    binary: str, model: str, resume_id: str, extra: list[str]
) -> list[str]:
    argv = [
        binary,
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    if model:
        argv.extend(["--model", model])
    if resume_id:
        argv.extend(["--resume", resume_id])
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
        build_persistent_argv=_build_stream_json_persistent_argv,
    ),
    "claude": HarnessPreset(
        preset_id="claude",
        default_bin="claude",
        protocol="claude_stream_json",
        build_argv=_build_claude_argv,
        build_persistent_argv=_build_claude_persistent_argv,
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


def _split_messages(messages: Sequence[dict[str, Any]]) -> tuple[str, str]:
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
    return "\n\n".join(sys_parts), "\n\n".join(user_parts)


def _large_catalog_section(text: str) -> int:
    # Some CLI transports truncate the tail of a single large input event.
    if len(text.encode("utf-8")) < 180_000:
        return -1
    return text.find("\n\n【原话语料库（共 ")


def system_prompt_digest(messages: Sequence[dict[str, Any]]) -> str:
    """Stable digest of static system instructions + full corpus so persistent sessions recycle on corpus changes."""
    sys_text, _ = _split_messages(messages)
    if _large_catalog_section(sys_text) >= 0:
        sys_text = "dialog-before-catalog-v1\n" + sys_text
    return hashlib.sha256(sys_text.encode("utf-8")).hexdigest()[:16]


_AVOID_SECTION_HEADER = "【本次要避开的话（请勿选用）】"


def _extract_avoid_lines(user_text: str) -> set[str]:
    marker = f"\n\n{_AVOID_SECTION_HEADER}\n"
    idx = user_text.find(marker)
    if idx < 0:
        if user_text.startswith(f"{_AVOID_SECTION_HEADER}\n"):
            start = len(_AVOID_SECTION_HEADER) + 1
        else:
            return set()
    else:
        start = idx + len(marker)
    end = user_text.find("\n\n", start)
    block = user_text[start:] if end < 0 else user_text[start:end]
    return {ln.strip() for ln in block.splitlines() if ln.strip()}


def _strip_known_avoid_lines(user_text: str, sent_avoid: set[str]) -> tuple[str, set[str]]:
    """Trim avoid lines already sent earlier in this persistent session, returning (trimmed_text, new_lines)."""
    if not user_text:
        return user_text, set()
    marker = f"\n\n{_AVOID_SECTION_HEADER}\n"
    idx = user_text.find(marker)
    if idx >= 0:
        prefix = user_text[:idx]
        start = idx + len(marker)
        leading_sep = "\n\n"
    elif user_text.startswith(f"{_AVOID_SECTION_HEADER}\n"):
        prefix = ""
        start = len(_AVOID_SECTION_HEADER) + 1
        leading_sep = ""
    else:
        return user_text, set()

    end = user_text.find("\n\n", start)
    block = user_text[start:] if end < 0 else user_text[start:end]
    suffix = "" if end < 0 else user_text[end:]
    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    new_lines = [ln for ln in lines if ln not in sent_avoid]
    if not sent_avoid:
        return user_text, set(lines)
    if not new_lines:
        replacement = f"{leading_sep}【本次新增避重】无新增（继续避开前文已列出的话）"
    else:
        replacement = f"{leading_sep}【本次新增避重（连同前文避重一起避开）】\n" + "\n".join(new_lines)
    return prefix + replacement + suffix, set(new_lines)


def format_messages_for_cli(
    messages: Sequence[dict[str, Any]],
    *,
    has_inline_images: bool = False,
) -> str:
    """Flatten OpenAI-style system/user messages into a single safe plain-text prompt."""
    sys_text, user_text = _split_messages(messages)
    # Always keep the first line fixed and non-slash so CLI harnesses never interpret it as a slash command.
    tool_hint = (
        "仅允许读取本轮提示的当前目录图片文件，绝不调用其他工具，直接按要求输出回复"
        if has_inline_images
        else "请勿调用任何工具，直接按要求输出回复"
    )
    sections: list[str] = [f"以下是需要你接话的任务与语料（{tool_hint}）："]
    split = _large_catalog_section(sys_text)
    if split >= 0 and user_text:
        catalog = re.sub(r"(?m)^([0-9]+:) ", r"\1", sys_text[split:].strip())
        sections.extend((sys_text[:split], user_text, "以上是本轮对话。下方仅为备选原话，不能当作新消息。", catalog))
        return "\n\n".join(sections) + "\n"
    if sys_text:
        sections.append(sys_text)
    if user_text:
        sections.append(user_text)
    return "\n\n".join(sections) + "\n"


def format_followup_for_cli(
    messages: Sequence[dict[str, Any]],
    *,
    sent_avoid: set[str] | None = None,
    has_inline_images: bool = False,
) -> tuple[str, set[str]]:
    """Format a compact follow-up user turn for an active persistent session whose system/corpus is already loaded."""
    _, user_text = _split_messages(messages)
    new_avoid: set[str] = set()
    if sent_avoid is not None:
        user_text, new_avoid = _strip_known_avoid_lines(user_text, sent_avoid)
    else:
        new_avoid = _extract_avoid_lines(user_text)
    tool_hint = (
        "仅允许读取本轮提示的当前目录图片文件，绝不调用其他工具"
        if has_inline_images
        else "请勿调用任何工具"
    )
    sections: list[str] = [
        f"以下是本群最新一轮对话（沿用前文已给出的全量原话库、表情包白名单、接话规则与输出格式，{tool_hint}，直接按格式输出最佳回复）："
    ]
    if user_text:
        sections.append(user_text)
    return "\n\n".join(sections) + "\n", new_avoid


def _encode_stream_user_event(prompt_text: str, *, protocol: str) -> bytes:
    if protocol == "claude_stream_json":
        payload = {"type": "user", "message": {"role": "user", "content": prompt_text}}
    else:
        payload = {"event": "user", "message": {"content": prompt_text}}
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


_SAFE_IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}\.(?:jpg|jpeg|png|webp)$")


def _write_turn_images(
    workdir: str | Path,
    turn_images: Sequence[tuple[str, bytes]] | None,
) -> list[Path]:
    if not turn_images:
        return []
    base = Path(workdir).resolve()
    written: list[Path] = []
    for raw_name, blob in turn_images:
        name = Path(str(raw_name)).name
        if not blob or not _SAFE_IMAGE_NAME_RE.match(name):
            continue
        target = (base / name).resolve()
        if target.parent != base:
            continue
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, blob)
        finally:
            os.close(fd)
        written.append(target)
    return written


def _cleanup_turn_images(paths: Sequence[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass


def _is_allowed_vision_read(
    tool_name: str,
    params: Any,
    allowed_read_path: Path | None = None,
    *,
    allowed_read_paths: Sequence[Path] | None = None,
) -> bool:
    candidates: list[Path] = []
    if allowed_read_path is not None:
        candidates.append(allowed_read_path)
    if allowed_read_paths:
        candidates.extend(allowed_read_paths)
    if not candidates:
        return False
    if (tool_name or "").strip().lower() not in _ALLOWED_VISION_READ_TOOLS:
        return False
    if not isinstance(params, dict):
        return False
    raw_path = ""
    for key in ("Path", "path", "file_path", "AbsolutePath", "target_file"):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            raw_path = val.strip()
            break
    if not raw_path:
        return False
    for allowed in candidates:
        try:
            if allowed.is_symlink():
                continue
            cand = Path(raw_path)
            if not cand.is_absolute():
                cand = allowed.parent / cand
            if cand.is_symlink():
                continue
            if cand.resolve() == allowed.resolve():
                return True
        except Exception:
            continue
    return False


def _event_requests_tool(
    obj: dict[str, Any],
    *,
    allowed_read_path: Path | None = None,
    allowed_read_paths: Sequence[Path] | None = None,
) -> bool:
    ev_type = str(obj.get("event") or obj.get("type") or "").strip().lower()
    if ev_type in _TOOL_EVENT_TYPES or "permission" in ev_type or "tool" in ev_type:
        return True
    if ev_type == "step_update":
        su = obj.get("step_update")
        if isinstance(su, dict):
            st = str(su.get("step_type") or "").strip().lower()
            if st and st not in _SAFE_STEP_TYPES:
                if st in ("tool", "tool_call", "tool_use"):
                    tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                    tname = str(su.get("tool_name") or tinfo.get("name") or "")
                    tparams = tinfo.get("parameters") or tinfo.get("arguments") or su.get("parameters")
                    if _is_allowed_vision_read(
                        tname,
                        tparams,
                        allowed_read_path,
                        allowed_read_paths=allowed_read_paths,
                    ):
                        return False
                return True
    if ev_type == "assistant":
        msg = obj.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            for block in msg["content"]:
                if isinstance(block, dict) and str(block.get("type") or "").lower() in _TOOL_EVENT_TYPES:
                    tname = str(block.get("name") or "")
                    tparams = block.get("input") or block.get("arguments")
                    if _is_allowed_vision_read(
                        tname,
                        tparams,
                        allowed_read_path,
                        allowed_read_paths=allowed_read_paths,
                    ):
                        continue
                    return True
    return False


@dataclass(slots=True)
class _StreamProgress:
    notify: Callable[[str], None] | None
    chars: int = 0
    last_update: float | None = None
    thinking: bool = False

    def report(self, obj: dict[str, Any]) -> None:
        if self.notify is None:
            return
        event = str(obj.get("event") or obj.get("type") or "").strip().lower()
        thinking = False
        count = 0
        if event == "step_update":
            step = obj.get("step_update")
            if not isinstance(step, dict):
                return
            kind = str(step.get("step_type") or "").strip().lower()
            thinking = kind in ("thinking", "reasoning")
            if kind == "agent_response" and isinstance(step.get("text_delta"), str):
                count = len(step["text_delta"])
        elif event == "assistant":
            message = obj.get("message")
            if not isinstance(message, dict) or not isinstance(message.get("content"), list):
                return
            for block in message["content"]:
                if not isinstance(block, dict):
                    continue
                if block.get("type") in ("thinking", "reasoning"):
                    thinking = True
                elif block.get("type") == "text" and isinstance(block.get("text"), str):
                    count += len(block["text"])
        # Count only response blocks. Never forward model text or a reasoning delta.
        try:
            if thinking and not self.thinking:
                self.thinking = True
                self.notify("模型深度思考中…")
            if count:
                self.chars += count
                now = time.monotonic()
                if self.last_update is None or now - self.last_update >= 0.4:
                    self.last_update = now
                    self.notify(f"正在生成回复（已输出 {self.chars} 字）…")
        except Exception:
            pass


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
        if hasattr(os, "killpg") and proc.pid:
            try:
                pgid = os.getpgid(proc.pid)
                if pgid != os.getpgid(os.getpid()):
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                return
        else:
            proc.kill()
    except ProcessLookupError:
        return
    except Exception:
        try:
            proc.kill()
        except Exception:
            return
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except Exception:
        pass


async def _drain_stream_tail(
    stream: asyncio.StreamReader | None,
    tail: collections.deque[str],
) -> None:
    if stream is None:
        return
    try:
        while True:
            raw = await stream.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                tail.append(line[:240])
    except Exception:
        pass


def _load_session_store(store_path: Path | None) -> dict[str, dict[str, Any]]:
    if store_path is None or not store_path.exists():
        return {}
    try:
        raw = json.loads(store_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_session_store_entry(
    store_path: Path | None,
    entry_key: str,
    entry: dict[str, Any] | None,
) -> None:
    if store_path is None:
        return
    with _SESSION_STORE_LOCK:
        tmp_path: Path | None = None
        try:
            data = _load_session_store(store_path)
            if entry is None:
                if entry_key not in data:
                    return
                data.pop(entry_key, None)
            else:
                data[entry_key] = entry
            store_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(store_path.parent),
                prefix=".harness-sess-",
                suffix=".tmp",
            )
            tmp_path = Path(tmp_name)
            try:
                os.chmod(tmp_name, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=2)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            os.replace(tmp_name, str(store_path))
        except Exception:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass


@dataclass
class _PersistentHarnessSession:
    """Long-lived per-(chat, model) NDJSON CLI worker keeping KV/prefix cache and group context warm."""

    session_key: str
    model: str
    system_digest: str
    protocol: str
    proc: asyncio.subprocess.Process
    tmpdir: tempfile.TemporaryDirectory[str]
    store_path: Path | None = None
    store_key: str = ""
    conv_id: str = ""
    turns: int = 0
    resumed: bool = False
    last_used: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    sent_avoid_lines: set[str] = field(default_factory=set)
    stderr_tail: collections.deque[str] = field(default_factory=lambda: collections.deque(maxlen=32))
    stderr_task: asyncio.Task[None] | None = None
    closed: bool = False

    def start_stderr_drain(self) -> None:
        if self.proc.stderr is None or self.stderr_task is not None:
            return

        async def _drain() -> None:
            assert self.proc.stderr is not None
            try:
                while True:
                    raw = await self.proc.stderr.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        self.stderr_tail.append(line[:240])
            except Exception:
                pass

        try:
            self.stderr_task = asyncio.get_running_loop().create_task(_drain())
        except RuntimeError:
            pass

    def recent_stderr(self) -> str:
        return " ".join(self.stderr_tail).strip()

    def alive(self) -> bool:
        return not self.closed and self.proc.returncode is None

    async def send_turn(
        self,
        prompt_text: str,
        *,
        timeout: float,
        turn_images: Sequence[tuple[str, bytes]] = (),
        on_progress: Callable[[str], None] | None = None,
    ) -> str:
        if not self.alive() or self.proc.stdin is None or self.proc.stdout is None:
            raise RuntimeError("persistent_session_closed")

        written_images = _write_turn_images(self.tmpdir.name, turn_images)
        try:
            deadline = time.monotonic() + max(0.5, float(timeout))
            payload = _encode_stream_user_event(prompt_text, protocol=self.protocol)
            self.proc.stdin.write(payload)
            rem_write = deadline - time.monotonic()
            if rem_write <= 0:
                raise TimeoutError("persistent_session_write_timeout")
            await asyncio.wait_for(self.proc.stdin.drain(), timeout=rem_write)

            events: list[dict[str, Any]] = []
            progress = _StreamProgress(on_progress)

            async def _read_until_result() -> None:
                assert self.proc.stdout is not None
                while True:
                    raw_line = await self.proc.stdout.readline()
                    if not raw_line:
                        stderr_hint = self.recent_stderr()
                        if stderr_hint and _QUOTA_TEXT_RE.search(stderr_hint):
                            raise HarnessQuotaError(stderr_hint[:240])
                        raise RuntimeError(stderr_hint[:240] or "persistent_session_eof")
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if not self.conv_id and isinstance(obj.get("conversation_id"), str):
                        self.conv_id = obj["conversation_id"]
                    if not self.conv_id and isinstance(obj.get("session_id"), str):
                        self.conv_id = obj["session_id"]
                    if _event_requests_tool(obj, allowed_read_paths=written_images):
                        raise HarnessToolCallError("cli_harness_tool_call_rejected")
                    events.append(obj)
                    ev = str(obj.get("event") or obj.get("type") or "").strip().lower()
                    progress.report(obj)
                    if ev == "result":
                        break

            rem_read = deadline - time.monotonic()
            if rem_read <= 0:
                raise TimeoutError("persistent_session_read_timeout")
            await asyncio.wait_for(_read_until_result(), timeout=rem_read)

            text, parsed_conv, err_text = _extract_stream_response(
                events, protocol=self.protocol
            )
            if parsed_conv:
                self.conv_id = parsed_conv
            if err_text:
                combined_err = " ".join(filter(None, (err_text, self.recent_stderr())))
                if _QUOTA_TEXT_RE.search(combined_err):
                    raise HarnessQuotaError(combined_err[:240])
                raise RuntimeError(err_text[:240])
            if text and _QUOTA_TEXT_RE.search(text) and len(text) < 200 and "回复1" not in text:
                raise HarnessQuotaError(text[:240])
            self.turns += 1
            self.last_used = time.monotonic()
            return text
        finally:
            _cleanup_turn_images(written_images)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if self.proc.stdin is not None and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
        except Exception:
            pass
        await _terminate_process(self.proc)
        if self.stderr_task is not None and not self.stderr_task.done():
            self.stderr_task.cancel()
            await asyncio.gather(self.stderr_task, return_exceptions=True)
        try:
            self.tmpdir.cleanup()
        except Exception:
            pass


class CliHarnessClient:
    """Runs an external CLI coding agent in an isolated empty directory (oneshot or persistent per-chat session)."""

    def __init__(
        self,
        *,
        preset: HarnessPreset,
        binary: str,
        extra_args: list[str] | None = None,
        cleanup_args: list[str] | None = None,
        session_mode: str = "oneshot",
        session_max_turns: int = 24,
        session_idle_s: float = 1800.0,
        max_sessions: int = 16,
    ) -> None:
        self.preset = preset
        self.binary = binary
        self.extra_args = list(extra_args or [])
        self.cleanup_args = list(cleanup_args or [])
        self.session_mode = session_mode if session_mode in ("oneshot", "persistent") else "oneshot"
        self.session_max_turns = max(1, int(session_max_turns))
        self.session_idle_s = max(60.0, float(session_idle_s))
        self.max_sessions = max(1, int(max_sessions))
        self._sessions: dict[tuple[str, str], _PersistentHarnessSession] = {}
        self._key_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._pool_lock = asyncio.Lock()
        self._spawning_count: int = 0
        self._closed: bool = False
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()
        self._provider_sig = hashlib.sha256(
            json.dumps([preset.preset_id, binary, self.extra_args], ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:12]

    def sessions_snapshot(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        return [
            {
                "session_key": s.session_key, "model": s.model, "turns": s.turns,
                "max_turns": self.session_max_turns, "idle_sec": max(0, int(now - s.last_used)),
                "alive": s.alive(), "resumed": s.resumed, "conv_id_short": s.conv_id[:8],
            }
            for s in self._sessions.values()
        ]

    def _supports_persistent(self) -> bool:
        return (
            self.session_mode == "persistent"
            and self.preset.build_persistent_argv is not None
            and self.preset.protocol in ("stream_json", "claude_stream_json")
        )

    async def _run_cleanup(self, conv_id: str) -> None:
        if not conv_id or not self.cleanup_args:
            return
        argv = [self.binary, *[tok.replace("{conversation_id}", conv_id) for tok in self.cleanup_args]]
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            await asyncio.wait_for(proc.wait(), timeout=10.0)
        except asyncio.CancelledError:
            if proc is not None:
                await _terminate_process(proc)
            raise
        except Exception:
            if proc is not None:
                await _terminate_process(proc)
        finally:
            if proc is not None:
                await _terminate_process(proc)

    def _schedule_cleanup(self, conv_id: str) -> None:
        if not conv_id or not self.cleanup_args or self._closed:
            return
        try:
            task = asyncio.get_running_loop().create_task(self._run_cleanup(conv_id))
            self._cleanup_tasks.add(task)
            task.add_done_callback(self._cleanup_tasks.discard)
        except RuntimeError:
            pass

    async def _evict_idle_sessions(self) -> None:
        to_close: list[_PersistentHarnessSession] = []
        async with self._pool_lock:
            now = time.monotonic()
            for k, s in list(self._sessions.items()):
                if s.lock.locked():
                    continue
                if (not s.alive()) or (now - s.last_used > self.session_idle_s):
                    self._sessions.pop(k, None)
                    to_close.append(s)
        for sess in to_close:
            await sess.close()

    async def _reserve_capacity_for_spawn(self) -> bool:
        """Atomically reserve one slot up to max_sessions, evicting only unlocked LRU workers if needed."""
        evicted: list[_PersistentHarnessSession] = []
        reserved = False
        async with self._pool_lock:
            if self._closed:
                raise RuntimeError("cli_harness_client_closed")
            now = time.monotonic()
            for k, s in list(self._sessions.items()):
                if not s.lock.locked() and ((not s.alive()) or (now - s.last_used > self.session_idle_s)):
                    self._sessions.pop(k, None)
                    evicted.append(s)
            while len(self._sessions) + self._spawning_count >= self.max_sessions:
                unlocked = [(k, s) for k, s in self._sessions.items() if not s.lock.locked()]
                if not unlocked:
                    break
                oldest_key, oldest_sess = min(unlocked, key=lambda kv: kv[1].last_used)
                self._sessions.pop(oldest_key, None)
                evicted.append(oldest_sess)
            if len(self._sessions) + self._spawning_count < self.max_sessions:
                self._spawning_count += 1
                reserved = True
        try:
            for sess in evicted:
                await sess.close()
        except BaseException:
            if reserved:
                async with self._pool_lock:
                    self._spawning_count = max(0, self._spawning_count - 1)
            raise
        return reserved

    async def _spawn_persistent_session(
        self,
        *,
        session_key: str,
        model: str,
        sys_digest: str,
        resume_id: str,
        initial_turns: int,
        store_path: Path | None,
        store_key: str,
    ) -> _PersistentHarnessSession:
        if self._closed:
            raise RuntimeError("cli_harness_client_closed")
        assert self.preset.build_persistent_argv is not None
        tmpdir = tempfile.TemporaryDirectory(prefix="relic-harness-sess-")
        argv = self.preset.build_persistent_argv(self.binary, model, resume_id, self.extra_args)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=tmpdir.name,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_SUBPROCESS_STREAM_LIMIT,
                start_new_session=True,
            )
        except Exception:
            tmpdir.cleanup()
            raise
        sess = _PersistentHarnessSession(
            session_key=session_key,
            model=model,
            system_digest=sys_digest,
            protocol=self.preset.protocol,
            proc=proc,
            tmpdir=tmpdir,
            store_path=store_path,
            store_key=store_key,
            conv_id=resume_id,
            turns=initial_turns,
            resumed=bool(resume_id),
        )
        sess.start_stderr_drain()
        return sess

    async def _complete_persistent(
        self,
        *,
        messages: Sequence[dict[str, Any]],
        model: str,
        timeout: float,
        session_key: str,
        session_store_path: Path | None,
        turn_images: Sequence[tuple[str, bytes]] = (),
        on_progress: Callable[[str], None] | None = None,
    ) -> str:
        def _notify(msg: str) -> None:
            if on_progress is not None:
                try:
                    on_progress(msg)
                except Exception:
                    pass

        if self._closed:
            raise RuntimeError("cli_harness_client_closed")
        deadline = time.monotonic() + max(1.0, float(timeout))
        await self._evict_idle_sessions()
        pool_key = (session_key, model)
        key_lock = self._key_locks.setdefault(pool_key, asyncio.Lock())
        sys_digest = system_prompt_digest(messages)
        store_key = f"{session_key}|{model}|{self._provider_sig}"

        async with key_lock:
            sess = self._sessions.get(pool_key)
            # Recycle if dead, corpus/rules changed, or max turns reached.
            if sess is not None and (
                not sess.alive()
                or sess.system_digest != sys_digest
                or sess.turns >= self.session_max_turns
            ):
                async with self._pool_lock:
                    self._sessions.pop(pool_key, None)
                old_conv = sess.conv_id
                await sess.close()
                _save_session_store_entry(session_store_path, store_key, None)
                self._schedule_cleanup(old_conv)
                sess = None

            if sess is None:
                if not await self._reserve_capacity_for_spawn():
                    # All persistent slots are busy with other chats; serve this turn via oneshot without exceeding max_sessions.
                    rem_oneshot = deadline - time.monotonic()
                    if rem_oneshot <= 0.5:
                        raise TimeoutError("persistent_capacity_timeout")
                    return await self._complete_oneshot(
                        messages=messages,
                        model=model,
                        timeout=rem_oneshot,
                        turn_images=turn_images,
                        on_progress=on_progress,
                    )
                try:
                    # Try to resume persisted per-chat conversation across server restarts if corpus & model match.
                    resume_id = ""
                    saved_turns = 0
                    if session_store_path is not None:
                        saved = _load_session_store(session_store_path).get(store_key)
                        if isinstance(saved, dict):
                            s_cid = str(saved.get("conversation_id") or "").strip()
                            s_dig = str(saved.get("system_digest") or "").strip()
                            s_turns = int(saved.get("turns") or 0)
                            if s_cid and s_dig == sys_digest and 0 < s_turns < self.session_max_turns:
                                resume_id = s_cid
                                saved_turns = s_turns
                            elif s_cid:
                                _save_session_store_entry(session_store_path, store_key, None)
                                self._schedule_cleanup(s_cid)

                    _notify("恢复群聊常驻记忆…" if resume_id else "启动常驻会话…")
                    sess = await self._spawn_persistent_session(
                        session_key=session_key,
                        model=model,
                        sys_digest=sys_digest,
                        resume_id=resume_id,
                        initial_turns=saved_turns,
                        store_path=session_store_path,
                        store_key=store_key,
                    )
                    async with self._pool_lock:
                        self._sessions[pool_key] = sess
                        self._spawning_count = max(0, self._spawning_count - 1)
                except BaseException:
                    async with self._pool_lock:
                        self._spawning_count = max(0, self._spawning_count - 1)
                    raise

            # Turn 1 (fresh session) sends full system+corpus+user; Turn 2+ / resumed sends compact user delta.
            is_followup = sess.turns > 0
            has_imgs = bool(turn_images)
            if is_followup:
                prompt_text, new_avoid = format_followup_for_cli(
                    messages,
                    sent_avoid=sess.sent_avoid_lines,
                    has_inline_images=has_imgs,
                )
            else:
                _, raw_user = _split_messages(messages)
                new_avoid = _extract_avoid_lines(raw_user)
                prompt_text = format_messages_for_cli(messages, has_inline_images=has_imgs)
            _notify(
                f"常驻会话第 {sess.turns + 1} 轮 · 发送增量上下文…"
                if is_followup
                else "常驻会话第 1 轮 · 灌入全量语料…"
            )
            try:
                rem = deadline - time.monotonic()
                if rem <= 0.5:
                    raise TimeoutError("persistent_session_timeout")
                async with sess.lock:
                    text = await sess.send_turn(
                        prompt_text,
                        timeout=rem,
                        turn_images=turn_images,
                        on_progress=on_progress,
                    )
                if new_avoid:
                    sess.sent_avoid_lines.update(new_avoid)
                if sess.conv_id and session_store_path is not None:
                    _save_session_store_entry(
                        session_store_path,
                        store_key,
                        {
                            "conversation_id": sess.conv_id,
                            "system_digest": sys_digest,
                            "turns": sess.turns,
                            "updated_at": int(time.time()),
                        },
                    )
                return text
            except asyncio.CancelledError:
                async with self._pool_lock:
                    self._sessions.pop(pool_key, None)
                await sess.close()
                raise
            except (HarnessToolCallError, HarnessQuotaError):
                async with self._pool_lock:
                    self._sessions.pop(pool_key, None)
                old_conv = sess.conv_id
                await sess.close()
                _save_session_store_entry(session_store_path, store_key, None)
                self._schedule_cleanup(old_conv)
                raise
            except Exception:
                # If a resumed or previously warm session broke mid-stream, recycle once if deadline budget remains.
                was_warm = is_followup or sess.resumed
                async with self._pool_lock:
                    self._sessions.pop(pool_key, None)
                old_conv = sess.conv_id
                await sess.close()
                _save_session_store_entry(session_store_path, store_key, None)
                self._schedule_cleanup(old_conv)
                rem_retry = deadline - time.monotonic()
                if (not was_warm) or rem_retry < 2.0:
                    raise
                if not await self._reserve_capacity_for_spawn():
                    return await self._complete_oneshot(
                        messages=messages, model=model, timeout=rem_retry, turn_images=turn_images
                    )
                try:
                    fresh = await self._spawn_persistent_session(
                        session_key=session_key,
                        model=model,
                        sys_digest=sys_digest,
                        resume_id="",
                        initial_turns=0,
                        store_path=session_store_path,
                        store_key=store_key,
                    )
                    async with self._pool_lock:
                        self._sessions[pool_key] = fresh
                        self._spawning_count = max(0, self._spawning_count - 1)
                except BaseException:
                    async with self._pool_lock:
                        self._spawning_count = max(0, self._spawning_count - 1)
                    raise
                try:
                    rem_after_spawn = deadline - time.monotonic()
                    if rem_after_spawn <= 0.5:
                        raise TimeoutError("persistent_retry_timeout")
                    _notify("重建常驻会话 · 灌入全量语料…")
                    _, raw_user_retry = _split_messages(messages)
                    retry_avoid = _extract_avoid_lines(raw_user_retry)
                    async with fresh.lock:
                        text = await fresh.send_turn(
                            format_messages_for_cli(messages, has_inline_images=bool(turn_images)),
                            timeout=rem_after_spawn,
                            turn_images=turn_images,
                            on_progress=on_progress,
                        )
                    if retry_avoid:
                        fresh.sent_avoid_lines.update(retry_avoid)
                    if fresh.conv_id and session_store_path is not None:
                        _save_session_store_entry(
                            session_store_path,
                            store_key,
                            {
                                "conversation_id": fresh.conv_id,
                                "system_digest": sys_digest,
                                "turns": fresh.turns,
                                "updated_at": int(time.time()),
                            },
                        )
                    return text
                except asyncio.CancelledError:
                    async with self._pool_lock:
                        self._sessions.pop(pool_key, None)
                    await fresh.close()
                    raise
                except Exception:
                    async with self._pool_lock:
                        self._sessions.pop(pool_key, None)
                    bad_conv = fresh.conv_id
                    await fresh.close()
                    _save_session_store_entry(session_store_path, store_key, None)
                    self._schedule_cleanup(bad_conv)
                    raise

    async def describe_image(
        self,
        jpeg: bytes,
        *,
        model: str,
        timeout: float = 25.0,
    ) -> str:
        """Safely inspect a single JPEG thumbnail in an isolated temp dir (allowing read ONLY on image.jpg)."""
        if not jpeg or self._closed:
            return ""
        prompt_text = (
            "请只查看当前目录下的 image.jpg，用一句简短中文（40字以内）概括图中的主体、动作、情绪和关键文字；"
            "不要复述无关细节，绝不执行任何命令、绝不读取其他文件，只直接输出这句描述本身。\n"
        )
        argv = self.preset.build_argv(self.binary, model, timeout, self.extra_args)
        conv_id = ""
        deadline = time.monotonic() + max(1.0, float(timeout))
        with tempfile.TemporaryDirectory(prefix="relic-vision-") as empty_cwd:
            img_path = (Path(empty_cwd) / "image.jpg").resolve()
            fd = os.open(str(img_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, jpeg)
            finally:
                os.close(fd)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=empty_cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_SUBPROCESS_STREAM_LIMIT,
                start_new_session=True,
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                prompt_bytes = prompt_text.encode("utf-8")

                if self.preset.protocol in ("stream_json", "claude_stream_json"):
                    events: list[dict[str, Any]] = []
                    stderr_tail: collections.deque[str] = collections.deque(maxlen=32)

                    async def _feed_stdin() -> None:
                        assert proc.stdin is not None
                        try:
                            proc.stdin.write(prompt_bytes)
                            await proc.stdin.drain()
                        finally:
                            if not proc.stdin.is_closing():
                                proc.stdin.close()

                    async def _consume_vision_stream() -> None:
                        nonlocal conv_id
                        assert proc.stdout is not None
                        while True:
                            raw_line = await proc.stdout.readline()
                            if not raw_line:
                                break
                            line = raw_line.decode("utf-8", errors="replace").strip()
                            if not line:
                                continue
                            try:
                                obj = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(obj, dict):
                                continue
                            if not conv_id and isinstance(obj.get("conversation_id"), str):
                                conv_id = obj["conversation_id"]
                            if _event_requests_tool(obj, allowed_read_path=img_path):
                                await _terminate_process(proc)
                                raise HarnessToolCallError("cli_harness_vision_tool_rejected")
                            events.append(obj)

                    rem = max(0.5, deadline - time.monotonic())
                    await asyncio.wait_for(
                        asyncio.gather(
                            _feed_stdin(),
                            _consume_vision_stream(),
                            _drain_stream_tail(proc.stderr, stderr_tail),
                        ),
                        timeout=rem,
                    )
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                    text, parsed_conv, err_text = _extract_stream_response(
                        events, protocol=self.preset.protocol
                    )
                    conv_id = conv_id or parsed_conv
                    combined_err = " ".join(filter(None, (err_text, " ".join(stderr_tail))))
                    if _QUOTA_TEXT_RE.search(combined_err):
                        raise HarnessQuotaError(combined_err[:240])
                    if err_text or proc.returncode != 0 or not text:
                        return ""
                    return re.sub(r"[\r\n\t]+", " ", text).strip()[:120]

                rem = max(0.5, deadline - time.monotonic())
                out_bytes, err_bytes = await asyncio.wait_for(
                    proc.communicate(input=prompt_bytes), timeout=rem
                )
                stderr_text = err_bytes.decode("utf-8", errors="replace").strip()
                if _QUOTA_TEXT_RE.search(stderr_text):
                    raise HarnessQuotaError(stderr_text[:240])
                if proc.returncode != 0:
                    return ""
                raw = out_bytes.decode("utf-8", errors="replace").strip()
                text = _extract_json_stdout(raw) if self.preset.protocol == "json_stdout" else raw
                return re.sub(r"[\r\n\t]+", " ", text).strip()[:120]
            except asyncio.CancelledError:
                await _terminate_process(proc)
                raise
            finally:
                await _terminate_process(proc)
                if conv_id and self.cleanup_args:
                    self._schedule_cleanup(conv_id)

    async def complete(
        self,
        *,
        messages: Sequence[dict[str, Any]],
        model: str,
        timeout: float = 120.0,
        session_key: str = "",
        session_store_path: Path | None = None,
        turn_images: Sequence[tuple[str, bytes]] = (),
        on_progress: Callable[[str], None] | None = None,
    ) -> str:
        if self._closed:
            raise RuntimeError("cli_harness_client_closed")
        if session_key and self._supports_persistent():
            return await self._complete_persistent(
                messages=messages,
                model=model,
                timeout=timeout,
                session_key=session_key,
                session_store_path=session_store_path,
                turn_images=turn_images,
                on_progress=on_progress,
            )
        return await self._complete_oneshot(
            messages=messages,
            model=model,
            timeout=timeout,
            turn_images=turn_images,
            on_progress=on_progress,
        )

    async def _complete_oneshot(
        self,
        *,
        messages: Sequence[dict[str, Any]],
        model: str,
        timeout: float = 120.0,
        turn_images: Sequence[tuple[str, bytes]] = (),
        on_progress: Callable[[str], None] | None = None,
    ) -> str:
        if self._closed:
            raise RuntimeError("cli_harness_client_closed")
        if on_progress is not None:
            try:
                on_progress("单次 CLI 推理中…")
            except Exception:
                pass

        prompt_text = format_messages_for_cli(messages, has_inline_images=bool(turn_images))
        prompt_bytes = prompt_text.encode("utf-8")
        argv = self.preset.build_argv(self.binary, model, timeout, self.extra_args)
        conv_id = ""
        deadline = time.monotonic() + max(1.0, float(timeout))

        with tempfile.TemporaryDirectory(prefix="relic-harness-") as empty_cwd:
            written_images = _write_turn_images(empty_cwd, turn_images)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=empty_cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_SUBPROCESS_STREAM_LIMIT,
                start_new_session=True,
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

                if self.preset.protocol in ("stream_json", "claude_stream_json"):
                    events: list[dict[str, Any]] = []
                    stderr_tail: collections.deque[str] = collections.deque(maxlen=32)

                    async def _feed_stdin() -> None:
                        assert proc.stdin is not None
                        try:
                            proc.stdin.write(prompt_bytes)
                            await proc.stdin.drain()
                        finally:
                            if not proc.stdin.is_closing():
                                proc.stdin.close()

                    progress = _StreamProgress(on_progress)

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
                            try:
                                obj = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(obj, dict):
                                continue
                            if not conv_id and isinstance(obj.get("conversation_id"), str):
                                conv_id = obj["conversation_id"]
                            if _event_requests_tool(obj, allowed_read_paths=written_images):
                                await _terminate_process(proc)
                                raise HarnessToolCallError("cli_harness_tool_call_rejected")
                            progress.report(obj)
                            events.append(obj)

                    rem = max(0.5, deadline - time.monotonic())
                    await asyncio.wait_for(
                        asyncio.gather(
                            _feed_stdin(),
                            _consume_stream(),
                            _drain_stream_tail(proc.stderr, stderr_tail),
                        ),
                        timeout=rem,
                    )
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                    stderr_text = " ".join(stderr_tail).strip()

                    text, parsed_conv, err_text = _extract_stream_response(
                        events, protocol=self.preset.protocol
                    )
                    conv_id = conv_id or parsed_conv
                    combined_err = " ".join(filter(None, (err_text, stderr_text)))
                    if err_text:
                        if _QUOTA_TEXT_RE.search(combined_err):
                            raise HarnessQuotaError(combined_err[:240])
                        raise RuntimeError(err_text[:240])
                    if proc.returncode != 0:
                        if _QUOTA_TEXT_RE.search(combined_err):
                            raise HarnessQuotaError(combined_err[:240])
                        raise RuntimeError(combined_err[:240] or f"harness_exit_{proc.returncode}")
                    if text and _QUOTA_TEXT_RE.search(text) and len(text) < 200 and "回复1" not in text:
                        raise HarnessQuotaError(text[:240])
                    return text

                rem = max(0.5, deadline - time.monotonic())
                out_bytes, err_bytes = await asyncio.wait_for(
                    proc.communicate(input=prompt_bytes), timeout=rem
                )
                stdout_text = out_bytes.decode("utf-8", errors="replace").strip()
                stderr_text = err_bytes.decode("utf-8", errors="replace").strip()
                if proc.returncode != 0:
                    combined = " ".join(filter(None, (stderr_text, stdout_text)))
                    if _QUOTA_TEXT_RE.search(combined):
                        raise HarnessQuotaError(combined[:240])
                    raise RuntimeError(combined[:240] or f"harness_exit_{proc.returncode}")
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
                    self._schedule_cleanup(conv_id)

    async def reset_sessions(self) -> int:
        """Drain current turns under their per-key locks, preserving saved IDs for resume."""
        async def drain(key: tuple[str, str], lock: asyncio.Lock) -> int:
            async with lock:
                session = self._sessions.pop(key, None)
                if session is None:
                    return 0
                await session.close()
                return 1

        workers = [
            drain(key, lock) for key, lock in self._key_locks.items()
            if key in self._sessions or lock.locked()
        ]
        return sum(await asyncio.gather(*workers))

    async def close(self) -> None:
        """Close all persistent worker processes on shutdown/reload while preserving saved session IDs for resume."""
        self._closed = True
        sessions = list(self._sessions.values())
        self._sessions.clear()
        self._key_locks.clear()
        for sess in sessions:
            await sess.close()
        for t in list(self._cleanup_tasks):
            t.cancel()
        if self._cleanup_tasks:
            await asyncio.gather(*list(self._cleanup_tasks), return_exceptions=True)
            self._cleanup_tasks.clear()


def _effective_harness(harness_cfg: dict[str, Any] | None) -> dict[str, Any]:
    if harness_cfg and harness_cfg.get("source") == "panel":
        return harness_cfg
    return harness_from_env(os.environ)


def harness_config_signature(harness_cfg: dict[str, Any] | None = None) -> tuple[str, ...]:
    cfg = _effective_harness(harness_cfg)
    return (
        *(f"{key}={cfg[key]}" for key in sorted(cfg) if key != "rev"),
        os.getenv("RELIC_HARNESS_SESSION_IDLE_S", ""),
        os.getenv("RELIC_HARNESS_MAX_SESSIONS", ""),
    )


def harness_env_signature() -> tuple[str, ...]:
    return harness_config_signature()


def resolve_harness_binary(cfg: dict[str, Any]) -> str:
    preset = DEFAULT_HARNESS_PRESETS.get(cfg.get("preset", ""))
    if not preset:
        return ""
    binary = cfg.get("binary") or preset.default_bin
    resolved = shutil.which(binary) if binary else None
    return os.path.abspath(resolved) if resolved else ""


def _env_bounded_int(name: str, default: int, *, lo: int, hi: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(lo, min(hi, int(float(raw))))
    except (ValueError, OverflowError):
        return default


def _env_bounded_float(name: str, default: float, *, lo: float, hi: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        if math.isfinite(val):
            return max(lo, min(hi, val))
    except ValueError:
        pass
    return default


def load_cli_harness_specs_from_env(
    *,
    env_float: Callable[[str, float], float],
    client_override: CliHarnessClient | None = None,
    harness_cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """A saved override replaces the entire environment configuration, even when disabled."""
    cfg = _effective_harness(harness_cfg)
    if not cfg.get("enabled"):
        return []
    resolved = resolve_harness_binary(cfg)
    if not resolved:
        return []
    preset = DEFAULT_HARNESS_PRESETS[cfg["preset"]]
    client = client_override
    if client is None or client.binary != resolved:
        try:
            extra_args = shlex.split(cfg.get("extra_args", ""))
            cleanup_args = shlex.split(cfg.get("cleanup_args", ""))
        except ValueError:
            return []
        client = CliHarnessClient(
            preset=preset,
            binary=resolved,
            extra_args=extra_args,
            cleanup_args=cleanup_args,
            session_mode=cfg.get("session_mode", "oneshot"),
            session_max_turns=cfg.get("session_max_turns", 24),
            session_idle_s=_env_bounded_float("RELIC_HARNESS_SESSION_IDLE_S", 1800.0, lo=60, hi=86400),
            max_sessions=_env_bounded_int("RELIC_HARNESS_MAX_SESSIONS", 16, lo=1, hi=64),
        )

    # A blank panel input lets the CLI choose its default. Preserve legacy env-only model labels.
    primary_model = cfg.get("primary_model") or (preset.preset_id if cfg["source"] == "env" else "")
    fast_model = cfg.get("fast_model")
    backup_model = cfg.get("backup_model")
    primary_pool = cfg.get("primary_pool") or "harness_primary"
    fast_pool = cfg.get("fast_pool") or primary_pool
    backup_pool = cfg.get("backup_pool") or "harness_backup"

    primary_to = env_float("RELIC_PRIMARY_TIMEOUT", 120.0)
    fast_to = env_float("RELIC_FAST_TIMEOUT", 45.0)
    backup_to = env_float("RELIC_BACKUP_TIMEOUT", 60.0)

    specs: list[dict[str, Any]] = [
        {
            "tier": "primary",
            "pool": primary_pool,
            "kind": "cli_harness",
            "client": client,
            "model": primary_model,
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


def load_cli_proactive_gate_spec(
    *,
    env_float: Callable[[str, float], float],
    client: CliHarnessClient | None,
    harness_cfg: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return an optional lightweight CLI model spec for proactive-turn gating (no corpus, oneshot)."""
    cfg = _effective_harness(harness_cfg)
    if not cfg.get("enabled") or client is None:
        return None
    proactive_model = str(cfg.get("proactive_model") or "").strip()
    if not proactive_model:
        return None
    return {
        "tier": "proactive_gate",
        "pool": "harness_proactive",
        "kind": "cli_harness",
        "client": client,
        "model": proactive_model,
        "timeout": env_float("RELIC_PROACTIVE_GATE_TIMEOUT", 20.0),
    }


async def probe_cli_harness(harness_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Probe only the draft command. Never reuse live workers, spawn cleanup or fall back to a relay."""
    start = time.monotonic()
    draft = harness_cfg if harness_cfg is not None else harness_from_env(os.environ)
    cfg = validate_harness_config(draft)
    model = cfg["primary_model"] or (cfg["preset"] if draft.get("source") == "env" else "")
    resolved = await asyncio.to_thread(resolve_harness_binary, cfg)
    reply = error = ""
    if not resolved:
        error = "未找到可执行文件，请检查命令、路径和执行权限。"
    else:
        client = CliHarnessClient(
            preset=DEFAULT_HARNESS_PRESETS[cfg["preset"]], binary=resolved,
            extra_args=shlex.split(cfg["extra_args"]),
        )
        try:
            async with asyncio.timeout(30):
                reply = await client.complete(
                    messages=[{"role": "user", "content": "只回复 OK"}],
                    model=model, timeout=30,
                )
            if not reply.strip():
                error = "命令未返回文本。"
        except TimeoutError:
            error = "连接超时（30 秒）。"
        except HarnessToolCallError:
            error = "已阻止工具调用。"
        except HarnessQuotaError:
            error = "额度耗尽或请求受限。"
        except Exception as exc:
            error = f"命令执行失败（{type(exc).__name__}）"
        finally:
            await client.close()
    return {
        "ok": not error, "latency_ms": round((time.monotonic() - start) * 1000),
        "reply": reply[:500], "resolved_binary": resolved, "error": error,
    }
