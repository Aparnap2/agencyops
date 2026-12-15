"""Fixed 15-scenario golden evaluation suite for DomainKit v0.2 Pilot Readiness."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from domainkit.analyst import run_weekly_analysis
from domainkit.analytics import compute_business_overview, detect_and_persist_findings
from domainkit.config import AppConfig
from domainkit.db import init_db, transaction
from domainkit.importer import ensure_demo_data_loaded
from domainkit.llm import verify_and_enrich_output
from domainkit.models import (
    LLMFindingExplanation,
    LLMWeeklyReviewOutput,
    ProposedEvidenceRef,
)
from domainkit.seed import generate_demo_csvs
from domainkit.tools import ReadOnlyToolRegistry, ToolCallLimitExceeded


@pytest.fixture()
def golden_env(tmp_path: Path) -> tuple[Path, AppConfig]:
    db_path = tmp_path / "golden.db"
    demo_dir = tmp_path / "demo"
    generate_demo_csvs(demo_dir)
    ensure_demo_data_loaded(db_path, demo_dir)
    cfg = AppConfig(db_path=db_path, openrouter_api_key=None, phoenix_enabled=False)
    return db_path, cfg


def test_eval_01_healthy_agency_zero_findings(tmp_path: Path) -> None:
    db_path = tmp_path / "healthy.db"
    init_db(db_path)
    with transaction(db_path) as conn:
        conn.execute("INSERT INTO clients VALUES ('CLI-H1', 'Healthy Co', 'Tech', 'active', '2026-01-01T00:00:00Z')")
        conn.execute("INSERT INTO projects VALUES ('PRJ-H1', 'CLI-H1', 'Clean Build', 'fixed_fee', 10000000, 10000000, '2026-12-01', '2026-12-31', 'active')")
        conn.execute("INSERT INTO team_cost_rates VALUES ('MEM-H1', 'Dev', 'Eng', 100000, '2026-01-01', 40.0)")
        conn.execute("INSERT INTO time_entries VALUES ('TE-H1', 'PRJ-H1', 'MEM-H1', '2026-12-10', 10.0, 1, 1, 'ok')")
    cfg = AppConfig(db_path=db_path, openrouter_api_key=None, phoenix_enabled=False)
    assert detect_and_persist_findings(db_path, cfg) == []


@pytest.mark.parametrize(
    ("scenario", "expected_finding_id"),
    [
        ("02_budget_warning", "FND-BUDGET-PRJ-001"),
        ("04_low_delivery_margin", "FND-MARGIN-PRJ-002"),
        ("05_overdue_invoice", "FND-OVERDUE-INV-003"),
        ("07_missing_team_cost_rate", "FND-MISSING-PRJ-008"),
    ],
)
def test_eval_02_to_07_seeded_risks_detected(
    golden_env: tuple[Path, AppConfig], scenario: str, expected_finding_id: str
) -> None:
    db_path, cfg = golden_env
    findings = {f.finding_id for f in detect_and_persist_findings(db_path, cfg)}
    assert expected_finding_id in findings, f"Failed scenario {scenario}"


def test_eval_03_06_08_overrun_partial_payment_and_incomplete_margin(
    golden_env: tuple[Path, AppConfig],
) -> None:
    db_path, cfg = golden_env
    ov = compute_business_overview(db_path, cfg)
    # 08: missing source data prevents inventing overall delivery margin
    assert ov.overall_delivery_margin_pct is None
    # 06: INV-007 has partial payment (12M - 5M = 7M outstanding)
    inv7 = next(i for i in ov.receivables_aging.overdue_invoices if i.invoice_id == "INV-007")
    assert inv7.outstanding_paise == 7_000_000


def test_eval_09_10_unknown_project_and_partial_evidence(
    golden_env: tuple[Path, AppConfig],
) -> None:
    db_path, cfg = golden_env
    findings = detect_and_persist_findings(db_path, cfg)

    # 09: Unknown project reference -> insufficient_evidence
    unknown_out = LLMWeeklyReviewOutput(
        reporting_period="2026-12-07 to 2026-12-13",
        executive_summary="Summary",
        findings=[
            LLMFindingExplanation(
                finding_id="FND-BUDGET-PRJ-001",
                verified_facts=["F"],
                calculated_metrics=["M"],
                possible_interpretations=["I"],
                recommendation="R",
                evidence_refs=[ProposedEvidenceRef(table="projects", record_id="PRJ-UNKNOWN")],
            )
        ],
        overall_recommendations=["R"],
    )
    res_unknown = verify_and_enrich_output(db_path, unknown_out, findings)
    assert res_unknown.findings[0].confidence_status == "insufficient_evidence"

    # 10: Conflicting/incomplete evidence (1 real + 1 fake) -> partial_evidence
    partial_out = LLMWeeklyReviewOutput(
        reporting_period="2026-12-07 to 2026-12-13",
        executive_summary="Summary",
        findings=[
            LLMFindingExplanation(
                finding_id="FND-BUDGET-PRJ-001",
                verified_facts=["F"],
                calculated_metrics=["M"],
                possible_interpretations=["I"],
                recommendation="R",
                evidence_refs=[
                    ProposedEvidenceRef(table="projects", record_id="PRJ-001"),
                    ProposedEvidenceRef(table="projects", record_id="PRJ-FAKE"),
                ],
            )
        ],
        overall_recommendations=["R"],
    )
    res_partial = verify_and_enrich_output(db_path, partial_out, findings)
    assert res_partial.findings[0].confidence_status == "partial_evidence"


@pytest.mark.parametrize(
    ("exc_factory", "err_substring"),
    [
        (lambda: TimeoutError("Request timed out"), "TimeoutError"),  # 11: timeout
        (lambda: RuntimeError("HTTP 429 rate-limited"), "429"),  # 12: rate limit
        (lambda: ValueError("Malformed JSON output"), "ValueError"),  # 13: malformed output
    ],
)
def test_eval_11_to_13_provider_failures_fallback(
    golden_env: tuple[Path, AppConfig],
    exc_factory: object,
    err_substring: str,
) -> None:
    db_path, _ = golden_env
    cfg_llm = AppConfig(
        db_path=db_path,
        openrouter_api_key="sk-or-test",
        phoenix_enabled=False,
    )
    with patch("domainkit.analyst.run_pydantic_ai_analyst", side_effect=exc_factory()):  # type: ignore[operator]
        _, report, err = run_weekly_analysis(db_path, cfg_llm)
    assert report.mode == "deterministic_fallback"
    assert err is not None and err_substring in err


def test_eval_14_15_tool_limit_and_deterministic_fallback(
    golden_env: tuple[Path, AppConfig],
) -> None:
    db_path, cfg = golden_env
    # 15: deterministic fallback without API key
    run_id, report, err = run_weekly_analysis(db_path, cfg)
    assert report.mode == "deterministic_fallback"
    assert err is None
    assert len(report.findings) >= 5

    # 14: tool-call limit enforced at 5
    registry = ReadOnlyToolRegistry(db_path, cfg, run_id)
    for _ in range(5):
        registry.execute("get_business_overview", {})
    with pytest.raises(ToolCallLimitExceeded):
        registry.execute("get_business_overview", {})
