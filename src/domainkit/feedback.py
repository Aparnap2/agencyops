"""Human feedback, regression evaluation case persistence, JSONL export, and execution history."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from domainkit.db import get_connection, init_db, transaction
from domainkit.models import WeeklyReviewReport

FeedbackType = Literal["correct", "incorrect", "missing_context"]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def submit_feedback(
    db_path: Path,
    finding_id: str,
    feedback_type: FeedbackType,
    correction_note: str | None = None,
    run_id: str | None = None,
) -> tuple[str, str]:
    """Persist human feedback for a finding and create a linked evaluation case.

    Feedback never silently alters calculation logic or prompts.

    Args:
        db_path: Path to SQLite database.
        finding_id: Target finding ID.
        feedback_type: One of 'correct', 'incorrect', 'missing_context'.
        correction_note: Optional human explanation or correction.
        run_id: Optional analysis run ID.

    Returns:
        Tuple of (feedback_id, case_id).
    """
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        finding_row = conn.execute(
            "SELECT * FROM findings WHERE finding_id = ?", (finding_id,)
        ).fetchone()
    finally:
        conn.close()

    if finding_row is None:
        raise ValueError(f"Finding '{finding_id}' does not exist.")

    feedback_id = f"FB-{uuid.uuid4().hex[:10].upper()}"
    case_id = f"EVAL-{uuid.uuid4().hex[:10].upper()}"
    now = _utc_now()
    note = correction_note.strip() if correction_note else None

    snapshot = {
        "finding_id": str(finding_row["finding_id"]),
        "rule_id": str(finding_row["rule_id"]),
        "entity_type": str(finding_row["entity_type"]),
        "entity_id": str(finding_row["entity_id"]),
        "severity": str(finding_row["severity"]),
        "reporting_period": str(finding_row["reporting_period"]),
        "metric_value": str(finding_row["metric_value"]),
        "threshold": str(finding_row["threshold"]),
        "summary": str(finding_row["summary"]),
        "evidence_refs": json.loads(str(finding_row["evidence_refs_json"])),
    }

    with transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO feedback (
                feedback_id, finding_id, run_id, feedback_type, correction_note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (feedback_id, finding_id, run_id, feedback_type, note, now),
        )
        conn.execute(
            """
            INSERT INTO evaluation_cases (
                case_id, feedback_id, finding_id, rule_id, entity_id,
                expected_label, input_snapshot_json, correction_note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                feedback_id,
                finding_id,
                str(finding_row["rule_id"]),
                str(finding_row["entity_id"]),
                feedback_type,
                json.dumps(snapshot),
                note,
                now,
            ),
        )

    return feedback_id, case_id


def export_evaluation_cases_jsonl(db_path: Path) -> str:
    """Export all evaluation cases as JSONL."""
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM evaluation_cases ORDER BY created_at DESC"
        ).fetchall()
    finally:
        conn.close()

    lines: list[str] = []
    for r in rows:
        record = {
            "case_id": str(r["case_id"]),
            "feedback_id": str(r["feedback_id"]),
            "finding_id": str(r["finding_id"]),
            "rule_id": str(r["rule_id"]),
            "entity_id": str(r["entity_id"]),
            "expected_label": str(r["expected_label"]),
            "input_snapshot": json.loads(str(r["input_snapshot_json"])),
            "correction_note": r["correction_note"],
            "created_at": str(r["created_at"]),
        }
        lines.append(json.dumps(record))
    return "\n".join(lines) + ("\n" if lines else "")


def get_latest_analysis_run(
    db_path: Path,
) -> tuple[dict[str, Any] | None, WeeklyReviewReport | None]:
    """Return the most recent completed analysis run and its parsed report."""
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM analysis_runs ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    if not row:
        return None, None
    meta = dict(row)
    try:
        report = WeeklyReviewReport.model_validate_json(str(row["report_json"]))
    except Exception:
        report = None
    return meta, report


def get_execution_history(db_path: Path) -> dict[str, list[dict[str, Any]]]:
    """Load import runs, analysis runs, tool calls, feedback, and evaluation cases."""
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        return {
            "import_runs": [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM import_runs ORDER BY created_at DESC LIMIT 50"
                ).fetchall()
            ],
            "analysis_runs": [
                dict(r)
                for r in conn.execute(
                    "SELECT run_id, reporting_period, mode, model_name, status, "
                    "tool_call_count, error_message, duration_ms, created_at "
                    "FROM analysis_runs ORDER BY created_at DESC LIMIT 50"
                ).fetchall()
            ],
            "tool_calls": [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM tool_calls ORDER BY created_at DESC LIMIT 100"
                ).fetchall()
            ],
            "feedback": [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM feedback ORDER BY created_at DESC LIMIT 50"
                ).fetchall()
            ],
            "evaluation_cases": [
                dict(r)
                for r in conn.execute(
                    "SELECT case_id, feedback_id, finding_id, rule_id, entity_id, "
                    "expected_label, correction_note, created_at "
                    "FROM evaluation_cases ORDER BY created_at DESC LIMIT 50"
                ).fetchall()
            ],
        }
    finally:
        conn.close()
