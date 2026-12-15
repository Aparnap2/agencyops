# Changelog

All notable changes to DomainKit — AgencyOps Intelligence are documented in this file.

## [0.2.0-pilot] — 2026-12-15 (Engineering Pilot-Ready)
### Added
- Permanent vs. transient event error classification (`PermanentEventError`) in `events.py`.
- SQLite `BEGIN IMMEDIATE` + `PRAGMA busy_timeout = 15000` for concurrent webhook/worker safety.
- Fixed 15-scenario golden evaluation suite (`tests/test_eval_suite.py`) and pilot-readiness tests (`tests/test_pilot_readiness.py`).
- `.env.example`, structured `event_id` / `run_id` logging, and Operational Readiness Runbook (`docs/OPERATIONS.md`).

## [0.1.0] — 2026-12-15 (Technical MVP)
### Added
- Event-driven ingestion (`Mockoon -> FastAPI -> SQLite event_inbox -> asyncio worker`) with idempotent `event_id` deduplication, bounded retries, and startup recovery.
- Deterministic analytics for 5 agency KPIs (money persisted in integer paise) and 5 rule-based anomaly detectors.
- Bounded `WeeklyBusinessAnalyst` via PydanticAI + OpenRouter with 5 read-only tools, DB-verified evidence references, deterministic fallback, and optional Arize Phoenix OTLP/HTTP tracing.
- 4-page Streamlit UI, human feedback persistence, JSONL evaluation export, and Playwright E2E + backend proof artifacts.
