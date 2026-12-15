"""DomainKit — AgencyOps Intelligence MVP (Streamlit UI)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
import streamlit as st

from domainkit.analyst import run_weekly_analysis
from domainkit.analytics import (
    compute_business_overview,
    detect_and_persist_findings,
    format_paise,
    load_persisted_findings,
)
from domainkit.config import load_config
from domainkit.db import get_connection
from domainkit.events import (
    EventEnvelope,
    get_inbox_status_counts,
    ingest_event,
    list_inbox_events,
    process_pending_events,
)
from domainkit.feedback import (
    export_evaluation_cases_jsonl,
    get_execution_history,
    get_latest_analysis_run,
    submit_feedback,
)
from domainkit.importer import (
    IMPORT_ORDER,
    ensure_demo_data_loaded,
    import_csv_bytes,
    validate_csv_bytes,
)

st.set_page_config(
    page_title="DomainKit — AgencyOps Intelligence",
    page_icon="📊",
    layout="wide",
)

config = load_config()
db_path = config.db_path
ensure_demo_data_loaded(db_path)


def _format_local_ts(utc_iso: str | None) -> str:
    if not utc_iso:
        return "Never"
    try:
        dt = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
        local_dt = dt.astimezone(ZoneInfo(config.timezone))
        return local_dt.strftime(f"%Y-%m-%d %H:%M ({config.timezone})")
    except Exception:
        return utc_iso


st.sidebar.title("DomainKit: AgencyOps")
st.sidebar.caption("Local-first weekly business intelligence")
page = st.sidebar.radio(
    "Navigation",
    ["Business Overview", "Live Events & Data", "Business Analyst", "Feedback and Runs"],
)

if config.openai_api_key or config.openai_base_url:
    st.sidebar.info(f"LLM Mode: {config.openai_model}")
else:
    st.sidebar.success("LLM Mode: Deterministic Fallback (No API Key)")


if page == "Business Overview":
    st.title("Business Overview")
    overview = compute_business_overview(db_path, config)
    findings = detect_and_persist_findings(db_path, config)
    latest_meta, _latest_report = get_latest_analysis_run(db_path)

    st.caption(
        f"Reporting Period: **{overview.reporting_period}** | "
        f"As-of Date: **{overview.as_of_date}** | "
        f"Latest Analysis: **{_format_local_ts(latest_meta['created_at'] if latest_meta else None)}**"
    )

    col1, col2, col3, col4, col5 = st.columns(5)
    col1.metric(
        "Recognized Revenue",
        format_paise(overview.total_recognized_revenue_paise, config.currency_symbol),
    )
    col2.metric(
        "Delivery Margin",
        f"{overview.overall_delivery_margin_pct:.1f}%"
        if overview.overall_delivery_margin_pct is not None
        else "Incomplete",
    )
    col3.metric("Projects at Risk", str(overview.projects_at_risk_count))
    col4.metric(
        "Overdue Receivables",
        format_paise(overview.overdue_receivables_paise, config.currency_symbol),
    )
    col5.metric("Team Utilization", f"{overview.team_utilization_pct:.1f}%")

    if overview.incomplete_data_warnings:
        st.warning(
            "**Incomplete Source Data:** Overall delivery cost and margin cannot be finalized "
            "until missing cost rates are provided:\n- "
            + "\n- ".join(overview.incomplete_data_warnings)
        )

    c_left, c_right = st.columns(2)
    with c_left:
        st.subheader("Project Budget Consumption (%)")
        proj_chart_df = pd.DataFrame(
            [
                {
                    "Project": f"{p.project_id}: {p.project_name}",
                    "Budget Consumption (%)": p.budget_consumption_pct or 0.0,
                }
                for p in overview.project_metrics
            ]
        ).set_index("Project")
        st.bar_chart(proj_chart_df)

    with c_right:
        st.subheader("Receivables Aging (INR)")
        ag = overview.receivables_aging
        aging_df = pd.DataFrame(
            {
                "Bucket": ["Not Due", "1-30 Days", "31-60 Days", ">60 Days"],
                "Amount (INR)": [
                    ag.not_due_paise / 100.0,
                    ag.days_1_30_paise / 100.0,
                    ag.days_31_60_paise / 100.0,
                    ag.days_over_60_paise / 100.0,
                ],
            }
        ).set_index("Bucket")
        st.bar_chart(aging_df)

    st.subheader("Project Financial & Delivery Breakdown")
    proj_table = pd.DataFrame(
        [
            {
                "Project ID": p.project_id,
                "Project": p.project_name,
                "Client": p.client_name,
                "Budget": format_paise(p.budget_paise, config.currency_symbol),
                "Recognized Rev": format_paise(p.recognized_revenue_paise, config.currency_symbol),
                "Delivery Cost": format_paise(p.delivery_cost_paise, config.currency_symbol),
                "Budget Used %": f"{p.budget_consumption_pct:.1f}%"
                if p.budget_consumption_pct is not None
                else "Incomplete",
                "Margin %": f"{p.delivery_margin_pct:.1f}%"
                if p.delivery_margin_pct is not None
                else "Incomplete",
                "Unbilled Hrs": p.unbilled_hours,
                "Data Complete": "Yes" if p.is_complete else "No",
            }
            for p in overview.project_metrics
        ]
    )
    st.dataframe(proj_table, use_container_width=True, hide_index=True)

    st.subheader(f"Important Findings ({len(findings)})")
    if findings:
        f_df = pd.DataFrame(
            [
                {
                    "Finding ID": f.finding_id,
                    "Severity": f.severity.upper(),
                    "Rule": f.rule_id,
                    "Entity": f"{f.entity_type}:{f.entity_id}",
                    "Metric": f.metric_value,
                    "Threshold": f.threshold,
                    "Summary": f.summary,
                }
                for f in findings
            ]
        )
        st.dataframe(f_df, use_container_width=True, hide_index=True)

    with st.expander("Metric & Accounting Assumptions"):
        st.write(f"- **Revenue Recognition:** {overview.revenue_recognition_note}")
        st.write(f"- **Team Utilization:** {overview.utilization.assumption_note}")


elif page == "Live Events & Data":
    st.title("Live Event Feed & Data Management")

    st.subheader("Event Inbox Status (Mockoon → FastAPI → SQLite)")
    inbox_counts = get_inbox_status_counts(db_path)
    ec1, ec2, ec3, ec4 = st.columns(4)
    ec1.metric("Pending", inbox_counts["pending"])
    ec2.metric("Processed", inbox_counts["processed"])
    ec3.metric("Retry Pending", inbox_counts["retry_pending"])
    ec4.metric("Failed", inbox_counts["failed"])

    st.caption(
        "Simulate an upstream business event (posts to FastAPI `POST /webhooks/mockoon` when running, "
        "or ingests directly into SQLite `event_inbox` locally)."
    )
    sim_c1, sim_c2, sim_c3 = st.columns(3)

    def _dispatch_event(envelope: EventEnvelope) -> None:
        try:
            resp = httpx.post(
                "http://127.0.0.1:8000/webhooks/mockoon",
                json=envelope.model_dump(),
                timeout=2.0,
            )
            if resp.status_code < 300:
                st.success(f"Webhook accepted by FastAPI: {resp.json()['message']}")
                return
        except Exception:
            pass
        res = ingest_event(db_path, envelope)
        process_pending_events(db_path, config)
        st.success(f"Ingested & processed locally: {res.message}")

    if sim_c1.button("Simulate: project.budget_updated"):
        _dispatch_event(
            EventEnvelope(
                event_id=f"evt_budget_{uuid.uuid4().hex[:6]}",
                event_type="project.budget_updated",
                occurred_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                source="mockoon",
                aggregate_type="project",
                aggregate_id="PRJ-003",
                data={"budget_paise": 26_000_000},
            )
        )

    if sim_c2.button("Simulate: invoice.payment_received"):
        _dispatch_event(
            EventEnvelope(
                event_id=f"evt_pay_{uuid.uuid4().hex[:6]}",
                event_type="invoice.payment_received",
                occurred_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                source="mockoon",
                aggregate_type="invoice",
                aggregate_id="INV-007",
                data={"amount_paise": 7_000_000, "method": "bank_transfer"},
            )
        )

    if sim_c3.button("Process Pending Events"):
        counts_res = process_pending_events(db_path, config)
        st.info(
            f"Processed: {counts_res['processed']}, Retried: {counts_res['retried']}, Failed: {counts_res['failed']}"
        )

    events_list = list_inbox_events(db_path, limit=30)
    if events_list:
        st.dataframe(pd.DataFrame(events_list), use_container_width=True, hide_index=True)
    else:
        st.info("No webhook events received yet. Trigger a simulation above or start Mockoon CLI.")

    st.divider()
    with st.expander("Optional Fallback: CSV Import & Dataset Completeness", expanded=False):
        conn = get_connection(db_path)
        try:
            counts = {
                tbl: int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
                for tbl in IMPORT_ORDER
            }
            missing_rates = conn.execute(
                "SELECT member_id, member_name, role FROM team_cost_rates WHERE hourly_cost_paise IS NULL"
            ).fetchall()
        finally:
            conn.close()

        ds_cols = st.columns(len(IMPORT_ORDER))
        for idx, tbl in enumerate(IMPORT_ORDER):
            ds_cols[idx].metric(tbl, counts[tbl])

        if missing_rates:
            st.warning(
                "Missing hourly cost rates detected for: "
                + ", ".join(f"{r['member_id']} ({r['member_name']})" for r in missing_rates)
            )
        else:
            st.success("All team members have hourly cost rates populated.")

        dataset_choice = st.selectbox("Select target dataset", IMPORT_ORDER)
        uploaded = st.file_uploader(
            f"Upload {dataset_choice}.csv", type=["csv"], key="csv_uploader"
        )

        if uploaded is not None:
            raw_bytes = uploaded.getvalue()
            validation, _ = validate_csv_bytes(db_path, dataset_choice, uploaded.name, raw_bytes)

            st.write(
                f"**File:** `{uploaded.name}` | **SHA-256:** `{validation.content_hash[:16]}...` | "
                f"**Rows:** {validation.total_rows} | **Valid:** {validation.valid_rows_count} | "
                f"**Invalid:** {len(validation.invalid_rows)}"
            )

            if validation.already_imported_same_hash:
                st.info("This exact file (matching SHA-256) was already imported. Re-importing will skip duplicates.")

            if validation.missing_columns:
                st.error(f"Missing required columns: {', '.join(validation.missing_columns)}")

            if validation.invalid_rows:
                st.error("Invalid rows detected (import will be rejected until fixed):")
                st.dataframe(
                    pd.DataFrame([e.model_dump() for e in validation.invalid_rows]),
                    use_container_width=True,
                    hide_index=True,
                )

            if validation.preview_rows:
                st.write("Preview (first 10 rows):")
                st.dataframe(pd.DataFrame(validation.preview_rows), use_container_width=True, hide_index=True)

            if st.button("Import Validated CSV", type="primary"):
                result = import_csv_bytes(db_path, dataset_choice, uploaded.name, raw_bytes)
                if result.status == "success":
                    st.success(result.message)
                    detect_and_persist_findings(db_path, config)
                elif result.status == "duplicate_skipped":
                    st.info(result.message)
                else:
                    st.error(result.message)

        st.subheader("Import History")
        history = get_execution_history(db_path)
        if history["import_runs"]:
            st.dataframe(pd.DataFrame(history["import_runs"]), use_container_width=True, hide_index=True)
        else:
            st.info("No imports recorded yet.")


elif page == "Business Analyst":
    st.title("Weekly Business Analyst")

    if config.openai_api_key:
        st.warning(
            "Security Notice: An external OpenAI-compatible API key is configured. "
            "Clicking 'Generate weekly review' will send aggregated metrics and finding summaries "
            "to the configured model endpoint."
        )
    else:
        st.info(
            "Running in **Deterministic Fallback Mode** (no external LLM API key configured). "
            "All findings, evidence references, and recommendations are generated locally."
        )

    if st.button("Generate weekly review", type="primary"):
        with st.spinner("Running bounded WeeklyBusinessAnalyst (max 5 read-only tools)..."):
            run_id, generated_report, err = run_weekly_analysis(db_path, config)
        if err:
            st.warning(err)
        st.success(f"Analysis run `{run_id}` completed in `{generated_report.mode}` mode.")

    latest_meta, latest_report = get_latest_analysis_run(db_path)
    persisted_findings = {f.finding_id: f for f in load_persisted_findings(db_path)}

    if latest_report is None or latest_meta is None:
        st.info("No weekly review generated yet. Click **Generate weekly review** above.")
    else:
        st.caption(
            f"Run ID: `{latest_meta['run_id']}` | Mode: `{latest_report.mode}` | "
            f"Tool Calls: `{latest_meta['tool_call_count']}/{config.max_analyst_tool_calls}` | "
            f"Generated: {_format_local_ts(latest_meta['created_at'])}"
        )

        st.subheader("Executive Summary")
        st.write(latest_report.executive_summary)

        if latest_report.overall_recommendations:
            st.subheader("Priority Recommendations")
            for rec in latest_report.overall_recommendations:
                st.write(f"- {rec}")

        if latest_report.missing_information:
            with st.expander("Missing Information & Data Gaps", expanded=True):
                for gap in latest_report.missing_information:
                    st.write(f"- {gap}")

        st.subheader(f"Investigated Findings ({len(latest_report.findings)})")
        for idx, finding_exp in enumerate(latest_report.findings):
            f_meta = persisted_findings.get(finding_exp.finding_id)
            title = (
                f"[{f_meta.severity.upper()}] {finding_exp.finding_id} — {f_meta.summary}"
                if f_meta
                else finding_exp.finding_id
            )
            with st.expander(title, expanded=(idx < 2)):
                st.write(f"**Confidence / Evidence Status:** `{finding_exp.confidence_status}`")

                c1, c2 = st.columns(2)
                with c1:
                    st.markdown("**Verified Facts**")
                    for fact in finding_exp.verified_facts:
                        st.write(f"- {fact}")
                    st.markdown("**Calculated Metrics**")
                    for metric in finding_exp.calculated_metrics:
                        st.write(f"- {metric}")
                with c2:
                    st.markdown("**Possible Interpretations**")
                    for interp in finding_exp.possible_interpretations:
                        st.write(f"- {interp}")
                    st.markdown("**Recommendation**")
                    st.write(finding_exp.recommendation)

                if finding_exp.missing_information:
                    st.warning("Missing info: " + "; ".join(finding_exp.missing_information))

                st.markdown("**Supporting Evidence References**")
                ev_rows = [
                    {
                        "Table": ref.table,
                        "Record ID": ref.record_id,
                        "Detail": ref.detail,
                        "Verified in DB": "Yes" if ref.verified else "UNVERIFIED",
                    }
                    for ref in finding_exp.evidence_refs
                ]
                if ev_rows:
                    st.dataframe(pd.DataFrame(ev_rows), use_container_width=True, hide_index=True)

                # Human feedback controls
                st.markdown("**Review & Feedback**")
                note_key = f"note_{finding_exp.finding_id}"
                note = st.text_input(
                    "Optional correction or context note",
                    key=note_key,
                    placeholder="Add context or correction...",
                )
                fb_c1, fb_c2, fb_c3 = st.columns(3)
                if fb_c1.button("Correct", key=f"fb_ok_{finding_exp.finding_id}"):
                    fb_id, case_id = submit_feedback(
                        db_path, finding_exp.finding_id, "correct", note, latest_meta["run_id"]
                    )
                    st.success(f"Saved feedback {fb_id} & evaluation case {case_id}.")
                if fb_c2.button("Incorrect", key=f"fb_no_{finding_exp.finding_id}"):
                    fb_id, case_id = submit_feedback(
                        db_path, finding_exp.finding_id, "incorrect", note, latest_meta["run_id"]
                    )
                    st.success(f"Saved feedback {fb_id} & evaluation case {case_id}.")
                if fb_c3.button("Missing context", key=f"fb_ctx_{finding_exp.finding_id}"):
                    fb_id, case_id = submit_feedback(
                        db_path, finding_exp.finding_id, "missing_context", note, latest_meta["run_id"]
                    )
                    st.success(f"Saved feedback {fb_id} & evaluation case {case_id}.")


elif page == "Feedback and Runs":
    st.title("Feedback, Evaluation Cases & Execution History")

    history = get_execution_history(db_path)

    st.subheader("Application Health")
    conn = get_connection(db_path)
    try:
        fk_on = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        wal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()

    h1, h2, h3, h4 = st.columns(4)
    h1.metric("SQLite Foreign Keys", "ON" if fk_on == 1 else "OFF")
    h2.metric("SQLite Journal Mode", str(wal_mode).upper())
    h3.metric("Analysis Runs", len(history["analysis_runs"]))
    h4.metric("Evaluation Cases", len(history["evaluation_cases"]))

    st.subheader("Evaluation Cases & Export")
    jsonl_data = export_evaluation_cases_jsonl(db_path)
    st.download_button(
        label="Export Evaluation Cases (JSONL)",
        data=jsonl_data,
        file_name="agencyops_evaluation_cases.jsonl",
        mime="application/jsonl",
        disabled=len(history["evaluation_cases"]) == 0,
    )
    if history["evaluation_cases"]:
        st.dataframe(
            pd.DataFrame(history["evaluation_cases"]), use_container_width=True, hide_index=True
        )
    else:
        st.info("No evaluation cases saved yet. Mark findings on the Business Analyst page.")

    st.subheader("Human Feedback Log")
    if history["feedback"]:
        st.dataframe(pd.DataFrame(history["feedback"]), use_container_width=True, hide_index=True)
    else:
        st.info("No human feedback recorded yet.")

    st.subheader("Analysis Executions")
    if history["analysis_runs"]:
        st.dataframe(
            pd.DataFrame(history["analysis_runs"]), use_container_width=True, hide_index=True
        )
    else:
        st.info("No analysis runs recorded yet.")

    st.subheader("Read-Only Tool Call History")
    if history["tool_calls"]:
        st.dataframe(pd.DataFrame(history["tool_calls"]), use_container_width=True, hide_index=True)
    else:
        st.info("No tool calls recorded yet.")
