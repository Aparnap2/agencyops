"""Bounded WeeklyBusinessAnalyst orchestration with PydanticAI, Phoenix tracing, and deterministic fallback."""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from domainkit.analytics import (
    compute_business_overview,
    detect_and_persist_findings,
    format_paise,
    validate_evidence_refs,
)
from domainkit.config import AppConfig
from domainkit.db import init_db, transaction
from domainkit.llm import run_pydantic_ai_analyst
from domainkit.models import (
    AnalystFindingExplanation,
    BusinessOverview,
    Finding,
    WeeklyReviewReport,
)
from domainkit.telemetry import flush_telemetry, get_tracer, setup_phoenix_telemetry
from domainkit.tools import ReadOnlyToolRegistry

logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _recommendation_for_rule(finding: Finding) -> tuple[list[str], str]:
    """Return deterministic interpretations and recommendation for a finding rule."""
    if finding.rule_id == "RULE_BUDGET_CONSUMPTION_HIGH":
        return (
            [
                "Scope creep or underestimated engineering effort may be accelerating burn.",
                "Seniority mix on recent sprints may be higher than planned.",
            ],
            f"Review remaining deliverables for {finding.entity_id} with the project lead and prepare a change-order or scope freeze.",
        )
    if finding.rule_id == "RULE_LOW_DELIVERY_MARGIN":
        return (
            [
                "Delivery hours or rework are eroding margin against recognized revenue.",
                "Fixed-fee pricing or milestone recognition timing may be compressing margin.",
            ],
            f"Audit time entries and rework drivers on {finding.entity_id}; renegotiate scope or adjust staffing mix.",
        )
    if finding.rule_id == "RULE_INVOICE_OVERDUE":
        return (
            [
                "Client accounts payable delay or disputed milestone deliverable.",
            ],
            f"Send a payment reminder for {finding.entity_id} and confirm remittance date with the client finance contact.",
        )
    if finding.rule_id == "RULE_UNBILLED_HOURS_HIGH":
        return (
            [
                "Completed billable work has not yet been batched into an invoice.",
            ],
            f"Generate and issue an interim invoice for unbilled hours on client {finding.entity_id} this week.",
        )
    if finding.rule_id == "RULE_MISSING_SOURCE_DATA":
        return (
            [
                "Contractor or new team member cost rate was not entered in team_cost_rates.",
            ],
            f"Populate the missing hourly cost rate for {finding.entity_id} and re-run analytics before finalizing margin.",
        )
    return (
        ["Operational metric breached configured threshold."],
        f"Review {finding.entity_id} in the next weekly operations check-in.",
    )


def build_deterministic_report(
    db_path: Path,
    config: AppConfig,
    overview: BusinessOverview,
    findings: list[Finding],
) -> WeeklyReviewReport:
    """Build an evidence-backed WeeklyReviewReport without an LLM."""
    explanations: list[AnalystFindingExplanation] = []
    missing_info: list[str] = list(overview.incomplete_data_warnings)

    for f in findings:
        verified_refs = validate_evidence_refs(db_path, f.evidence_refs)
        all_verified = bool(verified_refs) and all(r.verified for r in verified_refs)
        some_verified = any(r.verified for r in verified_refs)

        if f.rule_id == "RULE_MISSING_SOURCE_DATA":
            conf: Literal["verified", "partial_evidence", "insufficient_evidence"] = "insufficient_evidence"
        elif all_verified:
            conf = "verified"
        elif some_verified:
            conf = "partial_evidence"
        else:
            conf = "insufficient_evidence"

        interpretations, rec = _recommendation_for_rule(f)
        f_missing = [f.summary] if f.rule_id == "RULE_MISSING_SOURCE_DATA" else []

        explanations.append(
            AnalystFindingExplanation(
                finding_id=f.finding_id,
                verified_facts=[
                    f"Rule {f.rule_id} triggered on {f.entity_type} {f.entity_id}.",
                    f"Evidence records: {', '.join(f'{r.table}:{r.record_id}' for r in verified_refs if r.verified) or 'None verified'}.",
                ],
                calculated_metrics=[
                    f"Observed metric: {f.metric_value} (threshold: {f.threshold}).",
                ],
                possible_interpretations=interpretations,
                recommendation=rec,
                evidence_refs=verified_refs,
                confidence_status=conf,
                missing_information=f_missing,
            )
        )

    high_count = sum(1 for f in findings if f.severity == "high")
    exec_summary = (
        f"Weekly review for {overview.reporting_period}: "
        f"Recognized revenue is {format_paise(overview.total_recognized_revenue_paise, config.currency_symbol)}, "
        f"overdue receivables stand at {format_paise(overview.overdue_receivables_paise, config.currency_symbol)}, "
        f"team utilization is {overview.team_utilization_pct:.1f}%, and {len(findings)} findings were detected "
        f"({high_count} high severity). "
        + (
            "Overall delivery margin is marked incomplete due to missing team cost-rate data."
            if overview.overall_delivery_margin_pct is None
            else f"Overall delivery margin is {overview.overall_delivery_margin_pct:.1f}%."
        )
    )

    overall_recs = [
        "Follow up on overdue invoices (especially >30 days) to protect cash flow.",
        "Bill unbilled T&M hours promptly to close revenue leakage.",
        "Complete missing team cost rates so all project margins can be verified.",
    ]

    return WeeklyReviewReport(
        reporting_period=overview.reporting_period,
        executive_summary=exec_summary,
        findings=explanations,
        overall_recommendations=overall_recs,
        missing_information=missing_info,
        human_review_required=True,
        mode="deterministic_fallback",
    )


def run_weekly_analysis(
    db_path: Path,
    config: AppConfig,
) -> tuple[str, WeeklyReviewReport, str | None]:
    """Execute one bounded WeeklyBusinessAnalyst run and persist run history.

    Args:
        db_path: Path to SQLite database.
        config: Application configuration.

    Returns:
        Tuple of (run_id, WeeklyReviewReport, optional error_message).
    """
    init_db(db_path)
    setup_phoenix_telemetry(config)
    tracer = get_tracer()

    started = time.perf_counter()
    run_id = f"RUN-{uuid.uuid4().hex[:10].upper()}"

    overview = compute_business_overview(db_path, config)
    findings = detect_and_persist_findings(db_path, config)

    with transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO analysis_runs (
                run_id, reporting_period, mode, model_name, status,
                tool_call_count, report_json, error_message, duration_ms, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                overview.reporting_period,
                "deterministic_fallback",
                None,
                "running",
                0,
                "{}",
                None,
                0,
                _utc_now(),
            ),
        )

    registry = ReadOnlyToolRegistry(db_path, config, run_id)
    error_message: str | None = None
    report: WeeklyReviewReport | None = None
    mode = "deterministic_fallback"
    model_used: str | None = None
    status = "fallback"

    with tracer.start_as_current_span("WeeklyBusinessAnalyst.run") as root_span:
        root_span.set_attribute("agencyops.run_id", run_id)
        root_span.set_attribute("agencyops.reporting_period", overview.reporting_period)
        root_span.set_attribute("agencyops.app_version", "0.1.0")
        root_span.set_attribute("agencyops.model_id", config.openrouter_model)

        if config.openrouter_api_key:
            try:
                model_used = config.openrouter_model
                report, _usage = run_pydantic_ai_analyst(
                    db_path=db_path,
                    config=config,
                    registry=registry,
                    reporting_period=overview.reporting_period,
                    supplied_findings=findings,
                    run_id=run_id,
                )
                mode = "llm"
                status = "success"
            except (ValidationError, Exception) as exc:
                error_message = (
                    f"OpenRouter/PydanticAI failed ({type(exc).__name__}: {exc}); "
                    "used deterministic fallback."
                )
                root_span.set_attribute("agencyops.llm_error", error_message[:300])
                logger.warning("analysis_fallback run_id=%s error=%s", run_id, error_message)
                report = None

        if report is None:
            if registry.call_count == 0:
                registry.execute("get_business_overview", {})
                registry.execute("get_recent_findings", {})
                registry.execute("get_invoice_aging", {})
            report = build_deterministic_report(db_path, config, overview, findings)
            mode = "deterministic_fallback"
            status = "fallback"

        root_span.set_attribute("agencyops.mode", mode)
        root_span.set_attribute("agencyops.status", status)
        root_span.set_attribute("agencyops.fallback_used", mode == "deterministic_fallback")

    flush_telemetry()

    duration_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "analysis_completed run_id=%s mode=%s status=%s tool_calls=%d duration_ms=%d",
        run_id,
        mode,
        status,
        registry.call_count,
        duration_ms,
    )
    with transaction(db_path) as conn:
        conn.execute(
            """
            UPDATE analysis_runs
            SET mode = ?, model_name = ?, status = ?, tool_call_count = ?,
                report_json = ?, error_message = ?, duration_ms = ?
            WHERE run_id = ?
            """,
            (
                mode,
                model_used,
                status,
                registry.call_count,
                report.model_dump_json(),
                error_message,
                duration_ms,
                run_id,
            ),
        )

    return run_id, report, error_message
