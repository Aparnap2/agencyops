"""FastAPI webhook receiver and asyncio background event processor."""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException

from domainkit.config import load_config
from domainkit.events import (
    EventEnvelope,
    IngestResult,
    get_inbox_status_counts,
    list_inbox_events,
    ingest_event,
    process_pending_events,
)
from domainkit.importer import ensure_demo_data_loaded


async def _event_worker_loop() -> None:
    """Background asyncio worker polling SQLite event_inbox every second."""
    cfg = load_config()
    while True:
        try:
            process_pending_events(cfg.db_path, cfg)
        except Exception:
            # Individual event errors are persisted to event_inbox.last_error
            pass
        await asyncio.sleep(1.0)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize SQLite demo state and start recoverable background event worker."""
    cfg = load_config()
    ensure_demo_data_loaded(cfg.db_path)
    # Recover any pending events left over from a prior run
    process_pending_events(cfg.db_path, cfg)
    task = asyncio.create_task(_event_worker_loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


app = FastAPI(
    title="DomainKit — AgencyOps Event Ingestion API",
    version="0.1.0",
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict[str, object]:
    """Return API health and event inbox counts."""
    cfg = load_config()
    return {
        "status": "ok",
        "db_path": str(cfg.db_path),
        "inbox_counts": get_inbox_status_counts(cfg.db_path),
    }


@app.post("/webhooks/mockoon", response_model=IngestResult)
def receive_mockoon_webhook(envelope: EventEnvelope) -> IngestResult:
    """Validate, deduplicate, and durably persist an incoming Mockoon webhook event."""
    cfg = load_config()
    try:
        return ingest_event(cfg.db_path, envelope)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Ingestion failed: {exc}") from exc


@app.get("/events")
def get_events(limit: int = 50) -> dict[str, object]:
    """Return recent events from the durable event inbox."""
    cfg = load_config()
    return {
        "counts": get_inbox_status_counts(cfg.db_path),
        "events": list_inbox_events(cfg.db_path, limit=limit),
    }


@app.post("/events/process")
def trigger_event_processing() -> dict[str, int]:
    """Manually trigger one synchronous processing pass over pending events."""
    cfg = load_config()
    return process_pending_events(cfg.db_path, cfg)
