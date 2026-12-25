"""Shared web application context injected into modular FastAPI routers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException

from relic.pipeline.ingestion.enrichment import vector_model_key
from relic.platforms.onebot.webui import NapCatWebUIClient
from relic.runtime.manager import BotManager
from relic.storage.observability_repo import ObservabilityRepo
from relic.storage.panel import CharacterPanel
from relic.storage.registry_repo import RegistryRepo


@dataclass
class WebContext:
    reg: RegistryRepo
    manager: BotManager
    napcat: NapCatWebUIClient
    api_tester: Callable[[str, str, str], Any]

    def get_panel(self, bot_id: str) -> CharacterPanel:
        try:
            return self.manager.get_panel_cached(bot_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="角色不存在")

    def get_obs(self, bot_id: str) -> ObservabilityRepo:
        try:
            return self.manager.get_observability_repo(bot_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="角色不存在")

    def enrichment_payload(self, bot_id: str, store: CharacterPanel) -> dict[str, Any]:
        cfg = self.reg.get_api_config()
        vkey = vector_model_key(cfg.get("base_url", ""), cfg.get("embedding_model", ""))
        entry = self.reg.get(bot_id)
        job = self.manager.enrichment_jobs.get(bot_id.strip().lower())
        return dict(
            store.enrichment_status(vkey),
            auto_cards=bool(entry and entry["auto_cards_after"] is not None),
            auto_running=bool(job and job.auto_id is not None and job.running),
            running=bool(job and job.running),
            last_error=job.last_error if job else "",
        )
