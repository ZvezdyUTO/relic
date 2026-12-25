"""Multi-platform messaging layer."""

from relic.platforms.registry import (
    DEFAULT_PLATFORM_REGISTRY,
    PlatformRegistry,
    get_platform_driver,
    list_platform_descriptors,
    register_platform_driver,
)

__all__ = [
    "DEFAULT_PLATFORM_REGISTRY",
    "PlatformRegistry",
    "get_platform_driver",
    "list_platform_descriptors",
    "register_platform_driver",
]
