"""CSV validation, preview, and transactional idempotent SQLite import service."""

from __future__ import annotations

import hashlib
import io
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import pandas as pd
from pydantic import BaseModel, ValidationError

from domainkit.config import DEMO_DATA_DIR
from domainkit.db import get_connection, init_db, transaction
from domainkit.models import (
    ClientRecord,
    InvoiceRecord,
    PaymentRecord,
    ProjectRecord,
    TeamCostRateRecord,
    TimeEntryRecord,
)
from domainkit.seed import generate_demo_csvs

DatasetName = Literal[
    "clients",
    "team_cost_rates",
    "projects",
    "time_entries",
    "invoices",
    "payments",
]

IMPORT_ORDER: list[DatasetName] = [
    "clients",
    "team_cost_rates",
    "projects",
    "time_entries",
    "invoices",
    "payments",
]

DATASET_SPECS: dict[DatasetName, dict[str, Any]] = {
    "clients": {
        "model": ClientRecord,
        "pk": "client_id",
        "columns": ["client_id", "name", "industry", "status", "created_at"],
        "fks": [],
    },
    "team_cost_rates": {
        "model": TeamCostRateRecord,
        "pk": "member_id",
        "columns": [
            "member_id",
            "member_name",
            "role",
            "hourly_cost_paise",
            "effective_from",
            "weekly_capacity_hours",
        ],
        "fks": [],
    },
    "projects": {
        "model": ProjectRecord,
        "pk": "project_id",
        "columns": [
            "project_id",
            "client_id",
            "name",
            "billing_type",
            "budget_paise",
            "recognized_revenue_paise",
            "start_date",
            "end_date",
            "status",
        ],
        "fks": [("client_id", "clients", "client_id")],
    },
    "time_entries": {
        "model": TimeEntryRecord,
        "pk": "entry_id",
        "columns": [
            "entry_id",
            "project_id",
            "member_id",
            "work_date",
            "hours",
            "billable",
            "billed",
            "notes",
        ],
        "fks": [("project_id", "projects", "project_id")],
    },
    "invoices": {
        "model": InvoiceRecord,
        "pk": "invoice_id",
        "columns": [
            "invoice_id",
            "client_id",
            "project_id",
            "issue_date",
            "due_date",
            "amount_paise",
            "status",
        ],
        "fks": [
            ("client_id", "clients", "client_id"),
            ("project_id", "projects", "project_id"),
        ],
    },
    "payments": {
        "model": PaymentRecord,
        "pk": "payment_id",
        "columns": ["payment_id", "invoice_id", "payment_date", "amount_paise", "method"],
        "fks": [("invoice_id", "invoices", "invoice_id")],
    },
}


class RowError(BaseModel):
    row_number: int
    primary_key: str
    reason: str


class ValidationResult(BaseModel):
    dataset_name: DatasetName
    file_name: str
    content_hash: str
    total_rows: int
    valid_rows_count: int
    invalid_rows: list[RowError]
    missing_columns: list[str]
    preview_rows: list[dict[str, Any]]
    already_imported_same_hash: bool
    is_valid: bool


class ImportResult(BaseModel):
    import_id: str
    dataset_name: DatasetName
    status: Literal["success", "failed", "duplicate_skipped"]
    total_rows: int
    valid_rows: int
    invalid_rows: int
    message: str
    validation: ValidationResult


def compute_sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_cell(val: Any) -> Any:
    if pd.isna(val):
        return None
    if isinstance(val, str):
        return val.strip()
    return val


def validate_csv_bytes(
    db_path: Path,
    dataset_name: DatasetName,
    file_name: str,
    content: bytes,
) -> tuple[ValidationResult, list[dict[str, Any]]]:
    """Validate CSV bytes against schema, PK uniqueness, and DB foreign keys.

    Args:
        db_path: Path to SQLite database.
        dataset_name: Target dataset identifier.
        file_name: Original uploaded filename.
        content: Raw CSV bytes.

    Returns:
        Tuple of (ValidationResult, list of validated row dicts ready for upsert).
    """
    spec = DATASET_SPECS[dataset_name]
    content_hash = compute_sha256(content)

    try:
        df = pd.read_csv(io.BytesIO(content), dtype=str, keep_default_na=True)
    except Exception as exc:
        result = ValidationResult(
            dataset_name=dataset_name,
            file_name=file_name,
            content_hash=content_hash,
            total_rows=0,
            valid_rows_count=0,
            invalid_rows=[RowError(row_number=0, primary_key="", reason=f"CSV parse error: {exc}")],
            missing_columns=[],
            preview_rows=[],
            already_imported_same_hash=False,
            is_valid=False,
        )
        return result, []

    df.columns = [str(c).strip() for c in df.columns]
    required_cols: list[str] = spec["columns"]
    missing_columns = [c for c in required_cols if c not in df.columns]

    conn = get_connection(db_path)
    try:
        existing_hash = conn.execute(
            "SELECT 1 FROM import_runs WHERE dataset_name = ? AND content_hash = ? AND status = 'success' LIMIT 1",
            (dataset_name, content_hash),
        ).fetchone()
        already_imported = existing_hash is not None

        fk_sets: dict[str, set[str]] = {}
        for fk_col, ref_table, ref_col in spec["fks"]:
            rows = conn.execute(f"SELECT {ref_col} FROM {ref_table}").fetchall()
            fk_sets[fk_col] = {str(r[0]) for r in rows}
    finally:
        conn.close()

    if missing_columns:
        preview_missing: list[dict[str, Any]] = [
            {str(k): v for k, v in rec.items()}
            for rec in df.head(10).fillna("").to_dict(orient="records")
        ]
        result = ValidationResult(
            dataset_name=dataset_name,
            file_name=file_name,
            content_hash=content_hash,
            total_rows=len(df),
            valid_rows_count=0,
            invalid_rows=[],
            missing_columns=missing_columns,
            preview_rows=preview_missing,
            already_imported_same_hash=already_imported,
            is_valid=False,
        )
        return result, []

    model_cls = spec["model"]
    pk_col: str = spec["pk"]
    seen_pks: set[str] = set()
    invalid_rows: list[RowError] = []
    valid_records: list[dict[str, Any]] = []

    for row_num, (_, row) in enumerate(df.iterrows(), start=2):
        raw_dict = {col: _clean_cell(row.get(col)) for col in required_cols}
        pk_val = str(raw_dict.get(pk_col) or "")

        if pk_val and pk_val in seen_pks:
            invalid_rows.append(
                RowError(
                    row_number=row_num,
                    primary_key=pk_val,
                    reason=f"Duplicate primary key '{pk_val}' in CSV",
                )
            )
            continue
        if pk_val:
            seen_pks.add(pk_val)

        try:
            parsed = model_cls.model_validate(raw_dict)
        except ValidationError as exc:
            msg = "; ".join(
                f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}"
                for err in exc.errors()
            )
            invalid_rows.append(
                RowError(row_number=row_num, primary_key=pk_val, reason=msg)
            )
            continue

        fk_failed = False
        for fk_col, ref_table, ref_col in spec["fks"]:
            fk_val = str(getattr(parsed, fk_col))
            if fk_val not in fk_sets[fk_col]:
                invalid_rows.append(
                    RowError(
                        row_number=row_num,
                        primary_key=pk_val,
                        reason=f"Foreign key violation: {fk_col}='{fk_val}' not found in {ref_table}.{ref_col}",
                    )
                )
                fk_failed = True
                break
        if fk_failed:
            continue

        dumped = parsed.model_dump()
        for k, v in list(dumped.items()):
            if hasattr(v, "isoformat"):
                dumped[k] = v.isoformat()
        valid_records.append(dumped)

    is_valid = len(invalid_rows) == 0 and len(missing_columns) == 0 and len(valid_records) > 0
    preview: list[dict[str, Any]] = [
        {str(k): v for k, v in rec.items()}
        for rec in df.head(10).fillna("").to_dict(orient="records")
    ]

    return (
        ValidationResult(
            dataset_name=dataset_name,
            file_name=file_name,
            content_hash=content_hash,
            total_rows=len(df),
            valid_rows_count=len(valid_records),
            invalid_rows=invalid_rows,
            missing_columns=missing_columns,
            preview_rows=preview,
            already_imported_same_hash=already_imported,
            is_valid=is_valid,
        ),
        valid_records,
    )


def import_csv_bytes(
    db_path: Path,
    dataset_name: DatasetName,
    file_name: str,
    content: bytes,
) -> ImportResult:
    """Validate and atomically import CSV bytes into SQLite.

    Args:
        db_path: Path to SQLite database.
        dataset_name: Target dataset identifier.
        file_name: Uploaded filename.
        content: Raw CSV bytes.

    Returns:
        ImportResult with status, counts, and validation details.
    """
    init_db(db_path)
    validation, valid_records = validate_csv_bytes(db_path, dataset_name, file_name, content)
    import_id = f"IMP-{uuid.uuid4().hex[:10].upper()}"
    now = _utc_now()

    if not validation.is_valid:
        error_summary = (
            f"Missing columns: {validation.missing_columns}"
            if validation.missing_columns
            else f"{len(validation.invalid_rows)} invalid rows"
        )
        with transaction(db_path) as conn:
            conn.execute(
                """
                INSERT INTO import_runs (
                    import_id, dataset_name, file_name, content_hash,
                    total_rows, valid_rows, invalid_rows, status, error_summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    import_id,
                    dataset_name,
                    file_name,
                    validation.content_hash,
                    validation.total_rows,
                    validation.valid_rows_count,
                    len(validation.invalid_rows),
                    "failed",
                    error_summary,
                    now,
                ),
            )
        return ImportResult(
            import_id=import_id,
            dataset_name=dataset_name,
            status="failed",
            total_rows=validation.total_rows,
            valid_rows=validation.valid_rows_count,
            invalid_rows=len(validation.invalid_rows),
            message=f"Import rejected: {error_summary}. No records were modified.",
            validation=validation,
        )

    if validation.already_imported_same_hash:
        with transaction(db_path) as conn:
            conn.execute(
                """
                INSERT INTO import_runs (
                    import_id, dataset_name, file_name, content_hash,
                    total_rows, valid_rows, invalid_rows, status, error_summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    import_id,
                    dataset_name,
                    file_name,
                    validation.content_hash,
                    validation.total_rows,
                    validation.valid_rows_count,
                    0,
                    "duplicate_skipped",
                    "Identical file hash already imported; skipped to prevent duplicates.",
                    now,
                ),
            )
        return ImportResult(
            import_id=import_id,
            dataset_name=dataset_name,
            status="duplicate_skipped",
            total_rows=validation.total_rows,
            valid_rows=validation.valid_rows_count,
            invalid_rows=0,
            message="Identical dataset already imported (content hash match). No duplicates created.",
            validation=validation,
        )

    spec = DATASET_SPECS[dataset_name]
    cols: list[str] = spec["columns"]
    pk_col: str = spec["pk"]
    placeholders = ", ".join("?" for _ in cols)
    col_list = ", ".join(cols)
    update_assignments = ", ".join(f"{c} = excluded.{c}" for c in cols if c != pk_col)
    sql = (
        f"INSERT INTO {dataset_name} ({col_list}) VALUES ({placeholders}) "
        f"ON CONFLICT({pk_col}) DO UPDATE SET {update_assignments}"
    )

    with transaction(db_path) as conn:
        for rec in valid_records:
            conn.execute(sql, [rec[c] for c in cols])
        conn.execute(
            """
            INSERT INTO import_runs (
                import_id, dataset_name, file_name, content_hash,
                total_rows, valid_rows, invalid_rows, status, error_summary, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                import_id,
                dataset_name,
                file_name,
                validation.content_hash,
                validation.total_rows,
                validation.valid_rows_count,
                0,
                "success",
                None,
                now,
            ),
        )

    return ImportResult(
        import_id=import_id,
        dataset_name=dataset_name,
        status="success",
        total_rows=validation.total_rows,
        valid_rows=validation.valid_rows_count,
        invalid_rows=0,
        message=f"Successfully imported {validation.valid_rows_count} rows into {dataset_name}.",
        validation=validation,
    )


def ensure_demo_data_loaded(db_path: Path, demo_dir: Path = DEMO_DATA_DIR) -> bool:
    """Initialize DB and load synthetic demo CSVs if no clients exist yet.

    Args:
        db_path: Path to SQLite database.
        demo_dir: Directory containing demo CSV fixtures.

    Returns:
        True if demo data was loaded during this call, False if already populated.
    """
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM clients").fetchone()
        if row and int(row["cnt"]) > 0:
            return False
    finally:
        conn.close()

    if not (demo_dir / "clients.csv").exists():
        generate_demo_csvs(demo_dir)

    for dataset in IMPORT_ORDER:
        csv_path = demo_dir / f"{dataset}.csv"
        import_csv_bytes(db_path, dataset, csv_path.name, csv_path.read_bytes())

    return True
