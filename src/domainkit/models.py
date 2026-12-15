"""Pydantic v2 schemas for CSV records, analytics, findings, and analyst outputs."""

from __future__ import annotations

from datetime import date
from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator


class ClientRecord(BaseModel):
    client_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    industry: str = Field(min_length=1)
    status: Literal["active", "inactive"]
    created_at: str = Field(min_length=1)


class ProjectRecord(BaseModel):
    project_id: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    billing_type: Literal["fixed_fee", "time_and_materials", "retainer"]
    budget_paise: int = Field(gt=0)
    recognized_revenue_paise: int = Field(ge=0)
    start_date: date
    end_date: Optional[date] = None
    status: Literal["active", "completed", "on_hold"]


class TeamCostRateRecord(BaseModel):
    member_id: str = Field(min_length=1)
    member_name: str = Field(min_length=1)
    role: str = Field(min_length=1)
    hourly_cost_paise: Optional[int] = Field(default=None, ge=0)
    effective_from: date
    weekly_capacity_hours: float = Field(default=40.0, gt=0)

    @field_validator("hourly_cost_paise", mode="before")
    @classmethod
    def empty_to_none(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and value.strip() == ""):
            return None
        return value


class TimeEntryRecord(BaseModel):
    entry_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    member_id: str = Field(min_length=1)
    work_date: date
    hours: float = Field(gt=0, le=24)
    billable: int = Field(ge=0, le=1)
    billed: int = Field(ge=0, le=1)
    notes: Optional[str] = None


class InvoiceRecord(BaseModel):
    invoice_id: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    issue_date: date
    due_date: date
    amount_paise: int = Field(gt=0)
    status: Literal["sent", "paid", "partial", "overdue", "draft"]


class PaymentRecord(BaseModel):
    payment_id: str = Field(min_length=1)
    invoice_id: str = Field(min_length=1)
    payment_date: date
    amount_paise: int = Field(gt=0)
    method: str = Field(min_length=1)


class ProposedEvidenceRef(BaseModel):
    """Evidence reference proposed by the LLM (cannot set verified=True)."""

    table: Literal[
        "clients",
        "projects",
        "team_cost_rates",
        "time_entries",
        "invoices",
        "payments",
    ]
    record_id: str = Field(min_length=1)
    detail: str = ""


class EvidenceRef(BaseModel):
    """Application-enriched evidence reference with DB-verified status."""

    table: Literal[
        "clients",
        "projects",
        "team_cost_rates",
        "time_entries",
        "invoices",
        "payments",
    ]
    record_id: str = Field(min_length=1)
    detail: str = ""
    verified: bool = False


class Finding(BaseModel):
    finding_id: str
    rule_id: str
    entity_type: Literal["project", "client", "invoice", "member"]
    entity_id: str
    severity: Literal["high", "medium", "low"]
    reporting_period: str
    metric_value: str
    threshold: str
    summary: str
    evidence_refs: list[EvidenceRef]
    created_at: str


class ProjectMetric(BaseModel):
    project_id: str
    project_name: str
    client_id: str
    client_name: str
    billing_type: str
    status: str
    budget_paise: int
    recognized_revenue_paise: int
    delivery_cost_paise: Optional[int]
    budget_consumption_pct: Optional[float]
    delivery_margin_pct: Optional[float]
    total_hours: float
    billable_hours: float
    unbilled_hours: float
    is_complete: bool
    missing_reasons: list[str] = Field(default_factory=list)


class OverdueInvoiceDetail(BaseModel):
    invoice_id: str
    client_id: str
    client_name: str
    project_id: str
    due_date: str
    days_overdue: int
    amount_paise: int
    paid_paise: int
    outstanding_paise: int
    bucket: str


class ReceivablesAging(BaseModel):
    not_due_paise: int
    days_1_30_paise: int
    days_31_60_paise: int
    days_over_60_paise: int
    total_outstanding_paise: int
    overdue_invoices: list[OverdueInvoiceDetail]


class TeamUtilizationMetric(BaseModel):
    period_start: str
    period_end: str
    total_billable_hours: float
    total_available_hours: float
    utilization_pct: float
    active_members_count: int
    assumption_note: str


class BusinessOverview(BaseModel):
    reporting_period: str
    as_of_date: str
    total_recognized_revenue_paise: int
    total_delivery_cost_paise: Optional[int]
    overall_delivery_margin_pct: Optional[float]
    projects_at_risk_count: int
    overdue_receivables_paise: int
    team_utilization_pct: float
    project_metrics: list[ProjectMetric]
    receivables_aging: ReceivablesAging
    utilization: TeamUtilizationMetric
    revenue_recognition_note: str
    incomplete_data_warnings: list[str]


class LLMFindingExplanation(BaseModel):
    """Structured finding explanation produced by the LLM before DB verification."""

    finding_id: str
    verified_facts: list[str]
    calculated_metrics: list[str]
    possible_interpretations: list[str]
    recommendation: str
    evidence_refs: list[ProposedEvidenceRef]
    missing_information: list[str] = Field(default_factory=list)


class LLMWeeklyReviewOutput(BaseModel):
    """Structured output schema enforced on PydanticAI (application derives verification & mode)."""

    reporting_period: str
    executive_summary: str
    findings: list[LLMFindingExplanation]
    overall_recommendations: list[str]
    missing_information: list[str] = Field(default_factory=list)


class AnalystFindingExplanation(BaseModel):
    finding_id: str
    verified_facts: list[str]
    calculated_metrics: list[str]
    possible_interpretations: list[str]
    recommendation: str
    evidence_refs: list[EvidenceRef]
    confidence_status: Literal[
        "verified", "partial_evidence", "insufficient_evidence"
    ]
    missing_information: list[str] = Field(default_factory=list)


class WeeklyReviewReport(BaseModel):
    reporting_period: str
    executive_summary: str
    findings: list[AnalystFindingExplanation]
    overall_recommendations: list[str]
    missing_information: list[str]
    human_review_required: bool = True
    mode: Literal["llm", "deterministic_fallback"]
