"""Dedicated PydanticAI + OpenRouter integration for WeeklyBusinessAnalyst."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic_ai import Agent, PromptedOutput, RunContext
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.openrouter import OpenRouterProvider
from pydantic_ai.settings import ModelSettings

from domainkit.analytics import validate_evidence_refs
from domainkit.config import AppConfig
from domainkit.models import (
    AnalystFindingExplanation,
    EvidenceRef,
    Finding,
    LLMWeeklyReviewOutput,
    WeeklyReviewReport,
)
from domainkit.telemetry import get_tracer
from domainkit.tools import ReadOnlyToolRegistry, ToolCallLimitExceeded

ANALYST_INSTRUCTIONS = """You are WeeklyBusinessAnalyst, a bounded read-only financial & operational analyst for a small digital agency.

Rules:
1. Investigate findings using ONLY the provided read-only tools (maximum 5 tool calls total).
2. Never invent record IDs, finding IDs, or financial figures. Only cite IDs and values observed in tool outputs.
3. For each finding returned by get_recent_findings, use its exact finding_id and distinguish:
   - verified_facts (directly observed DB records)
   - calculated_metrics (deterministic KPIs)
   - possible_interpretations (plausible operational reasons)
   - recommendation (concrete next action for the agency owner)
   - evidence_refs (table + record_id + detail observed from tools)
   - missing_information (gaps in source data)
4. Do not attempt to mark evidence as verified; the application verifies references against SQLite."""


def build_openrouter_agent(config: AppConfig) -> Agent[ReadOnlyToolRegistry, LLMWeeklyReviewOutput]:
    """Construct the PydanticAI agent backed by OpenRouter and the 5 read-only tools."""
    if not config.openrouter_api_key:
        raise ValueError("OPENROUTER_API_KEY is required to build the OpenRouter agent.")

    provider = OpenRouterProvider(api_key=config.openrouter_api_key)
    model = OpenRouterModel(config.openrouter_model, provider=provider)

    agent: Agent[ReadOnlyToolRegistry, LLMWeeklyReviewOutput] = Agent(
        model,
        output_type=PromptedOutput(LLMWeeklyReviewOutput),
        deps_type=ReadOnlyToolRegistry,
        instructions=ANALYST_INSTRUCTIONS,
        model_settings=ModelSettings(timeout=float(config.llm_timeout_seconds)),
        retries=1,
    )

    @agent.tool
    def get_business_overview(ctx: RunContext[ReadOnlyToolRegistry]) -> dict[str, Any]:
        """Retrieve high-level agency KPIs: revenue, delivery cost, margin, projects at risk, overdue receivables, utilization."""
        try:
            return ctx.deps.execute("get_business_overview", {})
        except ToolCallLimitExceeded as exc:
            return {"error": str(exc)}

    @agent.tool
    def get_project_details(
        ctx: RunContext[ReadOnlyToolRegistry], project_id: str
    ) -> dict[str, Any]:
        """Retrieve detailed metrics, recent time entries, and invoices for a specific project_id (e.g. PRJ-001)."""
        try:
            return ctx.deps.execute("get_project_details", {"project_id": project_id})
        except ToolCallLimitExceeded as exc:
            return {"error": str(exc)}

    @agent.tool
    def get_client_profitability(
        ctx: RunContext[ReadOnlyToolRegistry], client_id: str | None = None
    ) -> dict[str, Any]:
        """Retrieve client-level recognized revenue, delivery cost, margin, and unbilled hours."""
        args: dict[str, Any] = {"client_id": client_id} if client_id else {}
        try:
            return ctx.deps.execute("get_client_profitability", args)
        except ToolCallLimitExceeded as exc:
            return {"error": str(exc)}

    @agent.tool
    def get_invoice_aging(ctx: RunContext[ReadOnlyToolRegistry]) -> dict[str, Any]:
        """Retrieve receivables aging buckets and overdue invoices with outstanding balances."""
        try:
            return ctx.deps.execute("get_invoice_aging", {})
        except ToolCallLimitExceeded as exc:
            return {"error": str(exc)}

    @agent.tool
    def get_recent_findings(
        ctx: RunContext[ReadOnlyToolRegistry], severity: str | None = None
    ) -> dict[str, Any]:
        """Retrieve rule-based operational findings and their evidence references."""
        args: dict[str, Any] = {"severity": severity} if severity else {}
        try:
            return ctx.deps.execute("get_recent_findings", args)
        except ToolCallLimitExceeded as exc:
            return {"error": str(exc)}

    return agent


def verify_and_enrich_output(
    db_path: Path,
    raw_output: LLMWeeklyReviewOutput,
    supplied_findings: list[Finding],
) -> WeeklyReviewReport:
    """Validate finding IDs and verify every proposed evidence reference against SQLite.

    Args:
        db_path: Path to SQLite database.
        raw_output: Structured output returned by PydanticAI.
        supplied_findings: Findings supplied to the agent from deterministic rules.

    Returns:
        Application-enriched WeeklyReviewReport with DB-verified flags and derived confidence.

    Raises:
        ValueError: If the model hallucinates a finding_id not in supplied_findings.
    """
    valid_ids = {f.finding_id for f in supplied_findings}
    enriched_findings: list[AnalystFindingExplanation] = []

    for item in raw_output.findings:
        if valid_ids and item.finding_id not in valid_ids:
            raise ValueError(
                f"Hallucinated finding_id '{item.finding_id}' not in supplied findings."
            )

        proposed_refs = [
            EvidenceRef(table=r.table, record_id=r.record_id, detail=r.detail, verified=False)
            for r in item.evidence_refs
        ]
        verified_refs = validate_evidence_refs(db_path, proposed_refs)
        verified_count = sum(1 for r in verified_refs if r.verified)

        conf: Literal["verified", "partial_evidence", "insufficient_evidence"]
        if verified_count == 0:
            conf = "insufficient_evidence"
        elif verified_count < len(verified_refs):
            conf = "partial_evidence"
        else:
            conf = "verified"

        enriched_findings.append(
            AnalystFindingExplanation(
                finding_id=item.finding_id,
                verified_facts=item.verified_facts,
                calculated_metrics=item.calculated_metrics,
                possible_interpretations=item.possible_interpretations,
                recommendation=item.recommendation,
                evidence_refs=verified_refs,
                confidence_status=conf,
                missing_information=item.missing_information,
            )
        )

    return WeeklyReviewReport(
        reporting_period=raw_output.reporting_period,
        executive_summary=raw_output.executive_summary,
        findings=enriched_findings,
        overall_recommendations=raw_output.overall_recommendations,
        missing_information=raw_output.missing_information,
        human_review_required=True,
        mode="llm",
    )


def run_pydantic_ai_analyst(
    db_path: Path,
    config: AppConfig,
    registry: ReadOnlyToolRegistry,
    reporting_period: str,
    supplied_findings: list[Finding],
    run_id: str,
) -> tuple[WeeklyReviewReport, dict[str, int]]:
    """Run the OpenRouter-backed PydanticAI agent and verify its output against SQLite.

    Returns:
        Tuple of (verified WeeklyReviewReport, token usage dict).
    """
    tracer = get_tracer()
    agent = build_openrouter_agent(config)

    prompt = (
        f"Generate the weekly business review for reporting period {reporting_period}. "
        "Call get_business_overview and get_recent_findings first, then inspect key "
        "projects/invoices within the 5-tool-call budget."
    )

    with tracer.start_as_current_span("WeeklyBusinessAnalyst.llm_execution") as span:
        span.set_attribute("agencyops.run_id", run_id)
        span.set_attribute("agencyops.model_id", config.openrouter_model)
        span.set_attribute("agencyops.reporting_period", reporting_period)
        span.set_attribute("agencyops.app_version", "0.1.0")

        result = agent.run_sync(prompt, deps=registry)
        report = verify_and_enrich_output(db_path, result.output, supplied_findings)

        usage = result.usage
        usage_dict = {
            "request_tokens": int(usage.input_tokens or 0),
            "response_tokens": int(usage.output_tokens or 0),
            "total_tokens": int(usage.total_tokens or 0),
        }
        span.set_attribute("agencyops.tool_call_count", registry.call_count)
        span.set_attribute("agencyops.findings_count", len(report.findings))
        span.set_attribute("agencyops.tokens_total", usage_dict["total_tokens"])
        return report, usage_dict
