"""Read-only local SHIPMG export adapter. Optional enrichment never gates unrelated analytics."""
from __future__ import annotations

from contextlib import closing
import csv
import io
from pathlib import Path
import sqlite3
import pandas as pd
import localdb as ldb

TABLE = "shipmg_pilot_export(table)"
BASE = tuple(c for c in ldb.COLUMNS if c not in ("StudyDateTime", "JobTimeSecs", "JobTimeMins"))
# Retain previous fixture/export contract; the actual projection is capability-aware.
FIELDS = (*BASE, "FinalizedAtUTC", "FinalizedAtPacific", "RadiologistGroup", "ReportState",
          "assigned_radiologist", "signing_radiologist", "assignment_match_status", "SourceCoverage",
          "CPTStatus", "WorkRVURelease", "WorkRVUStatus")
HISTORICAL = ("StudyDateTime", "JobTimeSecs", "JobTimeMins", "OriginalReportDate",
              "OriginalSignedDateTime", "OriginalSigningRadiologist", "OriginalFinalVerified",
              "OriginalFinalEvidence", "LatestReportStatus", "LatestFinalizedDateTime",
              "AssignedReadOccurrenceCount", "InferredAddendumCount", "HasAddendum",
              "AddendumReconciliationStatus", "AddendumEvidenceStatus", "ImagingCompletedDateTime",
              "StudyDateMatchStatus", "StudyDateSource", "TurnaroundDays", "ReportTurnaroundMins",
              "ReportTurnaroundHrs", "ExportBasis", "ReportVersionStatus")
ALL_FIELDS = tuple(dict.fromkeys((*FIELDS, *HISTORICAL)))
CORE = ("AccessionNumber", "Radiologist")
ALIASES = {
    "assigned_radiologist": ("AssignedRadiologist",),
    "signing_radiologist": ("SigningRadiologist",),
    "assignment_match_status": ("AssignmentMatchStatus",),
    "ExportBasis": ("export_basis",), "ReportVersionStatus": ("report_version_status",),
}
ADMIN_ONLY = ("assignment_match_status", "SourceCoverage", "CPTStatus", "WorkRVURelease",
              "WorkRVUStatus", "ReportState", "AssignmentComparable", "OriginalReportDate",
              "OriginalSignedDateTime", "OriginalFinalVerified", "OriginalFinalEvidence",
              "LatestReportStatus", "LatestFinalizedDateTime", "AssignedReadOccurrenceCount",
              "InferredAddendumCount", "HasAddendum", "AddendumReconciliationStatus",
              "AddendumEvidenceStatus", "ImagingCompletedDateTime", "StudyDateMatchStatus",
              "StudyDateSource", "ExportBasis", "ReportVersionStatus", "FinalizedAtUTC",
              "FinalizedAtPacific", "OriginalSigningUTC")
GROUPS = {"rmg", "shipmg", "shipmg radiology"}
MODES = {"latest_final_status": "confirmed_single_issuer_latest_final",
         "historical_completed": "confirmed_single_issuer_historical_completed",
         "legacy_completed": "confirmed_single_issuer_legacy_completed"}
PACIFIC = "America/Los_Angeles"


class PilotValidationError(ValueError):
    """Operator-facing validation failure; messages contain no source values."""


def _statuses(policy, key, *, required=False):
    values = policy.get(key, [])
    if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise PilotValidationError("Invalid pilot status policy.")
    if required and not values:
        raise PilotValidationError("Pilot final-state policy must be confirmed.")
    return {v.strip().casefold() for v in values}


def _instant(s, *, utc_only=False):
    # Require explicit offset and true time precision. Never infer midnight or TZ.
    t = ldb.clean_nulls(s)
    if not t.notna().any():
        return pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns, UTC]")
    suffix = r"(?:Z|\+00:00|\+0000)" if utc_only else r"(?:Z|[+-]\d{2}:?\d{2})"
    valid = t.str.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?" + suffix, na=False)
    return pd.to_datetime(t.where(valid), utc=True, format="mixed", errors="coerce")


def _calendar(s):
    t = ldb.clean_nulls(s)
    if not t.notna().any():
        return pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")
    raw = t.where(t.str.fullmatch(r"\d{4}-\d{2}-\d{2}", na=False))
    return pd.to_datetime(raw, format="%Y-%m-%d", errors="coerce")


def _pacific(instant):
    return instant.dt.tz_convert(PACIFIC).dt.tz_localize(None)


def _identity(s):
    return ldb.clean_nulls(s).str.casefold()


def _number(s, *, integer=False):
    n = pd.to_numeric(s, errors="coerce")
    valid = n.notna() & n.ge(0) & n.lt(float("inf"))
    if integer:
        valid &= n.mod(1).eq(0)
    return n.where(valid)


def _project(raw):
    """Resolve only known headers; conflicting aliases become unknown, never guessed."""
    cols = {}
    schema = {}
    conflicts = {}
    for field in ALL_FIELDS:
        names = [n for n in (field, *ALIASES.get(field, ())) if n in raw]
        schema[field] = {"Present": bool(names), "Missing": 0, "Invalid/conflicting": 0}
        if not names:
            cols[field] = pd.Series(pd.NA, index=raw.index, dtype="string")
            continue
        value = ldb.clean_nulls(raw[names[0]])
        conflict = pd.Series(False, index=raw.index)
        for name in names[1:]:
            other = ldb.clean_nulls(raw[name])
            conflict |= value.notna() & other.notna() & value.ne(other).fillna(False)
            value = value.fillna(other)
        cols[field] = value.mask(conflict)
        if conflict.any():
            conflicts[field] = conflict
        schema[field]["Missing"] = int(value.isna().sum())
        schema[field]["Invalid/conflicting"] = int(conflict.sum())
    return pd.DataFrame(cols, index=raw.index), schema, conflicts


def normalize(raw: pd.DataFrame, policy: dict) -> pd.DataFrame:
    """Explicit cohort/identity policy; reject structural ambiguity, gate dependent metrics."""
    if not isinstance(policy, dict):
        raise PilotValidationError("Pilot policy is invalid.")
    mode = policy.get("reporting_basis", "latest_final_status")
    if mode not in MODES or policy.get(MODES[mode]) is not True:
        raise PilotValidationError("Pilot requires confirmed issuer and selected completed-exam grain.")
    if policy.get("confirmed_radiologist_is_signer") is not True:
        raise PilotValidationError("Pilot signing attribution has not been confirmed.")
    if raw.empty or set(CORE) - set(raw.columns):
        raise PilotValidationError("Pilot export has no rows or is missing core identity columns.")
    history = mode != "latest_final_status"
    confirmed_date = policy.get("confirmed_report_date_is_original") is True
    final = _statuses(policy, "final_states", required=not history)
    comparable = _statuses(policy, "comparable_assignment_statuses")
    d, schema, alias_conflicts = _project(raw)
    issues = {}
    excluded = pd.Series(False, index=d.index)

    def mark(name, mask):
        mask = mask.fillna(False)
        issues[name] = int(mask.sum())
        return mask

    def invalid_field(field, mask):
        schema[field]["Invalid/conflicting"] += int(mask.fillna(False).sum())

    def number(field, integer=False):
        n = _number(d[field], integer=integer)
        invalid_field(field, d[field].notna() & n.isna())
        return n

    accession = ldb.clean_nulls(d["AccessionNumber"])
    if accession.isna().any() or accession.duplicated().any():
        raise PilotValidationError("Pilot has blank or repeated exam identifiers.")
    d["AccessionNumber"] = accession
    reader = _identity(d["Radiologist"])
    if reader.isna().any():
        raise PilotValidationError("Pilot has missing signing attribution.")
    d["Radiologist"] = reader
    group = _identity(d["RadiologistGroup"])
    if (group.notna() & ~group.isin(GROUPS)).any():
        raise PilotValidationError("Pilot contains non-SHIPMG group values.")
    if group.isna().any() and policy.get("confirmed_shipmg_scope") is not True:
        raise PilotValidationError("Missing group evidence requires confirmed SHIPMG export scope.")

    # Latest Royal state is separate from the original signing event.
    status = _identity(d["LatestReportStatus"])
    state = _identity(d["ReportState"])
    status_conflict = mark("Latest state conflicts with ReportState", status.notna() & state.notna() & status.ne(state))
    status = status.fillna(state).mask(status_conflict)
    # Preserve the recognised latest Final/Addendum facts only; other values
    # remain unknown rather than being loosely classified.
    d["LatestReportStatus"] = status.map({"final": "Final", "addendum": "Addendum"}).astype("string")
    if history:
        # Explicit contrary evidence is not accepted as export-ready, but missing optional
        # lifecycle columns are permitted by the operator's completed-cohort attestation.
        bad_state = status.notna() & ~status.isin({"final", "addendum"})
        excluded |= mark("Explicit noncompleted or conflicting latest state", bad_state | status_conflict)
        if mode == "historical_completed":
            basis = _identity(d["ExportBasis"])
            excluded |= mark("Export basis is not Historical Completed",
                             (basis.notna() & ~basis.str.startswith("historical completed", na=False))
                             | alias_conflicts.get("ExportBasis", False))
    else:
        bad = status.notna() & (~status.isin(final) | status.eq("addendum"))
        # Existing latest-final status contract remains fail closed for explicit contradiction.
        if (bad | status_conflict).any():
            raise PilotValidationError("Pilot contains unapproved report states.")

    latest_utc = _instant(d["FinalizedAtUTC"], utc_only=True)
    supplied_pac = d["FinalizedAtPacific"]
    latest_wall = _pacific(latest_utc)
    pac_exact = _instant(supplied_pac)
    pac_wall = ldb.parse_dt(supplied_pac).where(ldb.has_time(supplied_pac))
    explicit_offset = supplied_pac.str.contains(r"(?:Z|[+-]\d{2}:?\d{2})$", na=False)
    bad_utc = d["FinalizedAtUTC"].notna() & latest_utc.isna()
    bad_pac = supplied_pac.notna() & (pac_wall.isna() |
        (explicit_offset & (pac_exact.isna() | pac_wall.ne(_pacific(pac_exact)))))
    disagree = latest_utc.notna() & supplied_pac.notna() & (
        pac_wall.ne(latest_wall) | (explicit_offset & pac_exact.ne(latest_utc)))
    latest_alt = _instant(d["LatestFinalizedDateTime"])
    alt_bad = d["LatestFinalizedDateTime"].notna() & latest_alt.isna()
    latest = latest_utc.fillna(pac_exact).fillna(latest_alt)
    alt_conflict = latest_alt.notna() & latest.notna() & latest_alt.ne(latest)
    invalid_latest = mark("Latest timestamp missing precision, invalid or contradictory",
                          bad_utc | bad_pac | disagree | alt_bad | alt_conflict)
    invalid_field("FinalizedAtUTC", bad_utc)
    invalid_field("FinalizedAtPacific", bad_pac | disagree)
    invalid_field("LatestFinalizedDateTime", alt_bad | alt_conflict)
    latest = latest.mask(invalid_latest)
    d["FinalizedAtUTC"] = latest
    d["FinalizedAtPacific"] = _pacific(latest)
    # Do not manufacture a signing timestamp from a date-only record.
    report_date = _calendar(d["ReportDate"])
    original = _calendar(d["OriginalReportDate"])
    invalid_field("ReportDate", d["ReportDate"].notna() & report_date.isna())
    invalid_field("OriginalReportDate", d["OriginalReportDate"].notna() & original.isna())
    verified = _identity(d["OriginalFinalVerified"])
    if history:
        contradicted = verified.eq("no").fillna(False)
        invalid_field("OriginalFinalVerified", verified.notna() & ~verified.isin({"yes", "no", "unknown"}))
        excluded |= mark("Original final explicitly unverified", contradicted)
        original_reader = _identity(d["OriginalSigningRadiologist"])
        excluded |= mark("Original signer differs from canonical reader",
                         original_reader.notna() & original_reader.ne(reader))
        date_conflict = original.notna() & report_date.notna() & original.ne(report_date)
        excluded |= mark("Original report date conflicts with ReportDate", date_conflict)
        # A populated original date without corroboration can be used only under the
        # operator's explicit ReportDate semantics, not as independently verified evidence.
        date = original.where(verified.eq("yes").fillna(False))
        if confirmed_date:
            date = date.fillna(report_date)
        excluded |= mark("No usable original report date", date.isna())
        excluded |= mark("Original date follows latest Royal finalization",
                         date.notna() & latest.notna() & date.gt(_pacific(latest).dt.normalize()))
        instant = _instant(d["OriginalSignedDateTime"])
        bad_sign = d["OriginalSignedDateTime"].notna() & (
            instant.isna() | _pacific(instant).dt.normalize().ne(date)
            | (latest.notna() & instant.gt(latest)))
        invalid_field("OriginalSignedDateTime", bad_sign)
        instant = instant.mask(mark("Original signing timestamp invalid or conflicts", bad_sign))
        # Verification flag is optional, but without affirmative evidence an exact
        # original timestamp is not established.
        instant = instant.where(verified.eq("yes").fillna(False))
        d["OriginalFinalVerified"] = verified.map({"yes": "Yes", "no": "No"}).fillna("Unknown")
    else:
        # Keep old strict latest timestamp behavior unless a separately confirmed
        # original ReportDate lets daily analytics continue on date-only evidence.
        if not confirmed_date and latest.isna().any():
            raise PilotValidationError("Pilot contains invalid or inconsistent finalization timestamps.")
        date = _pacific(latest).dt.normalize()
        if confirmed_date:
            date = date.fillna(report_date)
        excluded |= mark("No usable report date", date.isna())
        instant = latest
        d["OriginalFinalVerified"] = "Unknown"
    d["ReportDate"] = date.dt.strftime("%Y-%m-%d")
    d["ReportYearMonth"] = date.dt.strftime("%Y-%m")
    d["SigningPacific"] = _pacific(instant)
    d["OriginalSigningUTC"] = instant if history else pd.NaT

    # Original acquisition and job-time fields: only explicit historical/legacy
    # completed source contract; older latest-final pilot semantics remain unchanged.
    study_time = _instant(d["StudyDateTime"])
    study = _calendar(d["StudyDateTime"]).fillna(_pacific(study_time).dt.normalize())
    checkout = _instant(d["ImagingCompletedDateTime"])
    study_status = _identity(d["StudyDateMatchStatus"])
    study_conflict = study_status.isin({"conflict", "unresolved source evidence"})
    bad_study = d["StudyDateTime"].notna() & study.isna()
    checkout_day = _pacific(checkout).dt.normalize().fillna(_calendar(d["ImagingCompletedDateTime"]))
    bad_checkout = d["ImagingCompletedDateTime"].notna() & checkout_day.isna()
    study_conflict |= bad_study | bad_checkout | (study.notna() & checkout_day.notna() & study.ne(checkout_day))
    invalid_field("StudyDateTime", bad_study)
    invalid_field("ImagingCompletedDateTime", bad_checkout)
    mark("Study/checkout conflicts", study_conflict)
    acquisition_allowed = history and (mode == "historical_completed" or policy.get("confirmed_study_date_is_acquisition") is True)
    if acquisition_allowed:
        # Prefer upstream acquisition date. If absent, the documented checkout field
        # can supply its Pacific calendar day; never resolve contradictory evidence.
        proxy = study.isna() & d["StudyDateTime"].isna() & checkout_day.notna() & ~study_conflict
        study = study.fillna(checkout_day.where(proxy)).mask(study_conflict)
        d["StudyDateSource"] = d["StudyDateSource"].mask(proxy, "Royal checkout calendar date proxy (derived)")
        d["StudyDateTime"] = study.dt.strftime("%Y-%m-%d")
    else:
        study = pd.Series(pd.NaT, index=d.index, dtype="datetime64[ns]")
        d["StudyDateTime"] = pd.NA
    days = (date - study).dt.days
    mark("Original report precedes acquisition date", days.lt(0))
    days = days.where(days.ge(0))
    supplied_days = number("TurnaroundDays", integer=True)
    mark("Precomputed calendar days disagree", supplied_days.notna() & days.notna() & supplied_days.ne(days))
    # Derived calendar days always take precedence; no substitution from raw report observations.
    d["TurnaroundDays"] = days
    elapsed = (instant - checkout).dt.total_seconds().div(60) if history else pd.Series(float("nan"), index=d.index)
    chronological = checkout.notna() & instant.notna() & elapsed.ge(0)
    minutes = elapsed.where(chronological & study.notna() & ~study_conflict & study.eq(_pacific(checkout).dt.normalize()))
    supplied_mins = number("ReportTurnaroundMins")
    supplied_hrs = number("ReportTurnaroundHrs") * 60
    precomputed_conflict = supplied_mins.notna() & supplied_hrs.notna() & supplied_mins.sub(supplied_hrs).abs().gt(.031)
    supplied = supplied_mins.fillna(supplied_hrs)
    precomputed_conflict |= minutes.notna() & supplied.notna() & minutes.sub(supplied).abs().gt(.031)
    mark("Precomputed checkout interval disagrees", precomputed_conflict)
    if acquisition_allowed and policy.get("confirmed_precomputed_turnaround") is True:
        # Attested validated export can supply the proxy when exact timestamps are
        # omitted, but never override contradictory or negative event evidence.
        allow = ~study_conflict & ~precomputed_conflict & ~bad_sign & ~(checkout.notna() & instant.notna() & ~chronological)
        minutes = minutes.fillna(supplied.where(allow))
    d["ReportTurnaroundMins"] = minutes.mask(precomputed_conflict)
    d["ReportTurnaroundHrs"] = d["ReportTurnaroundMins"] / 60
    for field in ("WorkUnits", "WorkRVU", "JobTimeSecs", "JobTimeMins"):
        d[field] = number(field)

    # Occurrence counts come from the reconciled release, not from counting input rows.
    count = number("InferredAddendumCount", integer=True)
    occurrence = number("AssignedReadOccurrenceCount", integer=True)
    occurrence = occurrence.where(occurrence.ge(1))
    evidence = _identity(d["AddendumEvidenceStatus"])
    count_conflict = count.notna() & occurrence.notna() & count.ne(occurrence - 1)
    count_conflict |= evidence.notna() & ~evidence.eq("latest successful assigned-read snapshot")
    mark("Addendum count invalid or insufficient evidence", count_conflict & (count.notna() | occurrence.notna()))
    count = count.mask(count_conflict)
    occurrence = occurrence.mask(count_conflict)
    flag = _identity(d["HasAddendum"])
    has = pd.Series("Unknown", index=d.index, dtype="string")
    has = has.mask((status.eq("final") & count.eq(0)).fillna(False), "No observed")
    has = has.mask((status.eq("addendum") | count.gt(0) | flag.eq("yes")).fillna(False), "Yes")
    d["HasAddendum"], d["InferredAddendumCount"], d["AssignedReadOccurrenceCount"] = has, count, occurrence
    signer = _identity(d["signing_radiologist"])
    assignee = _identity(d["assigned_radiologist"])
    usable = _identity(d["assignment_match_status"]).isin(comparable) & signer.eq(reader).fillna(False) & assignee.notna()
    d["AssignedTo"] = assignee.where(usable)
    d["AssignmentComparable"] = usable
    d = d.drop(columns=["signing_radiologist", "assigned_radiologist", "RadiologistGroup", "OriginalSigningRadiologist"])
    d = ldb.normalize(d.loc[~excluded].copy(), fallback=False)
    if acquisition_allowed:
        d["StudySource"] = d["StudySource"].where(d["Study"].isna(), d["StudyDateSource"].fillna("Acquisition date; source provenance unavailable"))
    d["Obs"] = pd.NaT
    d["ObservationDateTime"] = pd.NA
    d["PilotExport"] = True
    if d.empty:
        raise PilotValidationError("No eligible completed rows remain after core evidence checks.")
    d.attrs["reporting_basis"] = mode
    d.attrs["import_diagnostics"] = {"input_rows": len(raw), "excluded_rows": int(excluded.sum()),
                                    "fields": schema, "issues": issues}
    return d


def _allowed_fields():
    return set(ALL_FIELDS) | {a for aa in ALIASES.values() for a in aa}


def read_csv(stream, policy: dict) -> pd.DataFrame:
    """Strict UTF-8 CSV; retain text identifiers and only known fields, then normalize."""
    try:
        reader = csv.reader(stream, strict=True)
        header = next(reader, [])
        if not header or any(not h.strip() for h in header) or len(set(header)) != len(header):
            raise PilotValidationError("CSV header is blank or contains duplicate columns.")
        if set(CORE) - set(header):
            raise PilotValidationError("Pilot schema is missing core identity columns.")
        selected = [(i, h) for i, h in enumerate(header) if h in _allowed_fields()]
        records = []
        for row in reader:
            if len(row) != len(header):
                raise PilotValidationError("CSV contains a row with an unexpected field count.")
            records.append([row[i] for i, _ in selected])
    except (UnicodeError, csv.Error):
        raise PilotValidationError("CSV must be well-formed UTF-8 text.") from None
    return normalize(pd.DataFrame(records, columns=[h for _, h in selected]), policy)


def load_csv_bytes(data: bytes, policy: dict) -> pd.DataFrame:
    with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8-sig", newline="") as stream:
        return read_csv(stream, policy)


def load(path: str, policy: dict) -> pd.DataFrame:
    """Read CSV or SQLite through the same reviewed projection and release policy."""
    if Path(path).suffix.lower() == ".csv":
        with Path(path).open(encoding="utf-8-sig", newline="") as stream:
            return read_csv(stream, policy)
    return _load_sqlite(path, policy)


def _load_sqlite(path: str, policy: dict) -> pd.DataFrame:
    """Read the known allowlist only, with one schema inspection and no raw identity extras."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as con:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        table = policy.get("table") or (TABLE if TABLE in tables else next(iter(tables)) if len(tables) == 1 else None)
        if table not in tables:
            raise PilotValidationError("Choose an unambiguous pilot export table.")
        quoted = '"' + table.replace('"', '""') + '"'
        names = {r[1] for r in con.execute(f'PRAGMA table_info({quoted})')}
        if set(CORE) - names:
            raise PilotValidationError("Pilot schema is missing core identity columns.")
        allowed = _allowed_fields()
        cols = ", ".join('"' + c.replace('"','""') + '"' for c in sorted(names & allowed))
        return normalize(pd.read_sql_query(f'SELECT {cols} FROM {quoted}', con), policy)


def readiness(d):
    checks = {"Exam rows": len(d), "WU present": d["WorkUnits"].notna().sum(),
              "wRVU present": d["WorkRVU"].notna().sum(), "Comparable assignment": d["AssignmentComparable"].sum(),
              "Valid finalization": d["FinalizedAtUTC"].notna().sum(),
              "CPT present": d["CPT"].notna().sum()}
    return pd.DataFrame({"Check": list(checks), "Rows": list(checks.values())})


def capabilities(d):
    """Selected-cohort denominators; unknown/absent differs from observed zero."""
    def nonnull(field):
        return d[field].notna() if field in d else pd.Series(False, index=d.index)
    masks = {
        "Exam volume and daily productivity": nonnull("ReportDay"),
        "WU": nonnull("WorkUnits"),
        "wRVU": nonnull("WorkRVU"),
        "Facility analytics": nonnull("Facility"),
        "Modality analytics": nonnull("Modality"),
        "Assignment vs signing": nonnull("AssignedTo"),
        "Signing hour (selected reporting basis)": nonnull("SigningPacific"),
        "Acquisition date": nonnull("StudyDay"),
        "Calendar-day turnaround": nonnull("TurnaroundDays"),
        "Checkout-to-signing proxy": nonnull("ReportTurnaroundMins"),
        "Recorded active reading duration": nonnull("JobMins"),
    }
    if "OriginalFinalVerified" in d:
        masks["Original final verification"] = d["OriginalFinalVerified"].eq("Yes").fillna(False)
    if "LatestReportStatus" in d:
        masks["Latest report state"] = nonnull("LatestReportStatus")
    if "HasAddendum" in d:
        masks["Observed addendum evidence"] = d["HasAddendum"].isin(["Yes", "No observed"])
    if "InferredAddendumCount" in d:
        masks["Inferred addendum count"] = nonnull("InferredAddendumCount")
    rows = []
    for label, mask in masks.items():
        n = int(mask.sum())
        rows.append({"Capability": label, "Status": "Unavailable" if n == 0 else
                     "Available" if n == len(d) else "Partial", "Eligible rows": n, "Selected rows": len(d)})
    return pd.DataFrame(rows)


def field_diagnostics(d):
    """Import-wide, aggregate only. Do not expose raw values or file paths."""
    info = d.attrs.get("import_diagnostics", {})
    rows = []
    for field, values in info.get("fields", {}).items():
        rows.append({"Field": field, "Column": "Present" if values["Present"] else "Absent",
                     "Null/blank": values["Missing"] if values["Present"] else None,
                     "Invalid/conflicting": values["Invalid/conflicting"] if values["Present"] else None})
    return pd.DataFrame(rows)


def import_issues(d):
    info = d.attrs.get("import_diagnostics", {})
    return pd.DataFrame([{"Issue": k, "Rows": v} for k, v in info.get("issues", {}).items() if v])


def coverage(d):
    return (d.groupby(["ReportYearMonth", "SourceCoverage"], dropna=False)
            .agg(Exams=("WorkUnits", "size"), WU_present=("WorkUnits", "count"), RVU_present=("WorkRVU", "count"))
            .reset_index())


def assignment_matrix(d):
    x = d.dropna(subset=["AssignedTo", "Radiologist"])
    return (x.groupby(["AssignedTo", "Radiologist"])
            .agg(Exams=("WorkUnits", "size"), WU=("WorkUnits", lambda s: s.sum(min_count=1)),
                 wRVU=("WorkRVU", lambda s: s.sum(min_count=1))).reset_index())


def signing_hours(d):
    t = d.dropna(subset=["SigningPacific"]).copy()
    t = t.assign(Weekday=t["SigningPacific"].dt.day_name(), Hour=t["SigningPacific"].dt.hour)
    return (t.groupby(["Weekday", "Hour"])
            .agg(Exams=("WorkUnits", "size"), WU=("WorkUnits", lambda s: s.sum(min_count=1)),
                 wRVU=("WorkRVU", lambda s: s.sum(min_count=1))).reset_index())


def dictionary_comparison(d):
    """Compare only paired recorded values; preserve releases independently."""
    x = d[d["WorkUnits"].notna() & d["WorkRVU"].gt(0)]
    out = (x.groupby(["CPT", "Modality", "ExamDescription", "WorkRVURelease"], dropna=False)
           .agg(Exams=("WorkUnits", "size"), WU=("WorkUnits", "sum"), wRVU=("WorkRVU", "sum"))
           .reset_index())
    out["WU / wRVU"] = out["WU"] / out["wRVU"]
    return out


def monthly(d, group=("Month", "Modality")):
    return (d.groupby(list(group), dropna=False)
            .agg(Exams=("WorkUnits", "size"), WU=("WorkUnits", lambda s: s.sum(min_count=1)),
                 wRVU=("WorkRVU", lambda s: s.sum(min_count=1)), WU_present=("WorkUnits", "count"),
                 RVU_present=("WorkRVU", "count")).reset_index())


def assignment_flow(d):
    """Comparably assigned rows only; rate denominator is all comparable assignments to reader."""
    k = d.dropna(subset=["AssignedTo", "Radiologist"])
    cross = k[k["AssignedTo"].ne(k["Radiologist"])]
    result = []
    for reader in sorted(set(k["AssignedTo"]) | set(k["Radiologist"])):
        assigned = k[k["AssignedTo"].eq(reader)]
        signed = k[k["Radiologist"].eq(reader)]
        own = assigned["Radiologist"].eq(reader).sum()
        picked = cross[cross["Radiologist"].eq(reader)]
        given = cross[cross["AssignedTo"].eq(reader)]
        # A zero is valid only when there were no cross-covered rows in that direction.
        def complete_wu(x):
            return x["WorkUnits"].sum() if x["WorkUnits"].notna().all() else None
        pickup_wu, away_wu = complete_wu(picked), complete_wu(given)
        result.append({"Reader": reader, "Assigned": len(assigned), "Signed": len(signed),
                       "Own assignment %": 100 * own / len(assigned) if len(assigned) else None,
                       "Pickup exams": len(picked), "Assigned-away exams": len(given),
                       "Pickup WU": pickup_wu, "Assigned-away WU": away_wu,
                       "Net cross-coverage WU": pickup_wu - away_wu if pickup_wu is not None and away_wu is not None else None})
    return pd.DataFrame(result)



def throughput(d, start, end):
    """Independent dates inside the requested interval, limited to completed cohort."""
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    dates = pd.date_range(start, end, freq="D")
    acquired = d[d["StudyDay"].between(start, end)].groupby("StudyDay").size()
    signed = d[d["ReportDay"].between(start, end)].groupby("ReportDay").size()
    out = pd.DataFrame({"Imaging completed": acquired.reindex(dates, fill_value=0),
                        "Original reports finalized": signed.reindex(dates, fill_value=0)})
    out.index.name = "Date"
    # Zero is not a statement of operational source completeness; UI labels cohort.
    return out


def intervals(d, group=("Modality", "Facility")):
    """Each interval has its own denominator; no mixed units or null-as-zero."""
    rows = []
    for metric, label in (("TurnaroundDays", "Calendar-day turnaround (days)"),
                          ("ReportTurnaroundMins", "Checkout-to-signing proxy (min)"),
                          ("JobMins", "Recorded reading duration (min)")):
        if d[metric].notna().sum() == 0:
            continue
        g = d.groupby(list(group), dropna=False)[metric]
        summary = g.agg(Eligible="count", Exams="size", Median="median",
                        P90=lambda x: x.quantile(.9)).reset_index()
        summary.insert(0, "Metric", label)
        rows.append(summary)
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def addendum_audit(d):
    """One completed exam per row; status and inferred count are separate evidence."""
    states = (d["LatestReportStatus"].fillna("Unknown").value_counts().rename_axis("Latest state")
              .rename("Exams").reset_index())
    flags = d["HasAddendum"].value_counts(dropna=False).rename_axis("Evidence").rename("Exams").reset_index()
    counts = (d["InferredAddendumCount"].dropna().value_counts().sort_index()
              .rename_axis("Inferred count").rename("Exams").reset_index())
    audit = d["AddendumReconciliationStatus"].fillna("Unknown").value_counts().rename_axis("Reconciliation").rename("Exams").reset_index()
    return states, flags, counts, audit
