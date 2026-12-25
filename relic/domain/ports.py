"""Extension protocols (ports) decoupling platforms, storage, providers, and algorithm stages."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from relic.domain.events import IncomingEvent, LoginStatus, QuotedLookupResult, RoomInfo
from relic.domain.models import ChatRecord
from relic.domain.pipeline import CriticReport, DraftDecision, RetrievalPlan, TurnContext


@runtime_checkable
class PlatformConnection(Protocol):
    """Long-lived inbound connection (e.g. WebSocket bridge or polling loop) or passive webhook holder."""

    @property
    def connected(self) -> bool: ...

    async def run(self) -> None: ...

    def stop(self) -> None: ...


@runtime_checkable
class PlatformSender(Protocol):
    """Outbound delivery and optional message/media lookup capability for a messaging platform."""

    stickers: dict[str, str]

    async def __call__(
        self,
        chat_type: str,
        chat_id: str,
        action: dict[str, Any],
        line: str | None = None,
        index: int = 0,
    ) -> str: ...

    async def get_group_list(self) -> list[tuple[str, str]]: ...

    async def lookup_message(
        self,
        chat: str,
        mid: str,
        *,
        self_id: str = "",
        bot_name: str = "机器人",
        owner: str | None = None,
    ) -> dict[str, Any] | None: ...

    async def lookup(self, chat: str, mid: str) -> list[tuple[str, str]]: ...

    async def download(self, mid: str, kind: str, resource: str) -> bytes: ...


@runtime_checkable
class PlatformDriver(Protocol):
    """Factory & descriptor for an IM platform integration."""

    platform_id: str
    display_name: str
    supports_webui_login: bool
    supports_webhook_ingress: bool

    def validate_config(self, entry: dict[str, Any]) -> None: ...

    def parse_raw_event(
        self,
        raw_event: dict[str, Any],
        *,
        bound_self_id: str = "",
        bot_name: str = "机器人",
    ) -> IncomingEvent | None: ...

    def create_runtime_transport(
        self,
        *,
        entry: dict[str, Any],
        stickers_dir: Path,
        on_raw_event: Callable[[dict[str, Any]], None],
        on_status: Callable[[str], None],
        on_connected: Callable[[], Any],
        verify_identity: Callable[[str], Any],
    ) -> tuple[PlatformConnection, PlatformSender]: ...

    async def probe_login_status(
        self,
        entry: dict[str, Any],
        *,
        runtime_connected: bool = False,
        webui_client: Any = None,
    ) -> dict[str, Any]: ...

    async def refresh_login_qrcode(
        self,
        entry: dict[str, Any],
        *,
        webui_client: Any = None,
    ) -> dict[str, Any]: ...

    async def quick_login(
        self,
        entry: dict[str, Any],
        *,
        uin: str,
        bound_self_id: str = "",
        webui_client: Any = None,
    ) -> dict[str, Any]: ...

    async def fetch_offline_rooms(
        self,
        entry: dict[str, Any],
        *,
        expected_self_id: str = "",
        webui_client: Any = None,
    ) -> list[tuple[str, str]]: ...


@runtime_checkable
class ChatLogParser(Protocol):
    """Pluggable chat export log parser."""

    format_id: str

    def can_parse(self, raw_text: str, fmt_hint: str, filename: str) -> bool: ...

    def parse(self, raw_text: str, filename: str = "") -> list[ChatRecord]: ...


@runtime_checkable
class RecallRoute(Protocol):
    """Pluggable candidate recall route participating in RRF hybrid fusion."""

    route_id: str
    default_weight: float

    async def recall(self, ctx: Any) -> list[tuple[int, float]]: ...


@runtime_checkable
class PostReranker(Protocol):
    """Optional post-MMR reranker hook (e.g. Cross-Encoder or LLM listwise reranker)."""

    name: str

    async def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class RetrievalPlanner(Protocol):
    async def plan(self, ctx: TurnContext) -> RetrievalPlan: ...


@runtime_checkable
class ReplySelector(Protocol):
    async def select(
        self,
        ctx: TurnContext,
        candidates: list[dict[str, Any]],
        plan: RetrievalPlan,
    ) -> tuple[DraftDecision, dict[str, dict[str, Any]]]: ...


@runtime_checkable
class ReplyCritic(Protocol):
    async def critique(
        self,
        ctx: TurnContext,
        draft: DraftDecision,
        corpus_map: dict[str, dict[str, Any]],
        plan: RetrievalPlan,
    ) -> CriticReport: ...
