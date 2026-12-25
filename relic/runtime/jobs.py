"""Background corpus enrichment job runner with immediate cancellation & epoch guard."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from relic.observability.logger import get_logger
from relic.pipeline.ingestion.enrichment import enrich_corpus
from relic.providers.openai_compat import make_openai_client

log = get_logger("runtime.jobs")


class EnrichmentJob:
    """In-process asyncio corpus enrichment job (manual batch or background auto-card)."""

    def __init__(self, auto_id: int | None = None) -> None:
        self.auto_id = auto_id
        self.stop_event = asyncio.Event()
        self.done = False
        self.last_error = ""
        self.task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return (not self.done) and (self.task is not None) and (not self.task.done())

    def cancel(self) -> None:
        self.stop_event.set()
        if self.task and not self.task.done():
            self.task.cancel()

    def start(
        self,
        store: Any,
        cfg: dict[str, Any],
        options: dict[str, Any],
        *,
        should_save: Callable[[], bool] | None = None,
    ) -> None:
        self.task = asyncio.create_task(self._run(store, cfg, options, should_save=should_save))

    async def _run(
        self,
        store: Any,
        cfg: dict[str, Any],
        options: dict[str, Any],
        *,
        should_save: Callable[[], bool] | None = None,
    ) -> None:
        client = None
        try:
            if self.stop_event.is_set() or (should_save is not None and not should_save()):
                return
            client = make_openai_client(cfg["api_key"], cfg["base_url"])
            await enrich_corpus(
                store,
                client,
                cfg,
                stop=self.stop_event,
                auto_id=self.auto_id,
                should_save=should_save,
                **options,
            )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.last_error = type(exc).__name__
            if self.auto_id is not None:
                try:
                    await asyncio.to_thread(store.defer_card, self.auto_id)
                except Exception:
                    pass
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass
            if self.auto_id is not None:
                log.info(
                    "auto card %s -> %s",
                    self.auto_id,
                    self.last_error or ("cancelled" if self.stop_event.is_set() else "done"),
                )
            self.done = True
