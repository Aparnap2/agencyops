"""Event-driven ingestion, durable SQLite inbox, and deterministic event processor."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from domainkit.analytics import detect_and_persist_findings
from domainkit.config import AppConfig
from domainkit.db import get_connection, init_db, transaction

logger = logging.getLogger(__name__)

MAX_EVENT_RETRIES = 3


class PermanentEventError(ValueError):
    """Non-retryable event payload or domain validation error."""

SupportedEventType = Literal[
    "project.created",
    "project.budget_updated",
    "time_entry.created",
    "invoice.created",
    "invoice.payment_received",
    "time_entry.approved",
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class EventEnvelope(BaseModel):
    """Consistent envelope for every incoming Mockoon / webhook business event."""

    event_id: str = Field(min_length=1)
    event_type: SupportedEventType
    schema_version: int = Field(default=1, ge=1)
    occurred_at: str = Field(min_length=1)
    source: str = Field(default="mockoon", min_length=1)
    aggregate_type: Literal["project", "time_entry", "invoice"]
    aggregate_id: str = Field(min_length=1)
    data: dict[str, Any] = Field(default_factory=dict)


class IngestResult(BaseModel):
    event_id: str
    status: Literal["accepted", "duplicate_ignored"]
    message: str


def ingest_event(db_path: Path, envelope: EventEnvelope) -> IngestResult:
    """Persist an incoming event to the SQLite inbox before acknowledging.

    Duplicate event_ids are idempotently ignored without modifying business state.

    Args:
        db_path: Path to SQLite database.
        envelope: Validated EventEnvelope.

    Returns:
        IngestResult indicating whether the event was accepted or duplicate_ignored.
    """
    init_db(db_path)
    now = _utc_now()
    with transaction(db_path) as conn:
        existing = conn.execute(
            "SELECT status FROM event_inbox WHERE event_id = ?",
            (envelope.event_id,),
        ).fetchone()
        if existing is not None:
            return IngestResult(
                event_id=envelope.event_id,
                status="duplicate_ignored",
                message=f"Duplicate event_id '{envelope.event_id}' ignored (already '{existing['status']}').",
            )

        conn.execute(
            """
            INSERT INTO event_inbox (
                event_id, event_type, schema_version, occurred_at, source,
                aggregate_type, aggregate_id, payload_json, status,
                retry_count, last_error, received_at, processed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                envelope.event_id,
                envelope.event_type,
                envelope.schema_version,
                envelope.occurred_at,
                envelope.source,
                envelope.aggregate_type,
                envelope.aggregate_id,
                envelope.model_dump_json(),
                "pending",
                0,
                None,
                now,
                None,
            ),
        )
    return IngestResult(
        event_id=envelope.event_id,
        status="accepted",
        message=f"Event '{envelope.event_id}' ({envelope.event_type}) persisted as pending.",
    )


def _apply_event(conn: Any, envelope: EventEnvelope) -> None:
    """Deterministically apply a single event to SQLite business tables."""
    etype = envelope.event_type
    data = envelope.data

    if etype == "project.created":
        conn.execute(
            """
            INSERT INTO projects (
                project_id, client_id, name, billing_type,
                budget_paise, recognized_revenue_paise, start_date, end_date, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id) DO UPDATE SET
                name = excluded.name,
                budget_paise = excluded.budget_paise,
                recognized_revenue_paise = excluded.recognized_revenue_paise,
                status = excluded.status
            """,
            (
                envelope.aggregate_id,
                str(data["client_id"]),
                str(data["name"]),
                str(data.get("billing_type", "time_and_materials")),
                int(data["budget_paise"]),
                int(data.get("recognized_revenue_paise", 0)),
                str(data.get("start_date", envelope.occurred_at[:10])),
                data.get("end_date"),
                str(data.get("status", "active")),
            ),
        )
        return

    if etype == "project.budget_updated":
        new_budget = int(data["budget_paise"])
        cur = conn.execute(
            "UPDATE projects SET budget_paise = ? WHERE project_id = ?",
            (new_budget, envelope.aggregate_id),
        )
        if cur.rowcount == 0:
            raise PermanentEventError(f"Project '{envelope.aggregate_id}' not found for budget update.")
        return

    if etype == "time_entry.created":
        conn.execute(
            """
            INSERT INTO time_entries (
                entry_id, project_id, member_id, work_date, hours, billable, billed, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entry_id) DO UPDATE SET
                hours = excluded.hours,
                billable = excluded.billable,
                billed = excluded.billed,
                notes = excluded.notes
            """,
            (
                envelope.aggregate_id,
                str(data["project_id"]),
                str(data["member_id"]),
                str(data.get("work_date", envelope.occurred_at[:10])),
                float(data["hours"]),
                int(data.get("billable", 1)),
                int(data.get("billed", 0)),
                str(data.get("notes", "Ingested via event webhook")),
            ),
        )
        return

    if etype == "time_entry.approved":
        cur = conn.execute(
            "UPDATE time_entries SET billable = 1, notes = COALESCE(notes, '') || ' [approved]' WHERE entry_id = ?",
            (envelope.aggregate_id,),
        )
        if cur.rowcount == 0:
            raise PermanentEventError(f"Time entry '{envelope.aggregate_id}' not found for approval.")
        return

    if etype == "invoice.created":
        conn.execute(
            """
            INSERT INTO invoices (
                invoice_id, client_id, project_id, issue_date, due_date, amount_paise, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(invoice_id) DO UPDATE SET
                amount_paise = excluded.amount_paise,
                due_date = excluded.due_date,
                status = excluded.status
            """,
            (
                envelope.aggregate_id,
                str(data["client_id"]),
                str(data["project_id"]),
                str(data.get("issue_date", envelope.occurred_at[:10])),
                str(data["due_date"]),
                int(data["amount_paise"]),
                str(data.get("status", "sent")),
            ),
        )
        return

    if etype == "invoice.payment_received":
        inv_row = conn.execute(
            "SELECT amount_paise FROM invoices WHERE invoice_id = ?",
            (envelope.aggregate_id,),
        ).fetchone()
        if inv_row is None:
            raise PermanentEventError(f"Invoice '{envelope.aggregate_id}' not found for payment.")

        payment_id = str(data.get("payment_id") or f"PAY-{uuid.uuid4().hex[:8].upper()}")
        amount_paise = int(data["amount_paise"])
        if amount_paise <= 0:
            raise PermanentEventError(f"Payment amount_paise must be positive, got {amount_paise}.")
        payment_date = str(data.get("payment_date", envelope.occurred_at[:10]))
        method = str(data.get("method", "bank_transfer"))

        conn.execute(
            """
            INSERT INTO payments (payment_id, invoice_id, payment_date, amount_paise, method)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(payment_id) DO NOTHING
            """,
            (payment_id, envelope.aggregate_id, payment_date, amount_paise, method),
        )
        paid_row = conn.execute(
            "SELECT COALESCE(SUM(amount_paise), 0) AS total_paid FROM payments WHERE invoice_id = ?",
            (envelope.aggregate_id,),
        ).fetchone()
        total_paid = int(paid_row["total_paid"])
        new_status = "paid" if total_paid >= int(inv_row["amount_paise"]) else "partial"
        conn.execute(
            "UPDATE invoices SET status = ? WHERE invoice_id = ?",
            (new_status, envelope.aggregate_id),
        )
        return

    raise ValueError(f"Unsupported event type: {etype}")


def process_pending_events(db_path: Path, config: AppConfig) -> dict[str, int]:
    """Process all pending and retryable events in the SQLite inbox.

    Args:
        db_path: Path to SQLite database.
        config: Application configuration.

    Returns:
        Counts of processed, retried, and failed events in this pass.
    """
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT event_id, payload_json, retry_count
            FROM event_inbox
            WHERE status IN ('pending', 'retry_pending')
            ORDER BY received_at ASC
            """
        ).fetchall()
    finally:
        conn.close()

    counts = {"processed": 0, "retried": 0, "failed": 0}
    any_processed = False

    for row in rows:
        event_id = str(row["event_id"])
        retry_count = int(row["retry_count"])
        try:
            envelope = EventEnvelope.model_validate_json(str(row["payload_json"]))
            with transaction(db_path) as tx:
                _apply_event(tx, envelope)
                tx.execute(
                    """
                    UPDATE event_inbox
                    SET status = 'processed', last_error = NULL, processed_at = ?
                    WHERE event_id = ?
                    """,
                    (_utc_now(), event_id),
                )
            counts["processed"] += 1
            any_processed = True
            logger.info("event_processed event_id=%s", event_id)
        except (PermanentEventError, KeyError, TypeError, ValueError) as exc:
            with transaction(db_path) as tx:
                tx.execute(
                    """
                    UPDATE event_inbox
                    SET status = 'failed', retry_count = ?, last_error = ?
                    WHERE event_id = ?
                    """,
                    (retry_count + 1, f"Permanent: {type(exc).__name__}: {exc}", event_id),
                )
            counts["failed"] += 1
            logger.warning("event_failed_permanent event_id=%s error=%s", event_id, exc)
        except Exception as exc:
            next_retry = retry_count + 1
            new_status = "failed" if next_retry >= MAX_EVENT_RETRIES else "retry_pending"
            with transaction(db_path) as tx:
                tx.execute(
                    """
                    UPDATE event_inbox
                    SET status = ?, retry_count = ?, last_error = ?
                    WHERE event_id = ?
                    """,
                    (new_status, next_retry, f"Transient: {type(exc).__name__}: {exc}", event_id),
                )
            if new_status == "failed":
                counts["failed"] += 1
            else:
                counts["retried"] += 1
            logger.warning("event_retry event_id=%s status=%s error=%s", event_id, new_status, exc)

    if any_processed:
        detect_and_persist_findings(db_path, config)

    return counts


def list_inbox_events(db_path: Path, limit: int = 50) -> list[dict[str, Any]]:
    """Return recent events from the durable event_inbox table."""
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT event_id, event_type, source, aggregate_type, aggregate_id,
                   status, retry_count, last_error, occurred_at, received_at, processed_at
            FROM event_inbox
            ORDER BY received_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_inbox_status_counts(db_path: Path) -> dict[str, int]:
    """Return aggregate counts per status in event_inbox."""
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM event_inbox GROUP BY status"
        ).fetchall()
        counts = {"pending": 0, "retry_pending": 0, "processed": 0, "failed": 0, "ignored": 0}
        for r in rows:
            counts[str(r["status"])] = int(r["cnt"])
        return counts
    finally:
        conn.close()
