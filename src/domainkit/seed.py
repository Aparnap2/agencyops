"""Deterministic synthetic demo dataset generator for AgencyOps."""

from __future__ import annotations

import csv
import random
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path

from domainkit.config import DEMO_DATA_DIR

DEMO_AS_OF_DATE = date(2026, 12, 14)
DEMO_SEED = 42


def generate_demo_csvs(output_dir: Path = DEMO_DATA_DIR, seed: int = DEMO_SEED) -> dict[str, Path]:
    """Generate reproducible synthetic agency CSV fixtures with seeded anomalies.

    Args:
        output_dir: Directory where CSV files will be written.
        seed: Fixed random seed for reproducibility.

    Returns:
        Mapping of dataset name to generated CSV file path.
    """
    rng = random.Random(seed)
    output_dir.mkdir(parents=True, exist_ok=True)

    clients = [
        ("CLI-001", "FinPulse Technologies", "Fintech", "active", "2026-01-10T09:00:00Z"),
        ("CLI-002", "Verve Retail Group", "E-Commerce", "active", "2026-02-14T09:00:00Z"),
        ("CLI-003", "MedBridge Health", "Healthcare", "active", "2026-03-05T09:00:00Z"),
        ("CLI-004", "Kinetix Logistics", "Supply Chain", "active", "2026-04-20T09:00:00Z"),
        ("CLI-005", "Northstar EduTech", "EdTech", "active", "2026-05-12T09:00:00Z"),
    ]

    # Budget & recognized revenue in paise (1 INR = 100 paise)
    projects = [
        # PRJ-001: Approaching budget limit (>80%)
        ("PRJ-001", "CLI-001", "Core Banking Portal", "fixed_fee", 45_000_000, 40_000_000, "2026-10-01", "2026-12-31", "active"),
        # PRJ-002: Declining / low margin (<25%)
        ("PRJ-002", "CLI-001", "KYC Automation API", "fixed_fee", 35_000_000, 26_000_000, "2026-10-15", "2026-12-20", "active"),
        # PRJ-003: Healthy project
        ("PRJ-003", "CLI-002", "Checkout Redesign", "time_and_materials", 50_000_000, 42_000_000, "2026-09-15", "2027-01-15", "active"),
        # PRJ-004: Healthy retainer
        ("PRJ-004", "CLI-002", "Growth Analytics Retainer", "retainer", 25_000_000, 22_000_000, "2026-10-01", "2027-03-31", "active"),
        # PRJ-005: Substantial unbilled effort for CLI-003
        ("PRJ-005", "CLI-003", "Patient Triage Mobile App", "time_and_materials", 60_000_000, 45_000_000, "2026-10-01", "2027-02-28", "active"),
        # PRJ-006: Healthy project
        ("PRJ-006", "CLI-004", "Fleet Dispatch Dashboard", "fixed_fee", 40_000_000, 34_000_000, "2026-10-10", "2027-01-31", "active"),
        # PRJ-007: Healthy project
        ("PRJ-007", "CLI-005", "LMS Assessment Engine", "time_and_materials", 30_000_000, 24_000_000, "2026-11-01", "2027-02-15", "active"),
        # PRJ-008: Missing cost-rate information (MEM-015 has NULL hourly_cost_paise)
        ("PRJ-008", "CLI-005", "AI Tutor Prototype", "time_and_materials", 28_000_000, 18_000_000, "2026-11-15", "2027-01-30", "active"),
    ]

    team_cost_rates = [
        ("MEM-001", "Aarav Mehta", "Principal Architect", 350_000, "2026-01-01", 40.0),
        ("MEM-002", "Diya Nair", "Senior Backend Engineer", 260_000, "2026-01-01", 40.0),
        ("MEM-003", "Rohan Kulkarni", "Senior Frontend Engineer", 240_000, "2026-01-01", 40.0),
        ("MEM-004", "Sneha Iyer", "Product Designer", 210_000, "2026-01-01", 40.0),
        ("MEM-005", "Vikram Joshi", "Full-Stack Engineer", 200_000, "2026-01-01", 40.0),
        ("MEM-006", "Ananya Rao", "QA Lead", 180_000, "2026-01-01", 40.0),
        ("MEM-007", "Kabir Sharma", "DevOps Engineer", 250_000, "2026-01-01", 40.0),
        ("MEM-008", "Meera Patel", "Backend Engineer", 175_000, "2026-01-01", 40.0),
        ("MEM-009", "Arjun Verma", "Frontend Engineer", 165_000, "2026-01-01", 40.0),
        ("MEM-010", "Priya Menon", "Project Manager", 220_000, "2026-01-01", 40.0),
        ("MEM-011", "Siddharth Bose", "Data Engineer", 230_000, "2026-01-01", 40.0),
        ("MEM-012", "Neha Gupta", "UX Researcher", 190_000, "2026-01-01", 40.0),
        ("MEM-013", "Karan Malhotra", "Mobile Engineer", 225_000, "2026-01-01", 40.0),
        ("MEM-014", "Tanya Sinha", "QA Engineer", 145_000, "2026-01-01", 40.0),
        # MEM-015 deliberately has missing cost rate
        ("MEM-015", "Devansh Roy", "Contract ML Engineer", None, "2026-11-01", 40.0),
    ]

    time_entries: list[tuple[str, str, str, str, float, int, int, str]] = []
    entry_idx = 1

    def add_entry(
        project_id: str,
        member_id: str,
        work_date: date,
        hours: float,
        billable: int,
        billed: int,
        notes: str,
    ) -> None:
        nonlocal entry_idx
        time_entries.append(
            (
                f"TE-{entry_idx:04d}",
                project_id,
                member_id,
                work_date.isoformat(),
                round(hours, 2),
                billable,
                billed,
                notes,
            )
        )
        entry_idx += 1

    # Seeded Scenario 1: PRJ-001 approaching budget limit (~88% of 450,000 INR = ~396,000 INR)
    # Using MEM-001 (3,500/hr) and MEM-002 (2,600/hr) across 18 entries
    for i in range(18):
        d = date(2026, 11, 23) + timedelta(days=i % 20)
        member = "MEM-001" if i % 2 == 0 else "MEM-002"
        add_entry("PRJ-001", member, d, 7.25, 1, 1, "Core banking API sprint")

    # Seeded Scenario 2: PRJ-002 declining margin (<25% of 260,000 INR recognized revenue)
    # Delivery cost ~225,000 INR -> margin ~13.5%
    for i in range(16):
        d = date(2026, 11, 25) + timedelta(days=i % 18)
        member = "MEM-001" if i < 6 else "MEM-007"
        add_entry("PRJ-002", member, d, 5.0, 1, 1, "KYC rework and compliance fixes")

    # Seeded Scenario 4: PRJ-005 (CLI-003) substantial unbilled effort (>30 hours unbilled)
    for i in range(16):
        d = date(2026, 12, 1) + timedelta(days=i % 12)
        billed = 0 if i < 8 else 1
        hours = 5.0 if billed == 0 else 4.0
        member = "MEM-013" if i % 2 == 0 else "MEM-005"
        add_entry("PRJ-005", member, d, hours, 1, billed, "Mobile triage screens")

    # Seeded Scenario 5: PRJ-008 has time entries from MEM-015 (missing cost rate)
    for i in range(12):
        d = date(2026, 12, 1) + timedelta(days=i % 12)
        member = "MEM-015" if i < 5 else "MEM-011"
        add_entry("PRJ-008", member, d, 6.0, 1, 1, "AI tutor prototype pipeline")

    # Healthy entries for PRJ-003, PRJ-004, PRJ-006, PRJ-007 (60+ entries -> total > 120)
    healthy_configs = [
        ("PRJ-003", ["MEM-003", "MEM-004", "MEM-009", "MEM-006"], 18),
        ("PRJ-004", ["MEM-011", "MEM-010", "MEM-008"], 14),
        ("PRJ-006", ["MEM-002", "MEM-005", "MEM-014"], 16),
        ("PRJ-007", ["MEM-003", "MEM-008", "MEM-012"], 14),
    ]
    for proj_id, members, count in healthy_configs:
        for i in range(count):
            d = date(2026, 11, 30) + timedelta(days=rng.randint(0, 13))
            member = members[i % len(members)]
            hrs = rng.choice([4.0, 5.0, 6.0, 6.5])
            billable = 0 if i % 7 == 0 else 1
            billed = 1 if billable == 1 else 0
            add_entry(proj_id, member, d, hrs, billable, billed, "Planned sprint delivery")

    # 15 invoices (including overdue ones for Seeded Scenario 3)
    invoices = [
        ("INV-001", "CLI-001", "PRJ-001", "2026-10-15", "2026-11-14", 20_000_000, "paid"),
        ("INV-002", "CLI-001", "PRJ-001", "2026-11-20", "2026-12-20", 20_000_000, "sent"),
        # Overdue 35 days (31-60 bucket)
        ("INV-003", "CLI-001", "PRJ-002", "2026-10-10", "2026-11-09", 15_000_000, "overdue"),
        ("INV-004", "CLI-001", "PRJ-002", "2026-11-25", "2026-12-25", 11_000_000, "sent"),
        ("INV-005", "CLI-002", "PRJ-003", "2026-10-05", "2026-11-04", 22_000_000, "paid"),
        ("INV-006", "CLI-002", "PRJ-003", "2026-11-15", "2026-12-15", 20_000_000, "sent"),
        # Overdue 14 days (1-30 bucket)
        ("INV-007", "CLI-002", "PRJ-004", "2026-10-31", "2026-11-30", 12_000_000, "partial"),
        ("INV-008", "CLI-002", "PRJ-004", "2026-12-01", "2026-12-31", 10_000_000, "sent"),
        ("INV-009", "CLI-003", "PRJ-005", "2026-10-15", "2026-11-14", 25_000_000, "paid"),
        ("INV-010", "CLI-003", "PRJ-005", "2026-11-20", "2026-12-20", 20_000_000, "sent"),
        # Overdue 65 days (>60 bucket)
        ("INV-011", "CLI-004", "PRJ-006", "2026-09-10", "2026-10-10", 18_000_000, "overdue"),
        ("INV-012", "CLI-004", "PRJ-006", "2026-11-10", "2026-12-10", 16_000_000, "paid"),
        ("INV-013", "CLI-005", "PRJ-007", "2026-11-05", "2026-12-05", 14_000_000, "paid"),
        ("INV-014", "CLI-005", "PRJ-007", "2026-12-01", "2026-12-31", 10_000_000, "sent"),
        ("INV-015", "CLI-005", "PRJ-008", "2026-11-25", "2026-12-25", 18_000_000, "sent"),
    ]

    # 10 payment records
    payments = [
        ("PAY-001", "INV-001", "2026-11-10", 20_000_000, "bank_transfer"),
        ("PAY-002", "INV-005", "2026-11-01", 22_000_000, "bank_transfer"),
        ("PAY-003", "INV-007", "2026-11-28", 5_000_000, "upi"),
        ("PAY-004", "INV-009", "2026-11-12", 15_000_000, "bank_transfer"),
        ("PAY-005", "INV-009", "2026-11-14", 10_000_000, "bank_transfer"),
        ("PAY-006", "INV-012", "2026-12-08", 16_000_000, "bank_transfer"),
        ("PAY-007", "INV-013", "2026-12-02", 14_000_000, "neft"),
        ("PAY-008", "INV-003", "2026-11-05", 3_000_000, "neft"),
        ("PAY-009", "INV-006", "2026-12-10", 8_000_000, "bank_transfer"),
        ("PAY-010", "INV-010", "2026-12-11", 5_000_000, "bank_transfer"),
    ]

    datasets: dict[str, tuple[list[str], Sequence[Sequence[object]]]] = {
        "clients": (["client_id", "name", "industry", "status", "created_at"], clients),
        "projects": (
            [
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
            projects,
        ),
        "team_cost_rates": (
            [
                "member_id",
                "member_name",
                "role",
                "hourly_cost_paise",
                "effective_from",
                "weekly_capacity_hours",
            ],
            team_cost_rates,
        ),
        "time_entries": (
            [
                "entry_id",
                "project_id",
                "member_id",
                "work_date",
                "hours",
                "billable",
                "billed",
                "notes",
            ],
            time_entries,
        ),
        "invoices": (
            [
                "invoice_id",
                "client_id",
                "project_id",
                "issue_date",
                "due_date",
                "amount_paise",
                "status",
            ],
            invoices,
        ),
        "payments": (
            ["payment_id", "invoice_id", "payment_date", "amount_paise", "method"],
            payments,
        ),
    }

    written: dict[str, Path] = {}
    for name, (headers, rows) in datasets.items():
        path = output_dir / f"{name}.csv"
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(headers)
            for row in rows:
                writer.writerow(["" if v is None else v for v in row])
        written[name] = path

    return written
