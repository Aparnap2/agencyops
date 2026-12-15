"""Deterministic financial & operational analytics and rule-based anomaly detection."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from domainkit.config import AppConfig
from domainkit.db import get_connection, init_db, transaction
from domainkit.models import (
    BusinessOverview,
    EvidenceRef,
    Finding,
    OverdueInvoiceDetail,
    ProjectMetric,
    ReceivablesAging,
    TeamUtilizationMetric,
)
from domainkit.seed import DEMO_AS_OF_DATE


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_paise(paise: int | None, symbol: str = "₹") -> str:
    """Format integer paise into human-readable currency string."""
    if paise is None:
        return "Incomplete"
    rupees = paise / 100.0
    return f"{symbol}{rupees:,.2f}"


def compute_business_overview(
    db_path: Path,
    config: AppConfig,
    as_of_date: date = DEMO_AS_OF_DATE,
) -> BusinessOverview:
    """Compute all 5 deterministic KPIs from SQLite without any LLM involvement.

    Args:
        db_path: Path to SQLite database.
        config: Application configuration with thresholds.
        as_of_date: Reference date for receivables ageing and weekly period.

    Returns:
        BusinessOverview containing all metrics and completeness warnings.
    """
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        clients_rows = conn.execute("SELECT client_id, name FROM clients").fetchall()
        client_map = {str(r["client_id"]): str(r["name"]) for r in clients_rows}

        projects_rows = conn.execute("SELECT * FROM projects ORDER BY project_id").fetchall()
        rates_rows = conn.execute("SELECT * FROM team_cost_rates").fetchall()
        rate_map: dict[str, int | None] = {
            str(r["member_id"]): (
                int(r["hourly_cost_paise"]) if r["hourly_cost_paise"] is not None else None
            )
            for r in rates_rows
        }
        member_names = {str(r["member_id"]): str(r["member_name"]) for r in rates_rows}

        entries_rows = conn.execute("SELECT * FROM time_entries").fetchall()
        invoices_rows = conn.execute("SELECT * FROM invoices ORDER BY invoice_id").fetchall()
        payments_rows = conn.execute("SELECT invoice_id, SUM(amount_paise) AS paid FROM payments GROUP BY invoice_id").fetchall()
        paid_by_invoice = {str(r["invoice_id"]): int(r["paid"] or 0) for r in payments_rows}
    finally:
        conn.close()

    # Group time entries by project
    entries_by_project: dict[str, list[dict[str, Any]]] = {}
    for r in entries_rows:
        pid = str(r["project_id"])
        entries_by_project.setdefault(pid, []).append(dict(r))

    project_metrics: list[ProjectMetric] = []
    incomplete_warnings: list[str] = []
    total_rec_rev = 0
    total_delivery_cost = 0
    any_incomplete_cost = False
    projects_at_risk = 0

    for p in projects_rows:
        pid = str(p["project_id"])
        cid = str(p["client_id"])
        budget = int(p["budget_paise"])
        rec_rev = int(p["recognized_revenue_paise"])
        total_rec_rev += rec_rev

        p_entries = entries_by_project.get(pid, [])
        total_hours = sum(float(e["hours"]) for e in p_entries)
        billable_hours = sum(float(e["hours"]) for e in p_entries if int(e["billable"]) == 1)
        unbilled_hours = sum(
            float(e["hours"])
            for e in p_entries
            if int(e["billable"]) == 1 and int(e["billed"]) == 0
        )

        missing_reasons: list[str] = []
        cost_sum = 0.0
        for e in p_entries:
            mid = str(e["member_id"])
            if mid not in rate_map:
                missing_reasons.append(f"Member {mid} missing from team_cost_rates")
            elif rate_map[mid] is None:
                m_name = member_names.get(mid, mid)
                missing_reasons.append(f"Missing hourly cost rate for {m_name} ({mid})")
            else:
                cost_sum += float(e["hours"]) * float(rate_map[mid] or 0)

        # Deduplicate reasons preserving order
        missing_reasons = list(dict.fromkeys(missing_reasons))
        is_complete = len(missing_reasons) == 0

        if is_complete:
            computed_cost = round(cost_sum)
            delivery_cost: int | None = computed_cost
            total_delivery_cost += computed_cost
            budget_pct: float | None = round((computed_cost / budget) * 100.0, 2) if budget > 0 else None
            margin_pct: float | None = (
                round(((rec_rev - computed_cost) / rec_rev) * 100.0, 2) if rec_rev > 0 else None
            )
        else:
            delivery_cost = None
            budget_pct = None
            margin_pct = None
            any_incomplete_cost = True
            for reason in missing_reasons:
                incomplete_warnings.append(f"{pid} ({p['name']}): {reason}")

        at_risk = (
            not is_complete
            or (budget_pct is not None and budget_pct >= config.budget_consumption_warning_pct)
            or (margin_pct is not None and margin_pct < config.delivery_margin_min_pct)
        )
        if at_risk:
            projects_at_risk += 1

        project_metrics.append(
            ProjectMetric(
                project_id=pid,
                project_name=str(p["name"]),
                client_id=cid,
                client_name=client_map.get(cid, cid),
                billing_type=str(p["billing_type"]),
                status=str(p["status"]),
                budget_paise=budget,
                recognized_revenue_paise=rec_rev,
                delivery_cost_paise=delivery_cost,
                budget_consumption_pct=budget_pct,
                delivery_margin_pct=margin_pct,
                total_hours=round(total_hours, 2),
                billable_hours=round(billable_hours, 2),
                unbilled_hours=round(unbilled_hours, 2),
                is_complete=is_complete,
                missing_reasons=missing_reasons,
            )
        )

    overall_margin: float | None = None
    if not any_incomplete_cost and total_rec_rev > 0:
        overall_margin = round(((total_rec_rev - total_delivery_cost) / total_rec_rev) * 100.0, 2)
    elif total_rec_rev > 0:
        # Compute partial margin only for complete projects? PRD says:
        # "Missing cost rates or incomplete source data must produce an incomplete metric, not an invented value."
        overall_margin = None

    # 4. Receivables ageing
    not_due = 0
    d_1_30 = 0
    d_31_60 = 0
    d_over_60 = 0
    overdue_details: list[OverdueInvoiceDetail] = []

    for inv in invoices_rows:
        inv_id = str(inv["invoice_id"])
        amt = int(inv["amount_paise"])
        paid = paid_by_invoice.get(inv_id, 0)
        outstanding = max(0, amt - paid)
        if outstanding == 0:
            continue

        due = date.fromisoformat(str(inv["due_date"]))
        days_over = (as_of_date - due).days
        if days_over <= 0:
            not_due += outstanding
            bucket = "not_due"
        elif days_over <= 30:
            d_1_30 += outstanding
            bucket = "1_30_days"
        elif days_over <= 60:
            d_31_60 += outstanding
            bucket = "31_60_days"
        else:
            d_over_60 += outstanding
            bucket = "over_60_days"

        if days_over > 0:
            cid = str(inv["client_id"])
            overdue_details.append(
                OverdueInvoiceDetail(
                    invoice_id=inv_id,
                    client_id=cid,
                    client_name=client_map.get(cid, cid),
                    project_id=str(inv["project_id"]),
                    due_date=str(inv["due_date"]),
                    days_overdue=days_over,
                    amount_paise=amt,
                    paid_paise=paid,
                    outstanding_paise=outstanding,
                    bucket=bucket,
                )
            )

    total_outstanding = not_due + d_1_30 + d_31_60 + d_over_60
    overdue_total = d_1_30 + d_31_60 + d_over_60

    receivables = ReceivablesAging(
        not_due_paise=not_due,
        days_1_30_paise=d_1_30,
        days_31_60_paise=d_31_60,
        days_over_60_paise=d_over_60,
        total_outstanding_paise=total_outstanding,
        overdue_invoices=overdue_details,
    )

    # 5. Team utilization for the latest 7-day reporting week ending as_of_date - 1 day
    period_end = as_of_date - timedelta(days=1)
    period_start = period_end - timedelta(days=6)
    period_billable = 0.0
    for e in entries_rows:
        wd = date.fromisoformat(str(e["work_date"]))
        if period_start <= wd <= period_end and int(e["billable"]) == 1:
            period_billable += float(e["hours"])

    active_members = len(rates_rows)
    available_hours = sum(float(r["weekly_capacity_hours"]) for r in rates_rows) or (
        active_members * config.weekly_available_hours_per_member
    )
    util_pct = round((period_billable / available_hours) * 100.0, 2) if available_hours > 0 else 0.0

    utilization = TeamUtilizationMetric(
        period_start=period_start.isoformat(),
        period_end=period_end.isoformat(),
        total_billable_hours=round(period_billable, 2),
        total_available_hours=round(available_hours, 2),
        utilization_pct=util_pct,
        active_members_count=active_members,
        assumption_note=(
            f"7-day reporting window ({period_start.isoformat()} to {period_end.isoformat()}); "
            f"available hours = sum of weekly_capacity_hours across {active_members} team members."
        ),
    )

    reporting_period = f"{period_start.isoformat()} to {period_end.isoformat()}"

    return BusinessOverview(
        reporting_period=reporting_period,
        as_of_date=as_of_date.isoformat(),
        total_recognized_revenue_paise=total_rec_rev,
        total_delivery_cost_paise=None if any_incomplete_cost else total_delivery_cost,
        overall_delivery_margin_pct=overall_margin,
        projects_at_risk_count=projects_at_risk,
        overdue_receivables_paise=overdue_total,
        team_utilization_pct=util_pct,
        project_metrics=project_metrics,
        receivables_aging=receivables,
        utilization=utilization,
        revenue_recognition_note=(
            "Recognized revenue is explicitly recorded per project based on billed/milestone "
            "recognition (recognized_revenue_paise), never assumed equal to total project budget."
        ),
        incomplete_data_warnings=incomplete_warnings,
    )


def validate_evidence_refs(db_path: Path, refs: list[EvidenceRef]) -> list[EvidenceRef]:
    """Verify each EvidenceRef against the actual SQLite table and primary key.

    Args:
        db_path: Path to SQLite database.
        refs: List of EvidenceRef items to verify.

    Returns:
        List of EvidenceRef with `verified` set to True only if record exists in DB.
    """
    pk_map = {
        "clients": "client_id",
        "projects": "project_id",
        "team_cost_rates": "member_id",
        "time_entries": "entry_id",
        "invoices": "invoice_id",
        "payments": "payment_id",
    }
    conn = get_connection(db_path)
    verified_list: list[EvidenceRef] = []
    try:
        for ref in refs:
            pk_col = pk_map.get(ref.table)
            exists = False
            if pk_col:
                row = conn.execute(
                    f"SELECT 1 FROM {ref.table} WHERE {pk_col} = ? LIMIT 1",
                    (ref.record_id,),
                ).fetchone()
                exists = row is not None
            verified_list.append(ref.model_copy(update={"verified": exists}))
    finally:
        conn.close()
    return verified_list


def detect_and_persist_findings(
    db_path: Path,
    config: AppConfig,
    as_of_date: date = DEMO_AS_OF_DATE,
) -> list[Finding]:
    """Run deterministic rule-based anomaly detection and persist findings to SQLite.

    Args:
        db_path: Path to SQLite database.
        config: Application configuration with rule thresholds.
        as_of_date: Reference date for reporting period and ageing.

    Returns:
        List of detected Finding objects with verified evidence references.
    """
    overview = compute_business_overview(db_path, config, as_of_date=as_of_date)
    now = _utc_now()
    findings: list[Finding] = []

    conn = get_connection(db_path)
    try:
        entries_rows = conn.execute("SELECT entry_id, project_id, member_id, hours, billable, billed FROM time_entries").fetchall()
        rates_rows = conn.execute("SELECT member_id, member_name, hourly_cost_paise FROM team_cost_rates").fetchall()
    finally:
        conn.close()

    rate_map = {str(r["member_id"]): r["hourly_cost_paise"] for r in rates_rows}

    for pm in overview.project_metrics:
        # Rule 1: Budget consumption > 80%
        if pm.budget_consumption_pct is not None and pm.budget_consumption_pct >= config.budget_consumption_warning_pct:
            sev: Literal["high", "medium", "low"] = "high" if pm.budget_consumption_pct >= 95.0 else "medium"
            sample_entries = [
                str(e["entry_id"]) for e in entries_rows if str(e["project_id"]) == pm.project_id
            ][:3]
            refs = [
                EvidenceRef(
                    table="projects",
                    record_id=pm.project_id,
                    detail=f"Budget {format_paise(pm.budget_paise, config.currency_symbol)}, Cost {format_paise(pm.delivery_cost_paise, config.currency_symbol)}",
                )
            ] + [
                EvidenceRef(table="time_entries", record_id=eid, detail="Contributing time entry")
                for eid in sample_entries
            ]
            findings.append(
                Finding(
                    finding_id=f"FND-BUDGET-{pm.project_id}",
                    rule_id="RULE_BUDGET_CONSUMPTION_HIGH",
                    entity_type="project",
                    entity_id=pm.project_id,
                    severity=sev,
                    reporting_period=overview.reporting_period,
                    metric_value=f"{pm.budget_consumption_pct:.1f}%",
                    threshold=f"{config.budget_consumption_warning_pct:.1f}%",
                    summary=(
                        f"Project {pm.project_name} ({pm.project_id}) has consumed "
                        f"{pm.budget_consumption_pct:.1f}% of its budget."
                    ),
                    evidence_refs=validate_evidence_refs(db_path, refs),
                    created_at=now,
                )
            )

        # Rule 2: Delivery margin < configured threshold
        if pm.delivery_margin_pct is not None and pm.delivery_margin_pct < config.delivery_margin_min_pct:
            margin_sev: Literal["high", "medium", "low"] = "high" if pm.delivery_margin_pct < 15.0 else "medium"
            refs = [
                EvidenceRef(
                    table="projects",
                    record_id=pm.project_id,
                    detail=f"Recognized revenue {format_paise(pm.recognized_revenue_paise, config.currency_symbol)}, Delivery cost {format_paise(pm.delivery_cost_paise, config.currency_symbol)}",
                ),
                EvidenceRef(
                    table="clients",
                    record_id=pm.client_id,
                    detail=f"Client: {pm.client_name}",
                ),
            ]
            findings.append(
                Finding(
                    finding_id=f"FND-MARGIN-{pm.project_id}",
                    rule_id="RULE_LOW_DELIVERY_MARGIN",
                    entity_type="project",
                    entity_id=pm.project_id,
                    severity=margin_sev,
                    reporting_period=overview.reporting_period,
                    metric_value=f"{pm.delivery_margin_pct:.1f}%",
                    threshold=f"{config.delivery_margin_min_pct:.1f}%",
                    summary=(
                        f"Project {pm.project_name} ({pm.project_id}) delivery margin is "
                        f"{pm.delivery_margin_pct:.1f}%, below the {config.delivery_margin_min_pct:.1f}% target."
                    ),
                    evidence_refs=validate_evidence_refs(db_path, refs),
                    created_at=now,
                )
            )

        # Rule 4: Unbilled hours exceed configured threshold
        if pm.unbilled_hours >= config.unbilled_hours_threshold:
            unbilled_entries = [
                str(e["entry_id"])
                for e in entries_rows
                if str(e["project_id"]) == pm.project_id
                and int(e["billable"]) == 1
                and int(e["billed"]) == 0
            ][:5]
            refs = [
                EvidenceRef(table="clients", record_id=pm.client_id, detail=f"Client: {pm.client_name}"),
                EvidenceRef(table="projects", record_id=pm.project_id, detail=f"Unbilled hours: {pm.unbilled_hours:.1f}h"),
            ] + [
                EvidenceRef(table="time_entries", record_id=eid, detail="Unbilled billable time entry")
                for eid in unbilled_entries
            ]
            findings.append(
                Finding(
                    finding_id=f"FND-UNBILLED-{pm.project_id}",
                    rule_id="RULE_UNBILLED_HOURS_HIGH",
                    entity_type="client",
                    entity_id=pm.client_id,
                    severity="medium",
                    reporting_period=overview.reporting_period,
                    metric_value=f"{pm.unbilled_hours:.1f} hrs",
                    threshold=f"{config.unbilled_hours_threshold:.1f} hrs",
                    summary=(
                        f"Client {pm.client_name} ({pm.client_id}) has {pm.unbilled_hours:.1f} unbilled "
                        f"billable hours on {pm.project_name} ({pm.project_id})."
                    ),
                    evidence_refs=validate_evidence_refs(db_path, refs),
                    created_at=now,
                )
            )

        # Rule 5: Missing source data
        if not pm.is_complete:
            missing_members = sorted(
                {
                    str(e["member_id"])
                    for e in entries_rows
                    if str(e["project_id"]) == pm.project_id
                    and (str(e["member_id"]) not in rate_map or rate_map[str(e["member_id"])] is None)
                }
            )
            refs = [
                EvidenceRef(table="projects", record_id=pm.project_id, detail="Incomplete delivery cost calculation")
            ] + [
                EvidenceRef(table="team_cost_rates", record_id=mid, detail="Missing hourly_cost_paise")
                for mid in missing_members
            ]
            findings.append(
                Finding(
                    finding_id=f"FND-MISSING-{pm.project_id}",
                    rule_id="RULE_MISSING_SOURCE_DATA",
                    entity_type="project",
                    entity_id=pm.project_id,
                    severity="high",
                    reporting_period=overview.reporting_period,
                    metric_value="Incomplete cost data",
                    threshold="100% cost-rate coverage",
                    summary=(
                        f"Project {pm.project_name} ({pm.project_id}) cannot compute delivery cost/margin: "
                        + "; ".join(pm.missing_reasons)
                    ),
                    evidence_refs=validate_evidence_refs(db_path, refs),
                    created_at=now,
                )
            )

    # Rule 3: Overdue invoices
    for inv in overview.receivables_aging.overdue_invoices:
        inv_sev: Literal["high", "medium", "low"] = "high" if inv.days_overdue > 30 else "medium"
        refs = [
            EvidenceRef(
                table="invoices",
                record_id=inv.invoice_id,
                detail=f"Due {inv.due_date}, Outstanding {format_paise(inv.outstanding_paise, config.currency_symbol)}",
            ),
            EvidenceRef(table="clients", record_id=inv.client_id, detail=f"Client: {inv.client_name}"),
        ]
        findings.append(
            Finding(
                finding_id=f"FND-OVERDUE-{inv.invoice_id}",
                rule_id="RULE_INVOICE_OVERDUE",
                entity_type="invoice",
                entity_id=inv.invoice_id,
                severity=inv_sev,
                reporting_period=overview.reporting_period,
                metric_value=f"{inv.days_overdue} days overdue ({format_paise(inv.outstanding_paise, config.currency_symbol)})",
                threshold="0 days overdue",
                summary=(
                    f"Invoice {inv.invoice_id} for {inv.client_name} is {inv.days_overdue} days overdue "
                    f"with {format_paise(inv.outstanding_paise, config.currency_symbol)} outstanding."
                ),
                evidence_refs=validate_evidence_refs(db_path, refs),
                created_at=now,
            )
        )

    with transaction(db_path) as conn:
        for f in findings:
            conn.execute(
                """
                INSERT INTO findings (
                    finding_id, rule_id, entity_type, entity_id, severity,
                    reporting_period, metric_value, threshold, summary,
                    evidence_refs_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(finding_id) DO UPDATE SET
                    severity = excluded.severity,
                    reporting_period = excluded.reporting_period,
                    metric_value = excluded.metric_value,
                    threshold = excluded.threshold,
                    summary = excluded.summary,
                    evidence_refs_json = excluded.evidence_refs_json,
                    created_at = excluded.created_at
                """,
                (
                    f.finding_id,
                    f.rule_id,
                    f.entity_type,
                    f.entity_id,
                    f.severity,
                    f.reporting_period,
                    f.metric_value,
                    f.threshold,
                    f.summary,
                    json.dumps([r.model_dump() for r in f.evidence_refs]),
                    f.created_at,
                ),
            )

    return findings


def load_persisted_findings(db_path: Path) -> list[Finding]:
    """Load all persisted findings from SQLite."""
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        rows = conn.execute("SELECT * FROM findings ORDER BY severity ASC, finding_id ASC").fetchall()
    finally:
        conn.close()

    result: list[Finding] = []
    for r in rows:
        refs_raw = json.loads(str(r["evidence_refs_json"]))
        refs = [EvidenceRef.model_validate(item) for item in refs_raw]
        result.append(
            Finding(
                finding_id=str(r["finding_id"]),
                rule_id=str(r["rule_id"]),
                entity_type=r["entity_type"],
                entity_id=str(r["entity_id"]),
                severity=r["severity"],
                reporting_period=str(r["reporting_period"]),
                metric_value=str(r["metric_value"]),
                threshold=str(r["threshold"]),
                summary=str(r["summary"]),
                evidence_refs=refs,
                created_at=str(r["created_at"]),
            )
        )
    return result
