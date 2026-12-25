"""OneBot v11 / NapCat platform package."""

from relic.platforms.onebot.bridge import OneBotBridge
from relic.platforms.onebot.driver import OneBotV11Driver
from relic.platforms.onebot.parser import (
    ParsedMessage,
    cq_to_segments,
    onebot_event_to_incoming,
    parse_onebot_message,
)
from relic.platforms.onebot.sender import OneBotSender, validate_media_url
from relic.platforms.onebot.webui import NapCatWebUIClient, render_qr_data_uri

__all__ = [
    "NapCatWebUIClient",
    "OneBotBridge",
    "OneBotSender",
    "OneBotV11Driver",
    "ParsedMessage",
    "cq_to_segments",
    "onebot_event_to_incoming",
    "parse_onebot_message",
    "render_qr_data_uri",
    "validate_media_url",
]
