#!/usr/bin/env python3
"""rad-data - local prototype of the web app described in the migration plan.

Run:   streamlit run app.py
Pages: Home (nine anonymised tiles), My data (own exams only), Admin (whole group, real IDs; admins only).
Config: rad_data.json (paths, thresholds, who is member/admin). Demo data: python make_demo_db.py
Builds on the examaudit pieces: localdb.py (schema, date cleaning, quality checks) and examcalc.py (lookup matching).
"""
from __future__ import annotations

import io
from datetime import datetime, timedelta
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

import access
import examcalc as ec
import localdb as ldb
import re
import report_store
import pilot_export
import pilot_session
import historical_stage
import site_coverage
import tiles

st.set_page_config(page_title="rad-data", layout="wide")
try:
    cfg = access.load_config()
except (ValueError, TypeError, AttributeError, OSError):
    st.error("Rad-Data configuration is invalid. Contact the Rad-Data operator.")
    st.stop()
PRODUCTION = cfg["environment"] == "production"
PILOT = cfg.get("pilot_export") is not None
if cfg.get("demo"):
    st.warning("DEMO: every exam, reader and accession number here is fabricated. Never upload real data to this app.", icon=":material/science:")
user = access.resolve_user(cfg)
# Never carry a prior pilot session into a different account or non-pilot mode.
if PILOT:
    context = pilot_session.context_key(cfg, user)
    if st.session_state.get("_pilot_context") != context:
        st.session_state.pop("_pilot_state", None)
        st.session_state["_pilot_context"] = context
else:
    st.session_state.pop("_pilot_state", None)
    st.session_state.pop("_pilot_context", None)
if user.role == "none":
    st.title("rad-data")
    st.error("Your sign-in is not linked to a radiologist ID or an admin role, so no data is shown. Please contact an admin.")
    st.stop()
st.sidebar.caption(f"Signed in ({user.role})" if PRODUCTION else f"Signed in as **{user.login}** ({user.role})")
access.audit_once(cfg, user, "sign-in")
if PILOT and cfg.get("historical_staging"):
    try:
        with historical_stage.closing(historical_stage.connect_sqlite(cfg["database"], readonly=True)) as db:
            cfg["_pilot_rows"] = historical_stage.active_rows(db)
            if user.is_admin:
                cfg["_stage_history"] = historical_stage.history(db)
                cfg["_stage_preview"] = historical_stage.preview(db, cfg["_pilot_rows"].attrs["stage_release"])
        st.sidebar.caption("Active source: promoted synthetic staging release.")
    except (historical_stage.StageError, OSError, ValueError, historical_stage.sqlite3.Error):
        st.error("No readable promoted historical staging release. Validate and promote using the staging CLI.")
        st.stop()
elif PILOT:
    state = st.session_state.setdefault("_pilot_state", {})
    if access.synthetic_upload_allowed(user, cfg):
        with st.sidebar.expander("Synthetic CSV import"):
            st.caption("Fabricated data only. Preview before activating; changes affect only this admin browser session.")
            upload = st.file_uploader("Synthetic CSV", type=["csv"], key="pilot_csv_upload")
            token = upload.file_id if upload is not None else None
            if state.get("preview_token") != token:
                state.pop("preview", None)
                state["preview_token"] = token
            if upload is not None and st.button("Validate CSV"):
                try:
                    state["preview"] = access.read_synthetic_upload(user, cfg, upload.getvalue())
                except pilot_session.ERRORS as exc:
                    state.pop("preview", None)
                    st.error(str(exc) if isinstance(exc, pilot_export.PilotValidationError)
                             else "CSV validation failed.")
            if "preview" in state:
                preview = state["preview"]
                info = preview.attrs["import_diagnostics"]
                st.caption(f"{info['input_rows']:,} input rows · {len(preview):,} eligible · {info['excluded_rows']:,} withheld")
                st.dataframe(pilot_export.capabilities(preview), hide_index=True)
                if st.button("Use validated CSV"):
                    state["uploaded_rows"] = state.pop("preview")
                    access.audit(cfg, user, "pilot-synthetic-upload", "validated CSV activated in session")
            if "uploaded_rows" in state and st.button("Restore configured source"):
                state.pop("uploaded_rows")
                access.audit(cfg, user, "pilot-synthetic-upload", "configured source restored")
    else:
        state.pop("uploaded_rows", None)
        state.pop("preview", None)
    if "uploaded_rows" in state:
        cfg["_pilot_rows"] = state["uploaded_rows"]
        st.sidebar.info("Active source: validated synthetic CSV (session only).")
    else:
        rows, warning = pilot_session.refresh(state, cfg)
        if warning:
            st.sidebar.warning(warning + (" Showing the last validated source in this session." if rows is not None else ""))
        if rows is None:
            st.error("No validated pilot dataset is available.")
            st.stop()
        cfg["_pilot_rows"] = rows
        st.sidebar.caption("Active source: configured local file.")
if PRODUCTION:
    with access.reporting_db() as db:
        release = report_store.metadata(db)
    if release is None:
        st.info("Reporting is waiting for its first validated snapshot.")
        st.stop()
    cfg["release_id"] = release.release_id
    st.sidebar.caption(f"Data through {release.window_end:%Y-%m-%d}")
    st.sidebar.caption(f"Latest snapshot {release.window_start:%Y-%m-%d} to {release.window_end:%Y-%m-%d}")
    st.sidebar.caption(f"Last successful refresh {release.refreshed_at}")
    if release.first_report and release.last_report:
        st.sidebar.caption(f"Reports available {release.first_report:%Y-%m-%d} to {release.last_report:%Y-%m-%d}")
BASIS = "ReportDate"   # every date range and trend uses the sign (report) date; study date appears only in "produced"
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


# ---------------------------------------------------------------- helpers
@st.cache_resource(show_spinner=False)
def _reference(path: str, stamp: float, wu_header: str | None):
    return ec.Reference(ec.read_reference(path, Path(path).suffix.lower(), wu_header=wu_header))


def reference():
    p = Path(cfg["reference"]) if cfg.get("reference") else None
    if p and p.is_file():
        try:
            return _reference(str(p), p.stat().st_mtime, cfg.get("reference_wu_header"))
        except (ValueError, OSError):
            if PRODUCTION:
                st.warning("The approved WU reference is unavailable.")
                return None
            raise
    return None


def pick_range(days: pd.Series, key: str):
    """Date range ending at the newest exam in the database (the data is complete through the last month end)."""
    d = days.dropna().dt.date
    if d.empty:
        st.info("No dated exams in this database.")
        st.stop()
    lo, hi = d.min(), d.max()
    qp = st.query_params.get("days")
    default = int(qp) if qp and qp.isdigit() else int(cfg["default_days"])
    presets = sorted({*map(int, cfg["range_presets"]), default})
    labels = [*(f"Last {n} days" for n in presets), "All data", "Custom"]
    st.sidebar.caption("Dates are sign (report) dates.")
    choice = st.sidebar.selectbox("Date range", labels, index=labels.index(f"Last {default} days"), key=f"preset_{key}")
    if choice == "All data":
        return lo, hi
    if choice == "Custom":
        rng = st.sidebar.date_input("Dates", (lo, hi), min_value=lo, max_value=hi, key=f"dates_{key}")
        if len(rng) != 2:
            st.info("Pick an end date.")
            st.stop()
        return rng
    return max(lo, hi - timedelta(days=int(choice.split()[1]) - 1)), hi


def csv_button(label: str, df: pd.DataFrame, name: str, detail: str):
    download(label, lambda: ldb.csv_safe(df).to_csv(index=False).encode("utf-8-sig"),
             f"{name}.csv", "text/csv", detail)


def download(label, build, filename, mime, detail):
    if PRODUCTION:
        if not cfg.get("summary_exports_enabled"):
            return
        if not st.button(f"Prepare {filename}", key=f"prepare_{filename}"):
            return
        try:
            current_cfg = access.load_config()
        except (ValueError, TypeError, AttributeError, OSError):
            st.error("Export access is no longer available.")
            return
        current = access.production_identity(current_cfg, st.user.to_dict())
        if current != user or not current_cfg.get("summary_exports_enabled"):
            st.error("Export access is no longer available.")
            return
        with access.reporting_db() as db:
            active = report_store.metadata(db)
        if active is None or active.release_id != cfg["release_id"]:
            st.info("The reporting snapshot changed. Refresh and prepare the export again.")
            return
        payload = build()
        access.audit(current_cfg, current, "export-issued", detail)
        st.download_button(label, payload, filename, mime, key=f"dl_{filename}")
    else:
        st.download_button(label, build(), filename, mime, key=f"dl_{filename}",
                           on_click=access.audit, args=(cfg, user, "export", detail))


def show_lookup(res: tiles.Result, name: str):
    """Interactive reference lookup: word search on the exam name plus filters on the other columns."""
    t = res.frames["Reference"]
    text = st.text_input("Search exam name", key=f"lk_text_{name}", placeholder="e.g. ct knee, mr brain -research (words in any order, - leaves a word out)")
    cats = [c for c in t.columns if c not in ("Exam", "WU", "Reads in range") and t[c].dtype in (object, "string") and 1 < t[c].nunique() <= 60]
    chosen = {}
    with st.expander("Filters", expanded=True):
        cols = st.columns(min(4, max(1, len(cats) + 1)))
        for i, c in enumerate(cats):
            chosen[c] = cols[i % len(cols)].multiselect(c, sorted(t[c].dropna().unique()), key=f"lk_{c}_{name}")
        lo, hi = float(t["WU"].min()), float(t["WU"].max())
        wu = cols[len(cats) % len(cols)].slider("WU range", lo, hi, (lo, hi), step=0.01, key=f"lk_wu_{name}") if hi > lo else (lo, hi)
        only_read = "Reads in range" in t and st.checkbox("Only exams read in the chosen dates", key=f"lk_read_{name}")
    x = tiles.filter_lookup(t, text, chosen, None if wu == (lo, hi) else wu)
    if only_read:
        x = x[x["Reads in range"].isna() | (x["Reads in range"] > 0)]
    k = st.columns(4)
    k[0].metric("Exams found", f"{len(x):,}")
    k[1].metric("Lowest WU", f"{x['WU'].min():.2f}" if x["WU"].notna().any() else "-")
    k[2].metric("Median WU", f"{x['WU'].median():.2f}" if x["WU"].notna().any() else "-")
    k[3].metric("Highest WU", f"{x['WU'].max():.2f}" if x["WU"].notna().any() else "-")
    if x.empty:
        st.info("No exams match. Loosen the search or a filter.")
    else:
        st.dataframe(x, hide_index=True, width="stretch", height=380,
                     column_config={"WU": st.column_config.NumberColumn(format="%.2f"),
                                    "Reads in range": st.column_config.NumberColumn(help="Group reads in the chosen dates; blank when fewer than the minimum cell size")})
        p = x.dropna(subset=["WU"])
        if len(p) > 1:
            st.caption("Work units of the exams found, by modality (hover for the exam name)")
            if len(p) > 1500:
                p = p.sample(1500, random_state=0)
                st.caption("Showing a random 1,500 of the exams found.")
            ch = (alt.Chart(p).mark_circle(size=55, opacity=0.5)
                  .transform_calculate(jitter="sqrt(-2*log(random()))*cos(2*PI*random())")
                  .encode(x=alt.X("WU:Q", title="WU"), y=alt.Y("Modality:N", title=None),
                          yOffset=alt.YOffset("jitter:Q", scale=alt.Scale(domain=[-4, 4])),
                          tooltip=["Exam", "WU", "Modality", "Body part", "Contrast"]))
            st.altair_chart(ch.properties(height=max(120, 36 * p["Modality"].nunique())), width="stretch")
        csv_button("Download these exams (.csv)", x, f"{name}_exams", f"tile:{name}")
    if res.note:
        st.caption(res.note)


def show_result(res: tiles.Result, name: str):
    if res.kind == "blocked":
        st.info(res.note)
        return
    if res.kind == "lookup":
        show_lookup(res, name)
        return
    if res.kind == "trend":
        totals = res.frames["Totals by modality"]
        weekly = {k: v for k, v in res.frames.items() if k != "Totals by modality"}
        pick = st.selectbox("Modality", list(weekly), key=f"trend_{name}")
        st.caption(f"Weekly work units, {pick}: produced (study date) against read (sign date)")
        st.line_chart(weekly[pick])
        csv_button("Download this series (.csv)", weekly[pick].reset_index(), f"{name}_weekly_{pick.split()[0].lower()}", f"tile:{name}")
        st.caption("Totals by modality")
        st.dataframe(totals, hide_index=True, width="stretch")
        csv_button("Download totals (.csv)", totals, f"{name}_totals", f"tile:{name}")
        if res.note:
            st.caption(res.note)
        return
    for title, f in res.frames.items():
        st.caption(title)
        if res.kind == "line":
            st.line_chart(f)
        elif res.kind == "bars":
            a, b = st.columns([2, 1])
            a.bar_chart(f[["WorkUnits"]])
            b.dataframe(f.round(1), width="stretch")
        elif res.kind == "heatmap":
            st.altair_chart(alt.Chart(f).mark_rect().encode(
                x=alt.X("Hour:O"), y=alt.Y("Weekday:O", sort=DAYS), color=alt.Color("Exams:Q", scale=alt.Scale(scheme="blues")),
                tooltip=["Weekday", "Hour", "Exams"]), width="stretch")
        else:
            st.dataframe(f, hide_index=True, width="stretch")
        csv_button(f"Download '{title}' (.csv)", f.reset_index() if f.index.name else f, f"{name}_{re.sub(r'[^a-z0-9]+', '_', title.lower()).strip('_')[:40]}", f"tile:{name}")
    if res.note:
        st.caption(res.note)


# ---------------------------------------------------------------- page: home
def _close_tile():
    st.query_params.pop("tile", None)


def pilot_summary(d, *, group=False):
    basis = d.attrs.get("reporting_basis", "latest_final_status")
    if basis == "latest_final_status":
        st.caption("Latest-final-status pilot; original final version and source-window completeness are not established.")
    else:
        st.caption("Completed-exam reporting by original report date; acquisition and checkout are not PACS availability. "
                   "Source-window completeness is not established.")
    if group:
        if d["Radiologist"].nunique() < cfg["min_readers"]:
            st.info("Not enough readers for group reporting.")
            return
        g = pilot_export.monthly(d)
        # Both cell size and distinct-reader thresholds apply to each displayed cell.
        counts = d.groupby(["Month", "Modality"], dropna=False)["Radiologist"].nunique().rename("Readers").reset_index()
        g = g.merge(counts, on=["Month", "Modality"], how="left")
        g = g[(g["Exams"] >= cfg["min_cell"]) & (g["Readers"] >= cfg["min_readers"])]
        st.dataframe(g.drop(columns="Readers").round(2), hide_index=True)
        return
    cols = st.columns(4)
    cols[0].metric("Exam rows", f"{len(d):,}")
    for slot, field, label in [(cols[1], "WorkUnits", "Recorded WU"), (cols[2], "WorkRVU", "Recorded wRVU")]:
        total = d[field].sum(min_count=1)
        slot.metric(label, "Unavailable" if pd.isna(total) else f"{total:,.1f}")
        slot.caption(f"{d[field].notna().sum():,} of {len(d):,} rows valued")
    cols[3].metric("Days with finalized exams", d["Day"].nunique())
    st.dataframe(pilot_export.monthly(d).round(2), hide_index=True)
    st.caption("Daily completed-exam productivity (selected reporting basis)")
    st.dataframe(pilot_export.monthly(d, ("Day",)).round(2), hide_index=True)


def home():
    st.title("rad-data")
    if PRODUCTION:
        if cfg.get("group_summary_enabled"):
            summary = access.group_summary(user, cfg)
            st.subheader("Group work units by report month and modality")
            if summary.empty:
                st.info("No report cells meet the group disclosure thresholds.")
            else:
                st.dataframe(summary, hide_index=True, width="stretch")
        else:
            st.info("Use My data to view your exam productivity.")
        return
    if PILOT:
        d = ldb.with_basis(access.group_rows(cfg), BASIS)
        start, end = pick_range(d["Day"], "pilot_home")
        st.subheader("SHIPMG pilot · monthly productivity")
        pilot_summary(tiles.in_range(d, start, end), group=True)
        return
    st.caption(f"Group views, anonymised: readers are never named, any view that compares readers needs at least "
               f"{cfg['min_readers']} of them, and any cell with fewer than {cfg['min_cell']} exams is hidden.")
    d = ldb.with_basis(access.group_rows(cfg), BASIS)
    start, end = pick_range(d["Day"], "home")
    d = tiles.in_range(d, start, end)
    sel = st.query_params.get("tile")
    ndays = (end - start).days + 1
    for row in (tiles.TILES[i:i + 3] for i in range(0, len(tiles.TILES), 3)):
        for col, t in zip(st.columns(3), row):
            with col.container(border=True):
                st.markdown(f"**{t.title}**")
                st.caption(t.question.format(days=ndays))
                if st.button("Open", key=f"open_{t.id}", width="stretch", type="primary" if sel == t.id else "secondary"):
                    st.query_params["tile"] = t.id
                    st.rerun()
    tile = next((t for t in tiles.TILES if t.id == sel), None)
    if tile:
        st.divider()
        a, b = st.columns([6, 1])
        a.subheader(tile.title)
        b.button("Close", on_click=_close_tile, width="stretch")
        st.caption(f"{start:%Y-%m-%d} to {end:%Y-%m-%d} ({ndays} days), {len(d):,} exams")
        if d.empty:
            st.info("No exams in this range.")
        else:
            show_result(tile.compute(d, cfg, reference()), tile.id)


def approved_reference():
    st.title("Exam reference")
    ref = reference()
    if ref is None:
        st.info("An approved WU reference is unavailable.")
        return
    result = tiles.lookup_table(pd.DataFrame({"ExamDescription": []}), cfg, ref)
    columns = ["Exam", "WU", "Modality", "Body part", "Contrast", "Log"]
    table = result.frames["Reference"]
    table = table[[c for c in columns if c in table]]
    show_lookup(tiles.Result("lookup", {"Reference": table}), "approved_reference")


# ---------------------------------------------------------------- page: my data
def _summary_workbook(sheets: dict) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        for name, df in sheets.items():
            ldb.csv_safe(df).to_excel(w, sheet_name=name[:31], index=False)
    return buf.getvalue()


def _week_and_mix(d: pd.DataFrame) -> pd.DataFrame:
    """My work units per week (chart) and my modality mix (table), side by side. Returns the mix table."""
    left, right = st.columns(2)
    left.caption("My work units per week")
    left.line_chart(d.set_index("Day").resample("W-SUN")["WorkUnits"].sum())
    mod = (d.groupby("Modality").agg(Exams=("WorkUnits", "size"), WorkUnits=("WorkUnits", "sum"), Hours=("JobMins", lambda s: s.sum() / 60))
           .sort_values("WorkUnits", ascending=False))
    mod["Share of WU %"] = (100 * mod["WorkUnits"] / mod["WorkUnits"].sum()).round(1)
    right.caption("My modality mix")
    right.dataframe(mod.round(1), width="stretch")
    return mod


def my_data():
    st.title("My data")
    mode = st.segmented_control("Layout", ["Minimalist", "Verbose"], default="Verbose", key="my_layout",
                                help="Minimalist: headline numbers, weekly work units and modality mix. Verbose: everything.") or "Verbose"
    if not user.reader:
        st.info("Your account is not linked to a radiologist ID, so there is no personal data to show.")
        st.stop()
    own = access.own_rows(user, cfg)
    if own.empty:
        st.info("No exams were found for your ID in this database.")
        st.stop()
    all_own = ldb.with_basis(own, BASIS)
    start, end = pick_range(all_own["Day"], "mine")
    d = tiles.in_range(all_own, start, end)
    if d.empty:
        st.info("No exams in this range.")
        st.stop()
    if PILOT:
        pilot_summary(d)
        st.subheader("Signing by weekday and hour (Pacific)")
        pilot_signing(d)
        if d["JobMins"].notna().any():
            st.caption(f"Recorded reading duration available for {d['JobMins'].notna().sum():,} of {len(d):,} exams.")
            st.dataframe(pilot_export.intervals(d, ("Modality",)).round(2), hide_index=True)
        return
    st.caption(f"Only your own exams ({user.reader}), {start:%Y-%m-%d} to {end:%Y-%m-%d}. Patient identifiers are never shown.")
    m = st.columns(5)
    m[0].metric("Exams", f"{len(d):,}")
    m[1].metric("Work units", f"{d['WorkUnits'].sum():,.1f}")
    m[2].metric("Work RVU", f"{d['WorkRVU'].sum():,.1f}")
    m[3].metric("Read time (hrs)", f"{d['JobMins'].sum() / 60:,.1f}")
    m[4].metric("Days worked", f"{d['Day'].nunique():,}")
    if mode == "Minimalist":
        _week_and_mix(d)
        return

    st.subheader("My last 3 months")
    recent = tiles.last_months(all_own)
    st.caption(f"Compared with my own history, not the group: {recent['Day'].min():%Y-%m-%d} to {recent['Day'].max():%Y-%m-%d}, "
               f"{len(recent):,} exams. This section ignores the date range in the sidebar.")
    h1, h2 = st.columns([4, 1])
    n_top = h2.selectbox("Show", [5, 10, 20, 30], index=1, key="top_n", format_func=lambda v: f"Top {v}")
    h1.markdown(f"**Top {n_top} exams I read**")
    st.dataframe(tiles.top_exams(recent, n_top), hide_index=True, width="stretch")

    mod = _week_and_mix(d)

    st.subheader("My exams needing attention")
    fix = d[d["WorkUnits"].isna()][["Day", "Modality", "Facility", "CPT", "ExamDescription"]].assign(Problem="WU missing")
    fix["Day"] = fix["Day"].dt.date
    if fix.empty:
        st.success("None of your exams in this range is missing a work-unit value.")
    else:
        st.caption("Exams with no work-unit value; worth reporting so the source can be corrected.")
        st.dataframe(fix, hide_index=True, width="stretch")

    monthly = d.groupby("Month").agg(Exams=("WorkUnits", "size"), WorkUnits=("WorkUnits", "sum"), WorkRVU=("WorkRVU", "sum"),
                                     Hours=("JobMins", lambda s: s.sum() / 60)).round(2).reset_index()
    download("Download my summary (.xlsx)", lambda: _summary_workbook({"Summary": pd.DataFrame(
        [("Reader", user.reader), ("From", f"{start}"), ("To", f"{end}"), ("Exams", len(d)), ("Work units", round(d["WorkUnits"].sum(), 2)),
         ("Work RVU", round(d["WorkRVU"].sum(), 2)), ("Read time (hrs)", round(d["JobMins"].sum() / 60, 2))],
        columns=["Item", "Value"]), "By month": monthly, "By modality": mod.reset_index(), "Needs attention": fix}),
        "my_summary.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "my-summary")


# ---------------------------------------------------------------- page: admin
def pilot_signing(d):
    basis = d.attrs.get("reporting_basis", "latest_final_status")
    label = "Latest Royal finalization" if basis == "latest_final_status" else "Verified original signing"
    n = int(d["SigningPacific"].notna().sum())
    st.caption(f"{label} · {n:,} of {len(d):,} selected exams have exact signing-hour evidence. "
               "Date-only records remain in daily productivity.")
    if not n:
        st.info("Signing-hour analytics unavailable: precise, compatible signing timestamps were not supplied.")
        return
    st.dataframe(pilot_export.signing_hours(d).round(2), hide_index=True)


def pilot_site_coverage(d, start, end):
    st.subheader("KM / NC scheduled group coverage")
    st.caption("Read-only group-level QGenda evidence. This is planned date/modality context, "
               "not attendance, shift overlap, reassignment, or coverage completeness.")
    snapshot, warning = access.coverage_snapshot(user, cfg)
    if warning:
        st.info(warning + " Exam productivity and export eligibility are unchanged.")
        return
    plan = site_coverage.selected_plan(snapshot, start, end)
    st.caption(f"Mapping {site_coverage.VERSION} · Pacific calendar dates · "
               f"{len(snapshot.rows):,} observed site-days in the loaded snapshot · "
               f"{snapshot.duplicate_rows:,} exact duplicates collapsed.")
    if len(snapshot.rows):
        frame = snapshot.frame()
        st.caption(f"Observed snapshot dates: {frame['CoverageDate'].min()} to {frame['CoverageDate'].max()}. "
                   "Missing dates are unknown; the source-label hash is not a file-content hash.")
    if plan.empty:
        st.info("No site-day evidence in the selected report-date range. This does not establish no scheduled coverage.")
    else:
        st.dataframe(site_coverage.plan_summary(plan), hide_index=True)
        st.dataframe(site_coverage.plan_days(plan), hide_index=True)
    st.subheader("SHIPMG exam context")
    st.caption("The validated exam cohort remains SHIPMG. Original report date is used for historical/legacy completed "
               "records; latest-final mode requires explicit Final and a compatible Pacific finalization date. "
               "KM scope is unknown; NC is CT/radiography only. Inferred plans always remain review-only. "
               "WU values are recorded productivity, not assigned workload or coverage credit.")
    summary = site_coverage.exam_summary(d, plan)
    if summary.empty:
        st.info("No comparable exam cohort is available in the selected range.")
    else:
        st.dataframe(summary.round(2).rename(columns={"Rows with WU": "Rows with recorded WU"}), hide_index=True)


def pilot_admin(d, all_rows, start, end):
    st.subheader("SHIPMG reconciled export")
    info = all_rows.attrs.get("import_diagnostics", {})
    if info.get("excluded_rows"):
        st.warning(f"{info['excluded_rows']:,} of {info['input_rows']:,} input rows withheld from analytics "
                   "because required completion evidence was contradictory or missing. See Data readiness.")
    views = ["Productivity", "Assignment vs read", "Signing hours", "Data readiness", "WU vs wRVU",
             "Acquisition vs reporting", "Turnaround", "Addendum audit", "Site coverage"]
    if cfg.get("historical_staging"):
        views.append("Release history")
    view = st.radio("View", views,
                    horizontal=True, key="pilot_admin_view")
    access.audit_once(cfg, user, "view", "admin:pilot:" + view)
    if view == "Site coverage":
        pilot_site_coverage(d, start, end)
        return
    if view == "Release history":
        st.caption("Read-only staging releases; promotion and rollback require explicit operator CLI actions.")
        st.dataframe(pd.DataFrame(cfg["_stage_history"]), hide_index=True)
        preview = cfg["_stage_preview"]
        st.subheader("Active release — imported window reconciliation")
        st.caption("Source rows and candidate rows use the same declared original report window. Independent source coverage must be verified.")
        st.dataframe(pd.DataFrame(preview["source_window"]), hide_index=True)
        st.dataframe(pd.DataFrame(preview["candidate_window"]), hide_index=True)
        st.subheader("All active release months")
        st.dataframe(pd.DataFrame(preview["release_months"]), hide_index=True)
        return
    if d.empty and view not in ("Data readiness", "Acquisition vs reporting"):
        st.info("No exam rows in the selected date range.")
        return
    if view == "Productivity":
        pilot_summary(d)
        st.dataframe(pilot_export.monthly(d, ("Radiologist", "Facility", "Modality")).round(2), hide_index=True)
    elif view == "Assignment vs read":
        valid = d.dropna(subset=["AssignedTo", "Radiologist"])
        st.caption(f"{len(valid):,} of {len(d):,} exam rows have comparable assignment evidence. "
                   "Different signers do not establish formal reassignment.")
        if valid.empty:
            st.info("Assignment analytics unavailable: no assignments meet the configured evidence rules.")
            return
        st.metric("Different signing reader (%)", f"{100 * valid['AssignedTo'].ne(valid['Radiologist']).mean():.1f}%")
        st.dataframe(pilot_export.assignment_matrix(d).round(2), hide_index=True)
        st.caption("Reader flows from comparable evidence only; net WU is unavailable when a cross-covered row lacks WU.")
        st.dataframe(pilot_export.assignment_flow(d).round(2), hide_index=True)
    elif view == "Signing hours":
        pilot_signing(d)
    elif view == "Data readiness":
        st.caption("Selected-date capabilities. Presence is not independent proof of source completeness.")
        st.dataframe(pilot_export.capabilities(d), hide_index=True)
        st.dataframe(pilot_export.readiness(d), hide_index=True)
        if d["SourceCoverage"].notna().any():
            st.dataframe(pilot_export.coverage(d), hide_index=True)
        else:
            st.info("Source coverage unavailable: no source coverage evidence was supplied.")
        st.subheader("Import-wide schema and evidence")
        st.caption("Missing columns, blank values, invalid/conflicting evidence and excluded rows refer to the last promoted import, not the cumulative release or selected date range." if cfg.get("historical_staging") else "Missing columns, blank values, invalid/conflicting evidence and excluded rows refer to the full import, not the selected date range.")
        st.dataframe(pilot_export.field_diagnostics(all_rows), hide_index=True)
        issues = pilot_export.import_issues(all_rows)
        if not issues.empty:
            st.dataframe(issues, hide_index=True)
        for field in ("assignment_match_status", "CPTStatus", "WorkRVUStatus", "WorkRVURelease",
                      "ReportState", "OriginalFinalVerified", "StudyDateMatchStatus", "StudyDateSource"):
            if d[field].notna().any():
                st.caption(field)
                st.dataframe(d[field].value_counts(dropna=False).rename("Rows").reset_index(), hide_index=True)
    elif view == "WU vs wRVU":
        st.caption("Paired recorded values only, separate by release. Mapping validity must be checked in source.")
        n = int((d["WorkUnits"].notna() & d["WorkRVU"].gt(0)).sum())
        st.caption(f"{n:,} of {len(d):,} exams have paired WU and positive wRVU.")
        if not n:
            st.info("WU/wRVU comparison unavailable: no paired recorded values.")
            return
        st.dataframe(pilot_export.dictionary_comparison(d).round(3), hide_index=True)
    elif view == "Acquisition vs reporting":
        n = int(all_rows["StudyDay"].notna().sum())
        st.caption(f"Acquisition date present on {n:,} of {len(all_rows):,} imported completed exams; "
                   "both dates are filtered independently. This is not the full acquisition queue or unread backlog.")
        if not n:
            st.info("Acquisition comparison unavailable: no compatible imaging completion dates.")
            return
        st.line_chart(pilot_export.throughput(all_rows, start, end))
    elif view == "Turnaround":
        st.caption("Calendar days, checkout-to-original-signing proxy and recorded reading duration are distinct. "
                   "No PACS-availability TAT or reading duration is inferred from checkout.")
        for label, field in (("Calendar-day turnaround", "TurnaroundDays"),
                             ("Checkout-to-signing proxy", "ReportTurnaroundMins"),
                             ("Recorded reading duration", "JobMins")):
            n = int(d[field].notna().sum())
            st.caption(f"{label}: {n:,} of {len(d):,} eligible" if n else f"{label}: unavailable (no eligible evidence)")
        result = pilot_export.intervals(d)
        if result.empty:
            st.info("Turnaround analytics unavailable: no compatible timing evidence.")
            return
        st.dataframe(result.round(2), hide_index=True)
    else:
        st.caption("One exam per row. Latest Royal state is not original signing; inferred counts are "
                   "snapshot-local observations, not additional exam volume or measures of interpretive quality.")
        for title, table in zip(("Latest report state", "Addendum evidence", "Inferred counts (known only)",
                                 "Reconciliation status"), pilot_export.addendum_audit(d)):
            st.subheader(title)
            if table.empty:
                st.info("Unavailable: no eligible evidence.")
            else:
                st.dataframe(table, hide_index=True)
        st.caption(f"Inferred count known for {d['InferredAddendumCount'].notna().sum():,} of {len(d):,} exams. Unknown is not zero.")


def admin():
    st.title("Admin")
    if not user.is_admin:
        st.error("Admin access is required.")
        st.stop()
    access.audit_once(cfg, user, "view", "admin")
    df = access.all_rows(user, cfg)
    if st.sidebar.checkbox("Anonymise readers (R01, R02...)", value=False,
                           help="For screen-sharing. Off by default because admins need real IDs."):
        m = access.alias_map(df)
        df = df.assign(Radiologist=df["Radiologist"].map(m), AssignedTo=df["AssignedTo"].map(m))
    d = ldb.with_basis(df, BASIS)
    start, end = pick_range(d["Day"], "admin")
    d = tiles.in_range(d, start, end)
    if PILOT:
        pilot_admin(d, df, start, end)
        return
    views = ["Readers", "Assignment vs read", "Group trend", "Data coverage", "Data quality", "Export"]
    if PRODUCTION:
        views.insert(-1, "Reconciliation")
        if cfg.get("reference"):
            views.insert(-1, "Lookup check")
    view = st.radio("View", views, horizontal=True, label_visibility="collapsed")
    access.audit_once(cfg, user, "view", f"admin:{view}")
    if not PRODUCTION:
        st.caption("Whole group, real reader IDs. AccessionNumber is replaced by a one-way hash and never shown. Page views and exports are logged.")
    if d.empty and view != "Data coverage":
        st.info("No exams in this range.")
        return

    if view == "Readers":
        g = d.groupby("Radiologist").agg(Exams=("WorkUnits", "size"), WU=("WorkUnits", "sum"), RVU=("WorkRVU", "sum"),
                                         Days=("Day", "nunique"), Hours=("JobMins", lambda s: s.sum() / 60))
        g["Weekend exam %"] = (100 * d.assign(w=d["Day"].dt.dayofweek >= 5).groupby("Radiologist")["w"].mean()).round(1)
        g = g.round(2).sort_values("WU", ascending=False).reset_index()
        st.dataframe(g, hide_index=True, width="stretch")
        csv_button("Download readers (.csv)", g, "admin_readers", "admin:readers")
    elif view == "Assignment vs read":
        st.caption("Exams signed in this range, by who read them and who Merge PACS assigned them to. Admin only: it names the people involved.")
        if d["AssignedTo"].notna().sum() == 0:
            st.info("This database has no AssignedTo values.")
            return
        k = d.dropna(subset=["Radiologist", "AssignedTo"]).assign(
            _same=lambda x: x["Radiologist"].str.lower().str.strip() == x["AssignedTo"].str.lower().str.strip())
        read = k.groupby("Radiologist").agg(Read=("WorkUnits", "size"), ReadWU=("WorkUnits", "sum"), Own=("_same", "sum"))
        took = k[~k["_same"]].groupby("Radiologist").agg(PickedUp=("WorkUnits", "size"), PickedUpWU=("WorkUnits", "sum"))
        gave = k[~k["_same"]].groupby("AssignedTo").agg(AssignedAway=("WorkUnits", "size"), AssignedAwayWU=("WorkUnits", "sum"))
        g = read.join(took, how="left").join(gave, how="outer").fillna(0)
        g.index.name = "Reader"
        g["Own assignment %"] = (100 * g["Own"] / g["Read"].where(g["Read"] > 0)).round(1)
        g = g.rename(columns={"Read": "Exams read", "ReadWU": "WU read", "PickedUp": "Picked up (exams)", "PickedUpWU": "Picked up (WU)",
                              "AssignedAway": "Assigned to them, read by others (exams)",
                              "AssignedAwayWU": "Assigned to them, read by others (WU)"}).drop(columns="Own")
        g = g.round(1).sort_values("Exams read", ascending=False).reset_index()
        st.dataframe(g, hide_index=True, width="stretch")
        csv_button("Download assignment vs read (.csv)", g, "admin_assignment", "admin:assignment")
        st.caption("Picked up = they read an exam assigned to someone else. Assigned to them, read by others = the exam went to a different reader.")
    elif view == "Group trend":
        a, b = st.columns(2)
        a.caption("Daily work units")
        a.line_chart(d.groupby("Day")["WorkUnits"].sum())
        b.caption("Work units by modality")
        b.bar_chart(d.groupby("Modality")["WorkUnits"].sum())
        mo = d.groupby("Month").agg(Exams=("WorkUnits", "size"), WU=("WorkUnits", "sum"), RVU=("WorkRVU", "sum"),
                                    Readers=("Radiologist", "nunique")).round(1).reset_index()
        st.dataframe(mo, hide_index=True, width="stretch")
    elif view == "Data coverage":
        st.dataframe(ldb.month_flags(df, BASIS), hide_index=True, width="stretch")
        cv = ldb.coverage(df, BASIS)
        gaps = cv[cv["Flag"]]
        st.caption(f"{len(gaps)} weekday(s) with no exams signed between the first and last sign date.")
        if len(gaps):
            st.dataframe(gaps[["Day", "Exams"]], hide_index=True)
    elif view == "Data quality":
        q = ldb.quality(df)
        if PRODUCTION:
            q.pop("Same accession + CPT + radiologist (may be legitimate)")
            q["Recorded read time over two hours"] = df[df["JobMins"] > 120]
        st.dataframe(pd.DataFrame({"Check": list(q), "Rows": [len(v) for v in q.values()]}), hide_index=True, width="stretch")
        pick = st.selectbox("Show rows for", [k for k, v in q.items() if len(v)] or ["(none)"])
        if pick in q:
            cols = [c for c in (*ldb.COLUMNS, "AssignedTo", "StudySource") if c != "AccessionNumber"]
            st.dataframe(q[pick][cols].head(200), hide_index=True)
    elif view == "Reconciliation":
        g = report_store.reconciliation(d)
        st.dataframe(g, hide_index=True, width="stretch")
        csv_button("Download reconciliation (.csv)", g, "admin_reconciliation", "admin:reconciliation")
    elif view == "Lookup check":
        show_result(tiles.lookup_check(d, cfg, reference()), "admin_lookup")
    else:
        by = d.groupby(["Month", "Radiologist"]).agg(Exams=("WorkUnits", "size"), WU=("WorkUnits", "sum"), RVU=("WorkRVU", "sum")).round(2).reset_index()
        st.subheader("Aggregates")
        csv_button("Download reader by month (.csv)", by, "admin_reader_month", "admin:aggregates")
        st.subheader("Row-level exams")
        if PRODUCTION:
            st.info("Row-level downloads are disabled for the production pilot.")
            return
        st.caption("No AccessionNumber. A reason is required and is written to the audit log.")
        why = st.text_input("Reason for the row-level export (at least 10 characters)")
        if len(why.strip()) < 10:
            st.info("Enter a reason to enable the row-level download.")
        else:
            cols = [c for c in ldb.COLUMNS if c != "AccessionNumber"]
            csv_button("Download exams (.csv)", d[cols], "admin_exams", f"admin:rows:{why.strip()}")


pages = [st.Page(home, title="Home", icon=":material/home:", default=True),
         st.Page(my_data, title="My data", icon=":material/person:", url_path="my-data")]
if PRODUCTION and cfg.get("reference"):
    pages.append(st.Page(approved_reference, title="Exam reference", url_path="exam-reference"))
if user.is_admin:
    pages.append(st.Page(admin, title="Admin", icon=":material/admin_panel_settings:", url_path="admin"))
st.navigation(pages).run()
