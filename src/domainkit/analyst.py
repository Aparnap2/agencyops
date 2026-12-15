"""Bounded WeeklyBusinessAnalyst with read-only tools, evidence validation, and deterministic fallback."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from openai import OpenAI
from pydantic import ValidationError

from domainkit.analytics import (
    compute_business_overview,
    detect_and_persist_findings,
    format_paise,
    validate_evidence_refs,
)
from domainkit.config import AppConfig
from domainkit.db import init_db, transaction
from domainkit.models import (
    AnalystFindingExplanation,
    BusinessOverview,
    Finding,
    WeeklyReviewReport,
)
from domainkit.tools import (
    OPENAI_TOOL_SCHEMAS,
    ReadOnlyToolRegistry,
    ToolCallLimitExceeded,
    ToolNotAllowedError,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SYSTEM_PROMPT = """You are WeeklyBusinessAnalyst, a bounded read-only financial & operational analyst for a small digital agency.

You MUST:
1. Investigate findings using ONLY the provided read-only tools (maximum 5 tool calls total).
2. Never invent record IDs, financial figures, or metrics. Only cite IDs and values observed in tool outputs.
3. Distinguish clearly between:
   - verified_facts (directly observed DB records)
   - calculated_metrics (deterministic KPIs)
   - possible_interpretations (plausible operational reasons)
   - recommendation (concrete next action for the agency owner)
   - missing_information (gaps in source data)
4. Return ONLY valid JSON matching this exact schema:
{
  "reporting_period": "string",
  "executive_summary": "string",
  "findings": [
    {
      "finding_id": "string",
      "verified_facts": ["string"],
      "calculated_metrics": ["string"],
      "possible_interpretations": ["string"],
      "recommendation": "string",
      "evidence_refs": [{"table": "projects|clients|team_cost_rates|time_entries|invoices|payments", "record_id": "string", "detail": "string"}],
      "confidence_status": "verified|partial_evidence|insufficient_evidence",
      "missing_information": ["string"]
    }
  ],
  "overall_recommendations": ["string"],
  "missing_information": ["string"],
  "human_review_required": true,
  "mode": "llm"
}"""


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


def _verify_report_evidence(db_path: Path, report: WeeklyReviewReport) -> WeeklyReviewReport:
    """Validate every evidence reference in an LLM report against SQLite."""
    updated_findings: list[AnalystFindingExplanation] = []
    for item in report.findings:
        verified_refs = validate_evidence_refs(db_path, item.evidence_refs)
        verified_count = sum(1 for r in verified_refs if r.verified)
        if verified_count == 0:
            conf = "insufficient_evidence"
        elif verified_count < len(verified_refs):
            conf = "partial_evidence"
        else:
            conf = item.confidence_status
        updated_findings.append(
            item.model_copy(
                update={"evidence_refs": verified_refs, "confidence_status": conf}
            )
        )
    return report.model_copy(update={"findings": updated_findings})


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
    started = time.perf_counter()
    run_id = f"RUN-{uuid.uuid4().hex[:10].upper()}"

    overview = compute_business_overview(db_path, config)
    findings = detect_and_persist_findings(db_path, config)

    # Create analysis_runs placeholder row first so tool_calls FK is satisfied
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

    llm_configured = bool(config.openai_api_key or config.openai_base_url)

    if llm_configured:
        try:
            api_key = config.openai_api_key or "ollama"
            client_kwargs: dict[str, Any] = {
                "api_key": api_key,
                "timeout": float(config.llm_timeout_seconds),
            }
            if config.openai_base_url:
                client_kwargs["base_url"] = config.openai_base_url

            client = OpenAI(**client_kwargs)
            model_used = config.openai_model
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"Generate the weekly business review for reporting period {overview.reporting_period}. "
                        "Use the read-only tools to inspect overview, findings, and key projects/invoices."
                    ),
                },
            ]

            raw_content: str | None = None
            for _ in range(config.max_analyst_tool_calls + 1):
                resp = client.chat.completions.create(
                    model=model_used,
                    messages=messages,  # type: ignore[arg-type]
                    tools=OPENAI_TOOL_SCHEMAS,  # type: ignore[arg-type]
                    temperature=0.1,
                )
                msg = resp.choices[0].message
                if msg.tool_calls:
                    messages.append(msg.model_dump(exclude_none=True))
                    for tc in msg.tool_calls:
                        if tc.type != "function":
                            continue
                        try:
                            args = json.loads(tc.function.arguments or "{}")
                            tool_out = registry.execute(tc.function.name, args)
                        except (ToolCallLimitExceeded, ToolNotAllowedError) as exc:
                            tool_out = {"error": str(exc)}
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": json.dumps(tool_out),
                            }
                        )
                else:
                    raw_content = msg.content
                    break

            if not raw_content:
                raise ValueError("LLM did not return final report content within tool-call budget.")

            cleaned = raw_content.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0].strip()

            parsed = WeeklyReviewReport.model_validate_json(cleaned)
            parsed = parsed.model_copy(update={"mode": "llm"})
            report = _verify_report_evidence(db_path, parsed)
            mode = "llm"
            status = "success"
        except (ValidationError, Exception) as exc:
            error_message = f"LLM failed ({type(exc).__name__}: {exc}); used deterministic fallback."
            report = None

    if report is None:
        # Exercise bounded read-only tools in fallback mode for full auditability
        if registry.call_count == 0:
            registry.execute("get_business_overview", {})
            registry.execute("get_recent_findings", {})
            registry.execute("get_invoice_aging", {})
        report = build_deterministic_report(db_path, config, overview, findings)
        mode = "deterministic_fallback"
        status = "fallback"

    duration_ms = int((time.perf_counter() - started) * 1000)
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
