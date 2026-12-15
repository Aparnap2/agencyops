# DomainKit — Operational Readiness Runbook (v0.2 Pilot)

This runbook covers installing, configuring, backing up, recovering, and troubleshooting DomainKit locally for agency pilot deployments.

---

## 1. Installation (Clean Environment)

Prerequisites:
- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/)

```bash
git clone https://github.com/Aparnap2/agencyops.git
cd agencyops
uv sync
```

Start the services:
```bash
# Terminal 1: FastAPI event ingestion + asyncio worker
uv run uvicorn domainkit.api:app --host 127.0.0.1 --port 8000

# Terminal 2: Streamlit dashboard
uv run streamlit run app.py
```

*(Optional)* Start Arize Phoenix for LLM trace observability:
```bash
uv run phoenix serve
```

---

## 2. Configuration

### Thresholds (`config/thresholds.json`)
| Key | Default | Meaning |
| --- | --- | --- |
| `budget_consumption_warning_pct` | `80.0` | Triggers `RULE_BUDGET_CONSUMPTION_HIGH` |
| `delivery_margin_min_pct` | `25.0` | Triggers `RULE_LOW_DELIVERY_MARGIN` |
| `unbilled_hours_threshold` | `25.0` | Triggers `RULE_UNBILLED_HOURS_HIGH` |
| `weekly_available_hours_per_member` | `40.0` | Baseline weekly capacity per team member |
| `max_analyst_tool_calls` | `5` | Hard cap on read-only tool calls per analysis |
| `llm_timeout_seconds` | `45` | Timeout for OpenRouter LLM calls |

### Environment Variables (`.env`)
```bash
# Optional: OpenRouter LLM analyst (if omitted, deterministic fallback runs)
OPENROUTER_API_KEY=sk-or-...
OPENROUTER_MODEL=meta/muse-ember-1.1:free

# Optional: Arize Phoenix observability (if down, core app still runs)
PHOENIX_ENABLED=true
PHOENIX_COLLECTOR_ENDPOINT=http://localhost:6006
PHOENIX_PROJECT_NAME=agencyops-dev

# Optional overrides
AGENCYOPS_DB_PATH=./data/agencyops.db
AGENCYOPS_LLM_TIMEOUT=45
AGENCYOPS_MAX_TOOL_CALLS=5
```

---

## 3. Secrets Management

- **Never commit `.env` or `.streamlit/secrets.toml` to Git** (both are listed in `.gitignore`).
- `OPENROUTER_API_KEY` is read from environment variables or `.env` at runtime and is never written to SQLite, `analysis_runs`, or Phoenix trace attributes.
- When an external LLM key is active, the **Business Analyst** page displays a security notice before sending aggregated metrics and finding summaries to OpenRouter.

---

## 4. Backups & Recovery

DomainKit stores all state in SQLite (`data/agencyops.db`) using `WAL` mode and `PRAGMA foreign_keys = ON`.

### Hot Online Backup (Safe While Running)
Do **not** copy `.db` with `cp` while writes are active without including `-wal`. Use SQLite's `.backup` command:
```bash
mkdir -p backups
sqlite3 data/agencyops.db ".backup backups/agencyops-$(date +%Y%m%d-%H%M%S).db"
```

### Restore From Backup
1. Stop `uvicorn` and `streamlit`.
2. Remove stale `-wal` and `-shm` files and restore the backup:
   ```bash
   rm -f data/agencyops.db-wal data/agencyops.db-shm
   cp backups/agencyops-YYYYMMDD-HHMMSS.db data/agencyops.db
   ```
3. Restart `uvicorn` and `streamlit`.

### Pending Event Recovery
On FastAPI startup (`lifespan` in `src/domainkit/api.py`), `process_pending_events` automatically runs before the background loop starts, recovering any `pending` or `retry_pending` events persisted in `event_inbox`.

---

## 5. Troubleshooting

| Symptom | Cause | Resolution |
| --- | --- | --- |
| `phoenix serve` fails with `Failed to bind to address 127.0.0.1:4317` | Another local process is using gRPC port `4317` | Start Phoenix with `PHOENIX_GRPC_PORT=4319 uv run phoenix serve` (OTLP HTTP still uses `6006`) |
| Analyst runs in `deterministic_fallback` despite `OPENROUTER_API_KEY` set | Provider rate limit (429), timeout, or schema rejection | Check `analysis_runs.error_message` on **Feedback and Runs**; retry later or switch `OPENROUTER_MODEL` |
| Event stays in `failed` in `event_inbox` | Transient error exceeded `MAX_EVENT_RETRIES = 3` or missing FK (e.g. unknown `project_id`) | Inspect `last_error` on **Live Events & Data**, fix upstream record, and re-send with a new `event_id` |
| `database is locked` | Long-running external SQLite CLI session holding a write lock | Close external SQLite shells; DomainKit uses WAL mode + 15s connection timeout |

---

## 6. Pilot Customer Validation Checklist (Business Finish Line)

Use this checklist during each of the 3 agency owner evaluation sessions:
- [ ] Owner understands the 5 overview KPIs without technical explanation.
- [ ] Owner identifies why each top finding was triggered and verifies its evidence records.
- [ ] Owner uses **Correct / Incorrect / Missing context** feedback on at least 2 findings.
- [ ] Weekly review takes **5–10 minutes** end-to-end.
- [ ] Record whether the owner would pay for recurring weekly use (`Yes / No / Conditions`).
