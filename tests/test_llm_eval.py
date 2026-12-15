"""Evaluation & reliability tests for PydanticAI + OpenRouter + Phoenix integration."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from domainkit.analyst import run_weekly_analysis
from domainkit.analytics import detect_and_persist_findings
from domainkit.config import AppConfig
from domainkit.importer import ensure_demo_data_loaded
from domainkit.llm import verify_and_enrich_output
from domainkit.models import (
    LLMFindingExplanation,
    LLMWeeklyReviewOutput,
    ProposedEvidenceRef,
)
from domainkit.seed import generate_demo_csvs
from domainkit.telemetry import setup_phoenix_telemetry


@pytest.fixture()
def eval_env(tmp_path: Path) -> tuple[Path, AppConfig]:
    db_path = tmp_path / "eval_agencyops.db"
    demo_dir = tmp_path / "demo"
    generate_demo_csvs(demo_dir)
    ensure_demo_data_loaded(db_path, demo_dir)
    cfg = AppConfig(
        db_path=db_path,
        openrouter_api_key="test-key",
        openrouter_model="meta/muse-ember-1.1:free",
        phoenix_enabled=False,
    )
    return db_path, cfg


def test_hallucinated_finding_id_rejected(eval_env: tuple[Path, AppConfig]) -> None:
    db_path, cfg = eval_env
    findings = detect_and_persist_findings(db_path, cfg)

    hallucinated = LLMWeeklyReviewOutput(
        reporting_period="2026-12-07 to 2026-12-13",
        executive_summary="Summary",
        findings=[
            LLMFindingExplanation(
                finding_id="FND-HALLUCINATED-999",
                verified_facts=["Fact"],
                calculated_metrics=["Metric"],
                possible_interpretations=["Interp"],
                recommendation="Rec",
                evidence_refs=[
                    ProposedEvidenceRef(table="projects", record_id="PRJ-001", detail="Real")
                ],
            )
        ],
        overall_recommendations=["Rec"],
    )
    with pytest.raises(ValueError, match="Hallucinated finding_id"):
        verify_and_enrich_output(db_path, hallucinated, findings)


def test_provider_timeout_triggers_graceful_fallback(
    eval_env: tuple[Path, AppConfig],
) -> None:
    db_path, cfg = eval_env
    with patch(
        "domainkit.analyst.run_pydantic_ai_analyst",
        side_effect=TimeoutError("OpenRouter request timed out"),
    ):
        run_id, report, err = run_weekly_analysis(db_path, cfg)

    assert run_id.startswith("RUN-")
    assert report.mode == "deterministic_fallback"
    assert err is not None and "TimeoutError" in err
    assert len(report.findings) >= 5


def test_invalid_output_triggers_graceful_fallback(
    eval_env: tuple[Path, AppConfig],
) -> None:
    db_path, cfg = eval_env
    with patch(
        "domainkit.analyst.run_pydantic_ai_analyst",
        side_effect=ValueError("Invalid structured output"),
    ):
        _, report, err = run_weekly_analysis(db_path, cfg)

    assert report.mode == "deterministic_fallback"
    assert err is not None and "ValueError" in err


def test_phoenix_unavailable_agent_still_runs(tmp_path: Path) -> None:
    db_path = tmp_path / "phoenix_down.db"
    demo_dir = tmp_path / "demo"
    generate_demo_csvs(demo_dir)
    ensure_demo_data_loaded(db_path, demo_dir)
    cfg = AppConfig(
        db_path=db_path,
        openrouter_api_key=None,
        phoenix_enabled=True,
        phoenix_collector_endpoint="http://127.0.0.1:59999",
    )
    # Should never raise even if Phoenix port is unreachable
    setup_phoenix_telemetry(cfg)
    run_id, report, err = run_weekly_analysis(db_path, cfg)
    assert run_id.startswith("RUN-")
    assert report.mode == "deterministic_fallback"
    assert err is None
