# DomainKit — AgencyOps Intelligence (v0.1 MVP)

**Event-driven, local-first vertical AI application** for small digital agencies and software studios.  
Ingests operational events via a **Mockoon → FastAPI → SQLite durable inbox**, processes them asynchronously with an `asyncio` worker, computes deterministic financial & delivery KPIs, detects rule-based anomalies, and runs a bounded read-only `WeeklyBusinessAnalyst` with DB-verified evidence and human feedback evaluation export.

---

## Architecture

```mermaid
flowchart LR
    subgraph Upstream["Simulated Upstream Systems"]
        M["Mockoon CLI<br/>REST + Webhooks<br/>(:3001)"]
    end

    subgraph Ingestion["FastAPI Ingestion & Worker (:8000)"]
        WH["POST /webhooks/mockoon<br/>Validate & Deduplicate"]
        WK["asyncio Event Worker<br/>Process, Retry, Recover"]
    end

    subgraph Storage["SQLite (WAL + FK)"]
        INBOX[("event_inbox")]
        BIZ[("clients · projects · team_cost_rates<br/>time_entries · invoices · payments")]
        INTEL[("findings · analysis_runs · tool_calls<br/>feedback · evaluation_cases")]
    end

    subgraph Engine["AgencyOps Intelligence"]
        KPI["Deterministic Analytics<br/>5 KPIs + 5 Rules"]
        AI["WeeklyBusinessAnalyst<br/>5 Read-Only Tools (Max 5 Calls)<br/>+ Deterministic Fallback"]
    end

    subgraph UI["Streamlit Dashboard (:8501)"]
        S1["1. Business Overview"]
        S2["2. Live Events & Data"]
        S3["3. Business Analyst"]
        S4["4. Feedback & Runs"]
    end

    M -->|"HTTP Webhook<br/>EventEnvelope"| WH
    WH -->|"Persist pending"| INBOX
    WK -->|"Poll & Claim"| INBOX
    WK -->|"Apply state"| BIZ
    BIZ --> KPI
    KPI -->|"Persist findings"| INTEL
    AI -->|"Read-only tools"| BIZ
    AI -->|"Read findings"| INTEL
    UI --> Storage
    UI -->|"Trigger review"| AI
```

### Event-Driven Processing Flow

```mermaid
sequenceDiagram
    autonumber
    participant M as Mockoon (:3001)
    participant API as FastAPI (:8000)
    participant DB as SQLite event_inbox
    participant W as asyncio Worker
    participant R as Rules Engine
    participant UI as Streamlit (:8501)

    M->>API: POST /webhooks/mockoon (EventEnvelope)
    API->>DB: Check event_id for duplicates
    alt New event_id
        API->>DB: INSERT status='pending'
        API-->>M: 200 OK (accepted)
    else Duplicate event_id
        API-->>M: 200 OK (duplicate_ignored)
    end
    W->>DB: Poll pending / retry_pending events
    W->>DB: Apply business mutation + mark 'processed'
    W->>R: Recompute KPIs & detect anomalies
    R->>DB: Upsert findings with verified evidence_refs
    UI->>DB: Display live event feed, KPIs & findings
```

---

## Screenshots (E2E Verified)

### 1. Business Overview
Deterministic KPIs, incomplete-cost-data guardrails, project budget consumption, and receivables aging.
![Business Overview](docs/screenshots/01-business-overview.png)

### 2. Live Events & Data
Durable SQLite `event_inbox` fed by FastAPI webhooks (`Mockoon -> FastAPI -> SQLite`), event simulation triggers, and optional CSV fallback import.
![Live Events and Data](docs/screenshots/02-live-events-and-data.png)

### 3. Business Analyst
Bounded `WeeklyBusinessAnalyst` output distinguishing verified facts, calculated metrics, interpretations, recommendations, DB-verified evidence, and inline feedback.
![Business Analyst](docs/screenshots/03-business-analyst.png)

### 4. Feedback & Runs
Persisted evaluation cases with JSONL export, human feedback log, analysis execution history, and read-only tool-call audit trail.
![Feedback and Runs](docs/screenshots/04-feedback-and-runs.png)

---

## Quick Start

### Prerequisites
- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/)
- *(Optional)* [Mockoon CLI](https://mockoon.com/cli/) for simulated upstream callbacks

### 1. Install Dependencies
```bash
uv sync
```

### 2. Start the FastAPI Event Ingestion & Worker Service
```bash
uv run uvicorn domainkit.api:app --host 127.0.0.1 --port 8000
```

### 3. Start the Streamlit Dashboard
In a second terminal:
```bash
uv run streamlit run app.py
```

On first launch, `data/agencyops.db` (SQLite with WAL mode and foreign keys) is automatically initialized with the reproducible synthetic demo agency (`SEED=42`). No external database or LLM API key is required.

### 4. *(Optional)* Start Mockoon Upstream Simulator
```bash
npx @mockoon/cli start --data mockoon/agencyops-env.json --port 3001
```
Trigger a simulated webhook callback:
```bash
curl -X POST http://127.0.0.1:3001/simulate/project-budget-warning
```

### 5. *(Optional)* Enable LLM Analyst Mode
By default, `WeeklyBusinessAnalyst` runs in **Deterministic Fallback Mode**.  
To use an OpenAI-compatible model (OpenAI or local Ollama):

```bash
export OPENAI_API_KEY="sk-..."
export OPENAI_MODEL="gpt-4o-mini"
# Or local Ollama:
# export OPENAI_BASE_URL="http://localhost:11434/v1"
# export OPENAI_MODEL="llama3.1"
```

---

## Event Contract & Supported Event Types

Every webhook uses one consistent `EventEnvelope` (`schema_version: 1`):
- `project.created`
- `project.budget_updated`
- `time_entry.created`
- `time_entry.approved`
- `invoice.created`
- `invoice.payment_received`

Constraints enforced in [events.py](src/domainkit/events.py):
- **Idempotency:** Duplicate `event_id` is ignored without mutating business state.
- **Durability:** Events are persisted to `event_inbox` before returning HTTP `200`.
- **Bounded Retries:** Failed events move to `retry_pending` up to `MAX_EVENT_RETRIES = 3`, then `failed`.
- **Recovery:** Pending events are automatically recovered on FastAPI startup.

---

## Deterministic Metrics & Rules

1. **Project Budget Consumption:** `Recorded delivery cost / Project budget × 100`
2. **Delivery Cost:** `Sum(hours × applicable hourly cost rate)` *(money persisted as integer paise)*
3. **Project Delivery Margin:** `(Recognized revenue - Delivery cost) / Recognized revenue × 100`
4. **Receivables Ageing:** Outstanding invoice balances grouped into Not Due, 1–30, 31–60, and >60 days overdue.
5. **Team Utilization:** `Billable hours / Available working hours × 100` over the 7-day reporting window.

Missing cost rates produce an explicit **Incomplete** metric instead of an invented number.  
Thresholds are configured in [config/thresholds.json](config/thresholds.json).

---

## Testing & Type Checking

```bash
uv run mypy src app.py
uv run pytest -v
```

### Live Backend Verification Artifacts
- [Backend API, Async Worker & SQLite Proof](docs/evidence/backend_proof.txt) — captures `POST /webhooks/mockoon` (`accepted` + `duplicate_ignored`), automatic `asyncio` worker transition to `processed`, rule-triggered `FND-BUDGET-PRJ-003` (`124.5%`), `analysis_runs` / `tool_calls` audit rows, and `evaluation_cases`.
- [Uvicorn Server Logs](docs/evidence/uvicorn.log) — live FastAPI startup, healthcheck, webhook ingestion, and event feed HTTP logs.

---

## License
Apache-2.0
