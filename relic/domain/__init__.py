"""Domain layer: pure typed models, normalized platform events, settings schemas, traces, and ports."""

from relic.domain.events import IncomingEvent, LoginStatus, OutboundAction, QuotedLookupResult, RoomInfo
from relic.domain.models import (
    BOT_SPEAKER,
    CARD_FIELDS,
    COOLDOWN_SECONDS,
    OWNER_SPEAKER,
    ChatRecord,
    ChatUtterance,
    CorpusBatch,
    CorpusItem,
    PersonaProfile,
    QuotedUtterance,
)
from relic.domain.pipeline import (
    CriticReport,
    DraftDecision,
    RecallReport,
    RetrievalPlan,
    TurnContext,
    TurnOutcome,
)
from relic.domain.settings import (
    SETTINGS_SCHEMA_VERSION,
    ApiConfig,
    BotAccountEntry,
    BotSettings,
    default_settings_dict,
    normalize_settings,
    validate_settings,
)
from relic.domain.trace import DecisionTrace, EventLogEntry

__all__ = [
    "APP_VERSION",
    "ApiConfig",
    "BOT_SPEAKER",
    "BotAccountEntry",
    "BotSettings",
    "CARD_FIELDS",
    "COOLDOWN_SECONDS",
    "ChatRecord",
    "ChatUtterance",
    "CorpusBatch",
    "CorpusItem",
    "CriticReport",
    "DecisionTrace",
    "DraftDecision",
    "EventLogEntry",
    "IncomingEvent",
    "LoginStatus",
    "OWNER_SPEAKER",
    "OutboundAction",
    "PersonaProfile",
    "QuotedLookupResult",
    "QuotedUtterance",
    "RecallReport",
    "RetrievalPlan",
    "RoomInfo",
    "SETTINGS_SCHEMA_VERSION",
    "TurnContext",
    "TurnOutcome",
    "default_settings_dict",
    "normalize_settings",
    "validate_settings",
]
