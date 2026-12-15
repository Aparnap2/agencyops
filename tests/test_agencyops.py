"""Unit and integration tests for DomainKit — AgencyOps Intelligence MVP."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from domainkit.analyst import run_weekly_analysis
from domainkit.analytics import (
    compute_business_overview,
    detect_and_persist_findings,
    validate_evidence_refs,
)
from domainkit.config import AppConfig
from domainkit.db import get_connection
from domainkit.feedback import (
    export_evaluation_cases_jsonl,
    get_execution_history,
    submit_feedback,
)
from domainkit.importer import ensure_demo_data_loaded, import_csv_bytes
from domainkit.llm import verify_and_enrich_output
from domainkit.models import (
    EvidenceRef,
    LLMFindingExplanation,
    LLMWeeklyReviewOutput,
    ProposedEvidenceRef,
)
from domainkit.seed import generate_demo_csvs
from domainkit.tools import (
    ReadOnlyToolRegistry,
    ToolCallLimitExceeded,
    ToolNotAllowedError,
)


@pytest.fixture()
def temp_env(tmp_path: Path) -> tuple[Path, AppConfig, Path]:
    db_path = tmp_path / "test_agencyops.db"
    demo_dir = tmp_path / "demo"
    generate_demo_csvs(demo_dir)
    cfg = AppConfig(db_path=db_path, openrouter_api_key=None, phoenix_enabled=False)
    ensure_demo_data_loaded(db_path, demo_dir)
    return db_path, cfg, demo_dir


def test_demo_seed_counts_and_reproducibility(temp_env: tuple[Path, AppConfig, Path]) -> None:
    db_path, _, _ = temp_env
    conn = get_connection(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 5
        assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 8
        assert conn.execute("SELECT COUNT(*) FROM team_cost_rates").fetchone()[0] == 15
        assert conn.execute("SELECT COUNT(*) FROM time_entries").fetchone()[0] >= 100
        assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 15
        assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 10
    finally:
        conn.close()


def test_deterministic_kpis_and_incomplete_cost_handling(
    temp_env: tuple[Path, AppConfig, Path],
) -> None:
    db_path, cfg, _ = temp_env
    overview = compute_business_overview(db_path, cfg)

    assert overview.total_recognized_revenue_paise > 0
    assert overview.overdue_receivables_paise > 0
    assert overview.team_utilization_pct > 0
    # PRJ-008 has MEM-015 with missing cost rate -> overall margin must be None (incomplete)
    assert overview.overall_delivery_margin_pct is None
    prj8 = next(p for p in overview.project_metrics if p.project_id == "PRJ-008")
    assert prj8.is_complete is False
    assert prj8.delivery_cost_paise is None


def test_all_five_seeded_anomalies_detected_with_verified_evidence(
    temp_env: tuple[Path, AppConfig, Path],
) -> None:
    db_path, cfg, _ = temp_env
    findings = detect_and_persist_findings(db_path, cfg)
    rules = {f.rule_id for f in findings}

    assert "RULE_BUDGET_CONSUMPTION_HIGH" in rules
    assert "RULE_LOW_DELIVERY_MARGIN" in rules
    assert "RULE_INVOICE_OVERDUE" in rules
    assert "RULE_UNBILLED_HOURS_HIGH" in rules
    assert "RULE_MISSING_SOURCE_DATA" in rules

    for f in findings:
        assert len(f.evidence_refs) > 0
        assert all(ref.verified for ref in f.evidence_refs)


def test_reimport_identical_csv_does_not_duplicate(
    temp_env: tuple[Path, AppConfig, Path],
) -> None:
    db_path, _, demo_dir = temp_env
    clients_bytes = (demo_dir / "clients.csv").read_bytes()
    res = import_csv_bytes(db_path, "clients", "clients.csv", clients_bytes)
    assert res.status == "duplicate_skipped"

    conn = get_connection(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 5
    finally:
        conn.close()


def test_invalid_csv_rejected_without_partial_writes(
    temp_env: tuple[Path, AppConfig, Path],
) -> None:
    db_path, _, _ = temp_env
    bad_csv = (
        b"client_id,name,industry,status,created_at\n"
        b"CLI-999,Good Client,SaaS,active,2026-12-01T00:00:00Z\n"
        b"CLI-999,Duplicate PK,SaaS,active,2026-12-01T00:00:00Z\n"
    )
    res = import_csv_bytes(db_path, "clients", "bad_clients.csv", bad_csv)
    assert res.status == "failed"
    assert res.invalid_rows == 1

    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT 1 FROM clients WHERE client_id = 'CLI-999'").fetchone()
        assert row is None
    finally:
        conn.close()


def test_tool_registry_allowlist_and_call_limit(
    temp_env: tuple[Path, AppConfig, Path],
) -> None:
    db_path, cfg, _ = temp_env
    run_id, _, _ = run_weekly_analysis(db_path, cfg)
    registry = ReadOnlyToolRegistry(db_path, cfg, run_id)

    with pytest.raises(ToolNotAllowedError):
        registry.execute("execute_arbitrary_sql", {"sql": "DROP TABLE clients"})

    for _ in range(cfg.max_analyst_tool_calls):
        out = registry.execute("get_business_overview", {})
        assert "team_utilization_pct" in out

    with pytest.raises(ToolCallLimitExceeded):
        registry.execute("get_business_overview", {})


def test_deterministic_fallback_and_evidence_validation(
    temp_env: tuple[Path, AppConfig, Path],
) -> None:
    db_path, cfg, _ = temp_env
    run_id, report, err = run_weekly_analysis(db_path, cfg)

    assert err is None
    assert report.mode == "deterministic_fallback"
    assert len(report.findings) >= 5

    # Fabricated evidence ref must be marked unverified and downgrade confidence
    fake_output = LLMWeeklyReviewOutput(
        reporting_period="2026-12-07 to 2026-12-13",
        executive_summary="Test",
        findings=[
            LLMFindingExplanation(
                finding_id="FND-BUDGET-PRJ-001",
                verified_facts=["Fact"],
                calculated_metrics=["Metric"],
                possible_interpretations=["Interp"],
                recommendation="Rec",
                evidence_refs=[
                    ProposedEvidenceRef(
                        table="projects", record_id="PRJ-DOES-NOT-EXIST", detail="Fake"
                    )
                ],
            )
        ],
        overall_recommendations=["Rec"],
        missing_information=[],
    )
    findings = detect_and_persist_findings(db_path, cfg)
    checked = verify_and_enrich_output(db_path, fake_output, findings)
    assert checked.findings[0].evidence_refs[0].verified is False
    assert checked.findings[0].confidence_status == "insufficient_evidence"

    # Direct validate_evidence_refs check
    v = validate_evidence_refs(
        db_path, [EvidenceRef(table="projects", record_id="PRJ-001", detail="Real")]
    )
    assert v[0].verified is True


def test_feedback_evaluation_export_and_execution_history(
    temp_env: tuple[Path, AppConfig, Path],
) -> None:
    db_path, cfg, _ = temp_env
    run_id, report, _ = run_weekly_analysis(db_path, cfg)
    target_finding = report.findings[0].finding_id

    fb_id, case_id = submit_feedback(
        db_path,
        finding_id=target_finding,
        feedback_type="correct",
        correction_note="Confirmed with finance.",
        run_id=run_id,
    )
    assert fb_id.startswith("FB-")
    assert case_id.startswith("EVAL-")

    jsonl = export_evaluation_cases_jsonl(db_path)
    lines = [json.loads(line) for line in jsonl.strip().splitlines()]
    assert len(lines) == 1
    assert lines[0]["case_id"] == case_id
    assert lines[0]["expected_label"] == "correct"

    history = get_execution_history(db_path)
    assert len(history["import_runs"]) >= 6
    assert len(history["analysis_runs"]) >= 1
    assert len(history["tool_calls"]) >= 3
    assert len(history["feedback"]) == 1
    assert len(history["evaluation_cases"]) == 1
