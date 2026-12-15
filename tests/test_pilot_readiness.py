"""Pilot-readiness verification: concurrency, malformed payloads, and realistic business scenarios."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from domainkit.analyst import run_weekly_analysis
from domainkit.analytics import compute_business_overview, detect_and_persist_findings
from domainkit.api import app
from domainkit.config import AppConfig
from domainkit.db import get_connection
from domainkit.events import EventEnvelope, ingest_event, process_pending_events
from domainkit.importer import ensure_demo_data_loaded
from domainkit.seed import generate_demo_csvs


@pytest.fixture()
def pilot_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, AppConfig]:
    db_path = tmp_path / "pilot_test.db"
    demo_dir = tmp_path / "demo"
    generate_demo_csvs(demo_dir)
    ensure_demo_data_loaded(db_path, demo_dir)
    monkeypatch.setenv("AGENCYOPS_DB_PATH", str(db_path))
    cfg = AppConfig(db_path=db_path, openrouter_api_key=None, phoenix_enabled=False)
    return db_path, cfg


def test_concurrent_duplicate_and_unique_events(pilot_env: tuple[Path, AppConfig]) -> None:
    """Concurrent ingestion of duplicate and unique events causes zero duplicate mutations."""
    db_path, cfg = pilot_env

    # 10 threads all send the same event_id concurrently
    shared_event = EventEnvelope(
        event_id="evt_concurrent_pay_1",
        event_type="invoice.payment_received",
        occurred_at="2026-12-15T11:00:00Z",
        aggregate_type="invoice",
        aggregate_id="INV-007",
        data={"payment_id": "PAY-CONC-1", "amount_paise": 2_000_000},
    )

    def _ingest_one(_i: int) -> str:
        return ingest_event(db_path, shared_event).status

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_ingest_one, range(10)))

    assert results.count("accepted") == 1
    assert results.count("duplicate_ignored") == 9

    # Concurrent processing passes should apply the payment exactly once
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: process_pending_events(db_path, cfg), range(4)))

    conn = get_connection(db_path)
    try:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM payments WHERE payment_id = 'PAY-CONC-1'"
        ).fetchone()[0]
        assert cnt == 1
    finally:
        conn.close()


def test_malformed_webhook_payload_rejected_cleanly(pilot_env: tuple[Path, AppConfig]) -> None:
    """Malformed webhook payloads return HTTP 422 and leave zero inbox/business mutations."""
    db_path, _ = pilot_env
    with TestClient(app) as client:
        bad_payload = {
            "event_id": "evt_bad_payload",
            "event_type": "unsupported.event_type",
            "occurred_at": "2026-12-15T11:00:00Z",
            "aggregate_type": "project",
            "aggregate_id": "PRJ-001",
            "data": {},
        }
        resp = client.post("/webhooks/mockoon", json=bad_payload)
        assert resp.status_code == 422

    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM event_inbox WHERE event_id = 'evt_bad_payload'"
        ).fetchone()
        assert row is None
    finally:
        conn.close()


def test_provider_outage_falls_back_safely(pilot_env: tuple[Path, AppConfig]) -> None:
    """Provider connection outage never crashes core weekly review."""
    db_path, _ = pilot_env
    cfg_with_key = AppConfig(
        db_path=db_path,
        openrouter_api_key="sk-or-test",
        openrouter_model="meta/muse-ember-1.1:free",
        phoenix_enabled=False,
    )
    with patch(
        "domainkit.analyst.run_pydantic_ai_analyst",
        side_effect=ConnectionError("OpenRouter unreachable"),
    ):
        run_id, report, err = run_weekly_analysis(db_path, cfg_with_key)

    assert run_id.startswith("RUN-")
    assert report.mode == "deterministic_fallback"
    assert err is not None and "ConnectionError" in err


def test_partial_payments_and_full_settlement_lifecycle(
    pilot_env: tuple[Path, AppConfig],
) -> None:
    """Two partial payments on INV-007 update outstanding balance and settle invoice."""
    db_path, cfg = pilot_env
    # INV-007 starts at 12,000,000 paise with 5,000,000 paid -> 7,000,000 outstanding
    ov_before = compute_business_overview(db_path, cfg)
    inv7_before = next(
        i for i in ov_before.receivables_aging.overdue_invoices if i.invoice_id == "INV-007"
    )
    assert inv7_before.outstanding_paise == 7_000_000

    # Partial payment #1: 3,000,000 paise -> 4,000,000 remaining, status='partial'
    ingest_event(
        db_path,
        EventEnvelope(
            event_id="evt_part_1",
            event_type="invoice.payment_received",
            occurred_at="2026-12-15T11:05:00Z",
            aggregate_type="invoice",
            aggregate_id="INV-007",
            data={"payment_id": "PAY-PART-1", "amount_paise": 3_000_000},
        ),
    )
    process_pending_events(db_path, cfg)

    ov_mid = compute_business_overview(db_path, cfg)
    inv7_mid = next(
        i for i in ov_mid.receivables_aging.overdue_invoices if i.invoice_id == "INV-007"
    )
    assert inv7_mid.outstanding_paise == 4_000_000

    # Partial payment #2: 4,000,000 paise -> 0 remaining, invoice disappears from overdue
    ingest_event(
        db_path,
        EventEnvelope(
            event_id="evt_part_2",
            event_type="invoice.payment_received",
            occurred_at="2026-12-15T11:06:00Z",
            aggregate_type="invoice",
            aggregate_id="INV-007",
            data={"payment_id": "PAY-PART-2", "amount_paise": 4_000_000},
        ),
    )
    process_pending_events(db_path, cfg)

    ov_after = compute_business_overview(db_path, cfg)
    assert all(i.invoice_id != "INV-007" for i in ov_after.receivables_aging.overdue_invoices)


def test_budget_overrun_and_negative_margin_project(
    pilot_env: tuple[Path, AppConfig],
) -> None:
    """Budget overrun (>100%) and unprofitable (<0% margin) project are accurately flagged."""
    db_path, cfg = pilot_env

    # Create a project with small budget and recognized revenue, then log heavy senior hours
    ingest_event(
        db_path,
        EventEnvelope(
            event_id="evt_unprof_proj",
            event_type="project.created",
            occurred_at="2026-12-15T11:10:00Z",
            aggregate_type="project",
            aggregate_id="PRJ-LOSS-1",
            data={
                "client_id": "CLI-001",
                "name": "Underpriced Fixed-Fee Build",
                "billing_type": "fixed_fee",
                "budget_paise": 2_000_000,  # 20,000 INR
                "recognized_revenue_paise": 2_000_000,
            },
        ),
    )
    # MEM-001 costs 350,000 paise/hr -> 10 hrs = 3,500,000 paise (175% budget, -75% margin)
    ingest_event(
        db_path,
        EventEnvelope(
            event_id="evt_unprof_te",
            event_type="time_entry.created",
            occurred_at="2026-12-15T11:11:00Z",
            aggregate_type="time_entry",
            aggregate_id="TE-LOSS-1",
            data={
                "project_id": "PRJ-LOSS-1",
                "member_id": "MEM-001",
                "work_date": "2026-12-12",
                "hours": 10.0,
                "billable": 1,
                "billed": 1,
            },
        ),
    )
    process_pending_events(db_path, cfg)

    ov = compute_business_overview(db_path, cfg)
    prj = next(p for p in ov.project_metrics if p.project_id == "PRJ-LOSS-1")
    assert prj.budget_consumption_pct == 175.0
    assert prj.delivery_margin_pct == -75.0

    findings = {f.finding_id: f for f in detect_and_persist_findings(db_path, cfg)}
    assert findings["FND-BUDGET-PRJ-LOSS-1"].severity == "high"
    assert findings["FND-MARGIN-PRJ-LOSS-1"].severity == "high"
