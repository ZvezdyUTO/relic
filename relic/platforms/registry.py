"""Central platform driver registry for multi-IM extensibility."""

from __future__ import annotations

from typing import Any

from relic.domain.ports import PlatformDriver
from relic.platforms.onebot.driver import OneBotV11Driver
from relic.platforms.webhook.driver import GenericWebhookDriver


class PlatformRegistry:
    def __init__(self) -> None:
        self._drivers: dict[str, PlatformDriver] = {}

    def register(self, driver: PlatformDriver) -> None:
        pid = driver.platform_id.strip().lower()
        if not pid:
            raise ValueError("platform_id cannot be empty")
        self._drivers[pid] = driver

    def get(self, platform_id: str) -> PlatformDriver:
        pid = (platform_id or "onebot_v11").strip().lower()
        driver = self._drivers.get(pid)
        if driver is None:
            raise ValueError(f"不支持的消息平台类型：{pid}")
        return driver

    def list_descriptors(self) -> list[dict[str, Any]]:
        return [
            {
                "id": d.platform_id,
                "name": d.display_name,
                "supports_webui_login": d.supports_webui_login,
                "supports_webhook_ingress": d.supports_webhook_ingress,
            }
            for d in self._drivers.values()
        ]


DEFAULT_PLATFORM_REGISTRY = PlatformRegistry()
DEFAULT_PLATFORM_REGISTRY.register(OneBotV11Driver())
DEFAULT_PLATFORM_REGISTRY.register(GenericWebhookDriver())


def register_platform_driver(driver: PlatformDriver) -> None:
    DEFAULT_PLATFORM_REGISTRY.register(driver)


def get_platform_driver(platform_id: str = "onebot_v11") -> PlatformDriver:
    return DEFAULT_PLATFORM_REGISTRY.get(platform_id)


def list_platform_descriptors() -> list[dict[str, Any]]:
    return DEFAULT_PLATFORM_REGISTRY.list_descriptors()
