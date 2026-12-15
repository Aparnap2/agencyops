"""Tests for event-driven webhook ingestion, idempotency, retries, and FastAPI routes."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from domainkit.api import app
from domainkit.analytics import load_persisted_findings
from domainkit.config import AppConfig
from domainkit.db import get_connection
from domainkit.events import (
    EventEnvelope,
    get_inbox_status_counts,
    ingest_event,
    process_pending_events,
)
from domainkit.importer import ensure_demo_data_loaded
from domainkit.seed import generate_demo_csvs


@pytest.fixture()
def event_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, AppConfig]:
    db_path = tmp_path / "events_test.db"
    demo_dir = tmp_path / "demo"
    generate_demo_csvs(demo_dir)
    ensure_demo_data_loaded(db_path, demo_dir)
    monkeypatch.setenv("AGENCYOPS_DB_PATH", str(db_path))
    cfg = AppConfig(db_path=db_path)
    return db_path, cfg


def test_event_idempotency_and_all_six_event_types(
    event_env: tuple[Path, AppConfig],
) -> None:
    db_path, cfg = event_env

    # 1. project.created
    ev1 = EventEnvelope(
        event_id="evt_001",
        event_type="project.created",
        occurred_at="2026-12-15T10:00:00Z",
        aggregate_type="project",
        aggregate_id="PRJ-099",
        data={
            "client_id": "CLI-001",
            "name": "Event-Driven Portal",
            "billing_type": "fixed_fee",
            "budget_paise": 10_000_000,
            "recognized_revenue_paise": 8_000_000,
        },
    )
    assert ingest_event(db_path, ev1).status == "accepted"
    # Duplicate event_id must be ignored
    assert ingest_event(db_path, ev1).status == "duplicate_ignored"

    # 2. project.budget_updated (reduce PRJ-003 budget to trigger budget warning)
    ev2 = EventEnvelope(
        event_id="evt_002",
        event_type="project.budget_updated",
        occurred_at="2026-12-15T10:01:00Z",
        aggregate_type="project",
        aggregate_id="PRJ-003",
        data={"budget_paise": 15_000_000},
    )
    ingest_event(db_path, ev2)

    # 3. time_entry.created
    ev3 = EventEnvelope(
        event_id="evt_003",
        event_type="time_entry.created",
        occurred_at="2026-12-15T10:02:00Z",
        aggregate_type="time_entry",
        aggregate_id="TE-9001",
        data={
            "project_id": "PRJ-099",
            "member_id": "MEM-001",
            "work_date": "2026-12-12",
            "hours": 8.0,
            "billable": 1,
            "billed": 0,
        },
    )
    ingest_event(db_path, ev3)

    # 4. time_entry.approved
    ev4 = EventEnvelope(
        event_id="evt_004",
        event_type="time_entry.approved",
        occurred_at="2026-12-15T10:03:00Z",
        aggregate_type="time_entry",
        aggregate_id="TE-9001",
        data={},
    )
    ingest_event(db_path, ev4)

    # 5. invoice.created
    ev5 = EventEnvelope(
        event_id="evt_005",
        event_type="invoice.created",
        occurred_at="2026-12-15T10:04:00Z",
        aggregate_type="invoice",
        aggregate_id="INV-099",
        data={
            "client_id": "CLI-001",
            "project_id": "PRJ-099",
            "due_date": "2026-12-25",
            "amount_paise": 5_000_000,
        },
    )
    ingest_event(db_path, ev5)

    # 6. invoice.payment_received
    ev6 = EventEnvelope(
        event_id="evt_006",
        event_type="invoice.payment_received",
        occurred_at="2026-12-15T10:05:00Z",
        aggregate_type="invoice",
        aggregate_id="INV-099",
        data={"payment_id": "PAY-099", "amount_paise": 5_000_000},
    )
    ingest_event(db_path, ev6)

    res = process_pending_events(db_path, cfg)
    assert res["processed"] == 6
    assert res["failed"] == 0

    counts = get_inbox_status_counts(db_path)
    assert counts["processed"] == 6

    conn = get_connection(db_path)
    try:
        inv_status = conn.execute(
            "SELECT status FROM invoices WHERE invoice_id = 'INV-099'"
        ).fetchone()[0]
        assert inv_status == "paid"
    finally:
        conn.close()

    # PRJ-003 budget reduction should have created a budget finding
    findings = {f.finding_id for f in load_persisted_findings(db_path)}
    assert "FND-BUDGET-PRJ-003" in findings


def test_event_retry_and_bounded_failure(
    event_env: tuple[Path, AppConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path, cfg = event_env

    # 1. Permanent error (non-existent project) fails immediately without wasting retries
    perm_ev = EventEnvelope(
        event_id="evt_perm_1",
        event_type="project.budget_updated",
        occurred_at="2026-12-15T10:10:00Z",
        aggregate_type="project",
        aggregate_id="PRJ-NONEXISTENT",
        data={"budget_paise": 1000},
    )
    ingest_event(db_path, perm_ev)
    assert process_pending_events(db_path, cfg)["failed"] == 1

    # 2. Transient error retries up to MAX_EVENT_RETRIES (3) then marks failed
    trans_ev = EventEnvelope(
        event_id="evt_trans_1",
        event_type="project.budget_updated",
        occurred_at="2026-12-15T10:11:00Z",
        aggregate_type="project",
        aggregate_id="PRJ-003",
        data={"budget_paise": 40_000_000},
    )
    ingest_event(db_path, trans_ev)

    def _raise_transient(_conn: object, _env: object) -> None:
        raise OSError("Simulated transient I/O error")

    monkeypatch.setattr("domainkit.events._apply_event", _raise_transient)
    assert process_pending_events(db_path, cfg)["retried"] == 1
    assert process_pending_events(db_path, cfg)["retried"] == 1
    assert process_pending_events(db_path, cfg)["failed"] == 1
    assert get_inbox_status_counts(db_path)["failed"] == 2


def test_fastapi_webhook_endpoint(event_env: tuple[Path, AppConfig]) -> None:
    db_path, _ = event_env
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

        payload = {
            "event_id": "evt_api_001",
            "event_type": "invoice.payment_received",
            "schema_version": 1,
            "occurred_at": "2026-12-15T10:30:00Z",
            "source": "mockoon",
            "aggregate_type": "invoice",
            "aggregate_id": "INV-007",
            "data": {"payment_id": "PAY-API-001", "amount_paise": 7000000},
        }
        r1 = client.post("/webhooks/mockoon", json=payload)
        assert r1.status_code == 200
        assert r1.json()["status"] == "accepted"

        r2 = client.post("/webhooks/mockoon", json=payload)
        assert r2.status_code == 200
        assert r2.json()["status"] == "duplicate_ignored"

        proc = client.post("/events/process")
        assert proc.status_code == 200
        events_resp = client.get("/events")
        assert events_resp.status_code == 200
        assert events_resp.json()["counts"]["processed"] >= 1


def test_pending_event_recovered_on_fastapi_restart(
    event_env: tuple[Path, AppConfig],
) -> None:
    """Accepted pending events in SQLite are recovered when FastAPI starts."""
    db_path, _ = event_env
    ev = EventEnvelope(
        event_id="evt_restart_recover_001",
        event_type="project.budget_updated",
        occurred_at="2026-12-15T11:00:00Z",
        aggregate_type="project",
        aggregate_id="PRJ-003",
        data={"budget_paise": 15_000_000},
    )
    assert ingest_event(db_path, ev).status == "accepted"
    assert get_inbox_status_counts(db_path)["pending"] == 1

    # Entering TestClient(app) runs FastAPI lifespan startup recovery
    with TestClient(app) as client:
        events_resp = client.get("/events")
        assert events_resp.status_code == 200
        counts = events_resp.json()["counts"]
        assert counts["pending"] == 0
        assert counts["processed"] >= 1
