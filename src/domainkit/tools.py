"""Allowlisted read-only tool registry for the WeeklyBusinessAnalyst."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from domainkit.analytics import (
    compute_business_overview,
    format_paise,
    load_persisted_findings,
)
from domainkit.config import AppConfig
from domainkit.db import get_connection, transaction


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


ALLOWED_TOOL_NAMES = frozenset(
    {
        "get_business_overview",
        "get_project_details",
        "get_client_profitability",
        "get_invoice_aging",
        "get_recent_findings",
    }
)

OPENAI_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_business_overview",
            "description": "Retrieve high-level agency KPIs: recognized revenue, delivery cost, margin, projects at risk, overdue receivables, and team utilization.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_project_details",
            "description": "Retrieve detailed metrics, recent time entries, and invoices for a specific project_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "The project ID, e.g. PRJ-001.",
                    }
                },
                "required": ["project_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_client_profitability",
            "description": "Retrieve client-level recognized revenue, delivery cost, margin, and unbilled hours. Optionally filter by client_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "client_id": {
                        "type": "string",
                        "description": "Optional client ID, e.g. CLI-001.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_invoice_aging",
            "description": "Retrieve receivables aging buckets and the list of overdue invoices with outstanding balances.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_findings",
            "description": "Retrieve rule-based operational findings and their evidence references. Optionally filter by severity (high, medium, low).",
            "parameters": {
                "type": "object",
                "properties": {
                    "severity": {
                        "type": "string",
                        "enum": ["high", "medium", "low"],
                        "description": "Optional severity filter.",
                    }
                },
                "required": [],
            },
        },
    },
]


class ToolCallLimitExceeded(RuntimeError):
    """Raised when an analysis run exceeds the hard tool-call limit."""


class ToolNotAllowedError(PermissionError):
    """Raised when an unapproved tool is requested."""


class ReadOnlyToolRegistry:
    """Bounded, allowlisted read-only tool executor with SQLite audit logging."""

    def __init__(self, db_path: Path, config: AppConfig, run_id: str) -> None:
        self.db_path = db_path
        self.config = config
        self.run_id = run_id
        self.call_count = 0

    def _log_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        result_summary: str,
        status: str,
        duration_ms: int,
    ) -> None:
        call_id = f"TC-{uuid.uuid4().hex[:10].upper()}"
        with transaction(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO tool_calls (
                    call_id, run_id, tool_name, arguments_json,
                    result_summary, status, duration_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    call_id,
                    self.run_id,
                    tool_name,
                    json.dumps(arguments),
                    result_summary[:500],
                    status,
                    duration_ms,
                    _utc_now(),
                ),
            )

    def execute(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute an allowlisted read-only tool and log the invocation."""
        args = arguments or {}
        started = time.perf_counter()

        if tool_name not in ALLOWED_TOOL_NAMES:
            elapsed = int((time.perf_counter() - started) * 1000)
            self._log_call(tool_name, args, f"Blocked unapproved tool: {tool_name}", "blocked", elapsed)
            raise ToolNotAllowedError(f"Tool '{tool_name}' is not in the approved read-only allowlist.")

        if self.call_count >= self.config.max_analyst_tool_calls:
            elapsed = int((time.perf_counter() - started) * 1000)
            self._log_call(
                tool_name,
                args,
                f"Blocked: tool call limit ({self.config.max_analyst_tool_calls}) reached",
                "blocked",
                elapsed,
            )
            raise ToolCallLimitExceeded(
                f"Maximum tool calls ({self.config.max_analyst_tool_calls}) reached for this run."
            )

        self.call_count += 1
        try:
            result = self._dispatch(tool_name, args)
            elapsed = int((time.perf_counter() - started) * 1000)
            self._log_call(tool_name, args, f"Returned {len(json.dumps(result))} bytes", "success", elapsed)
            return result
        except Exception as exc:
            elapsed = int((time.perf_counter() - started) * 1000)
            self._log_call(tool_name, args, f"Error: {exc}", "error", elapsed)
            raise

    def _dispatch(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "get_business_overview":
            ov = compute_business_overview(self.db_path, self.config)
            return {
                "reporting_period": ov.reporting_period,
                "as_of_date": ov.as_of_date,
                "total_recognized_revenue": format_paise(ov.total_recognized_revenue_paise, self.config.currency_symbol),
                "total_delivery_cost": format_paise(ov.total_delivery_cost_paise, self.config.currency_symbol),
                "overall_delivery_margin_pct": ov.overall_delivery_margin_pct,
                "projects_at_risk_count": ov.projects_at_risk_count,
                "overdue_receivables": format_paise(ov.overdue_receivables_paise, self.config.currency_symbol),
                "team_utilization_pct": ov.team_utilization_pct,
                "incomplete_data_warnings": ov.incomplete_data_warnings,
            }

        if tool_name == "get_project_details":
            pid = str(args.get("project_id", ""))
            ov = compute_business_overview(self.db_path, self.config)
            proj = next((p for p in ov.project_metrics if p.project_id == pid), None)
            if not proj:
                return {"error": f"Project '{pid}' not found."}
            conn = get_connection(self.db_path)
            try:
                entries = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT entry_id, member_id, work_date, hours, billable, billed, notes "
                        "FROM time_entries WHERE project_id = ? ORDER BY work_date DESC LIMIT 10",
                        (pid,),
                    ).fetchall()
                ]
                invs = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT invoice_id, issue_date, due_date, amount_paise, status "
                        "FROM invoices WHERE project_id = ? ORDER BY issue_date DESC",
                        (pid,),
                    ).fetchall()
                ]
            finally:
                conn.close()
            return {
                "project": proj.model_dump(),
                "recent_time_entries": entries,
                "invoices": invs,
            }

        if tool_name == "get_client_profitability":
            target_cid = args.get("client_id")
            ov = compute_business_overview(self.db_path, self.config)
            by_client: dict[str, dict[str, Any]] = {}
            for pm in ov.project_metrics:
                if target_cid and pm.client_id != target_cid:
                    continue
                bucket = by_client.setdefault(
                    pm.client_id,
                    {
                        "client_id": pm.client_id,
                        "client_name": pm.client_name,
                        "recognized_revenue_paise": 0,
                        "delivery_cost_paise": 0,
                        "has_incomplete_cost": False,
                        "unbilled_hours": 0.0,
                        "projects": [],
                    },
                )
                bucket["recognized_revenue_paise"] += pm.recognized_revenue_paise
                if pm.delivery_cost_paise is None:
                    bucket["has_incomplete_cost"] = True
                else:
                    bucket["delivery_cost_paise"] += pm.delivery_cost_paise
                bucket["unbilled_hours"] = round(bucket["unbilled_hours"] + pm.unbilled_hours, 2)
                bucket["projects"].append(pm.project_id)

            clients_out: list[dict[str, Any]] = []
            for item in by_client.values():
                rev = item["recognized_revenue_paise"]
                cost = None if item["has_incomplete_cost"] else item["delivery_cost_paise"]
                margin = (
                    round(((rev - cost) / rev) * 100.0, 2)
                    if (cost is not None and rev > 0)
                    else None
                )
                clients_out.append(
                    {
                        "client_id": item["client_id"],
                        "client_name": item["client_name"],
                        "recognized_revenue": format_paise(rev, self.config.currency_symbol),
                        "delivery_cost": format_paise(cost, self.config.currency_symbol),
                        "delivery_margin_pct": margin,
                        "unbilled_hours": item["unbilled_hours"],
                        "projects": item["projects"],
                    }
                )
            return {"clients": clients_out}

        if tool_name == "get_invoice_aging":
            ov = compute_business_overview(self.db_path, self.config)
            ag = ov.receivables_aging
            return {
                "not_due": format_paise(ag.not_due_paise, self.config.currency_symbol),
                "days_1_30_overdue": format_paise(ag.days_1_30_paise, self.config.currency_symbol),
                "days_31_60_overdue": format_paise(ag.days_31_60_paise, self.config.currency_symbol),
                "days_over_60_overdue": format_paise(ag.days_over_60_paise, self.config.currency_symbol),
                "total_outstanding": format_paise(ag.total_outstanding_paise, self.config.currency_symbol),
                "overdue_invoices": [inv.model_dump() for inv in ag.overdue_invoices],
            }

        if tool_name == "get_recent_findings":
            sev_filter = args.get("severity")
            findings = load_persisted_findings(self.db_path)
            if sev_filter:
                findings = [f for f in findings if f.severity == sev_filter]
            return {"findings": [f.model_dump() for f in findings]}

        raise ToolNotAllowedError(f"Unknown tool: {tool_name}")
