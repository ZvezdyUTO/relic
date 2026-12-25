"""Router collection for Relic FastAPI control plane."""

from relic.web.routers.assets import build_assets_router
from relic.web.routers.bots import build_bots_router
from relic.web.routers.corpus import build_corpus_router
from relic.web.routers.observability import build_observability_router
from relic.web.routers.platform_ops import build_platform_ops_router
from relic.web.routers.simulate import build_simulate_router
from relic.web.routers.system import build_system_router

__all__ = [
    "build_assets_router",
    "build_bots_router",
    "build_corpus_router",
    "build_observability_router",
    "build_platform_ops_router",
    "build_simulate_router",
    "build_system_router",
]
