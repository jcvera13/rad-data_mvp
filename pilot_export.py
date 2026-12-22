"""Read-only local SHIPMG pilot adapter; no production ingestion or migrations."""
from __future__ import annotations

from contextlib import closing
import sqlite3
import pandas as pd
import localdb as ldb

TABLE = "shipmg_pilot_export(table)"
BASE = tuple(c for c in ldb.COLUMNS if c not in ("StudyDateTime", "JobTimeSecs", "JobTimeMins"))
FIELDS = (*BASE, "FinalizedAtUTC", "FinalizedAtPacific", "RadiologistGroup", "ReportState",
          "assigned_radiologist", "signing_radiologist", "assignment_match_status", "SourceCoverage",
          "CPTStatus", "WorkRVURelease", "WorkRVUStatus")
# These provenance fields are not needed by members or anonymized group queries.
ADMIN_ONLY = ("assignment_match_status", "SourceCoverage", "CPTStatus", "WorkRVURelease",
              "WorkRVUStatus", "ReportState", "AssignmentComparable")
GROUPS = {"rmg", "shipmg", "shipmg radiology"}


def _statuses(policy, key, *, required=False):
    values = policy.get(key, [])
    if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError("Invalid pilot status policy.")
    if required and not values:
        raise ValueError("Pilot final-state policy must be confirmed.")
    return {v.strip().casefold() for v in values}


def _instant(s):
    # Only explicit, full UTC timestamps; no silent timezone inference or date-only conversion.
    t = ldb.clean_nulls(s)
    valid = t.str.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00|\+0000)", na=False)
    return pd.to_datetime(t.where(valid), utc=True, format="mixed", errors="coerce")


def _identity(s):
    return ldb.clean_nulls(s).str.casefold()


def normalize(raw: pd.DataFrame, policy: dict) -> pd.DataFrame:
    """Fail closed on mixed cohort, missing identity, repeated accession, or invalid date.
    Operator must confirm one exact issuer namespace and one latest-final row per exam.
    The explicit policy is not proof of original report version or extract completeness.
    """
    if not isinstance(policy, dict) or policy.get("confirmed_single_issuer_latest_final") is not True:
        raise ValueError("Pilot requires confirmed issuer and latest-final grain.")
    final = _statuses(policy, "final_states", required=True)
    comparable = _statuses(policy, "comparable_assignment_statuses")
    if set(FIELDS) - set(raw):
        raise ValueError("Pilot schema is incomplete.")
    if raw.empty:
        raise ValueError("Pilot export is empty.")
    d = raw.loc[:, list(FIELDS)].copy()
    accession = ldb.clean_nulls(d["AccessionNumber"])
    if accession.isna().any() or accession.duplicated().any():
        raise ValueError("Pilot has blank or repeated exam identifiers.")
    d["AccessionNumber"] = accession
    if not _identity(d["RadiologistGroup"]).isin(GROUPS).all():
        raise ValueError("Pilot contains unverified or non-SHIPMG group values.")
    if not _identity(d["ReportState"]).isin(final).all():
        raise ValueError("Pilot contains unapproved report states.")
    # The owner must confirm Radiologist is the canonical signing attribution.
    if policy.get("confirmed_radiologist_is_signer") is not True:
        raise ValueError("Pilot signing attribution has not been confirmed.")
    reader = _identity(d["Radiologist"])
    if reader.isna().any():
        raise ValueError("Pilot has missing signing attribution.")
    d["Radiologist"] = reader
    utc = _instant(d["FinalizedAtUTC"])
    pac = utc.dt.tz_convert("America/Los_Angeles").dt.tz_localize(None)
    pac_raw = ldb.clean_nulls(d["FinalizedAtPacific"])
    pac_wall = ldb.parse_dt(pac_raw)
    # Validate supplied Pacific wall times and explicit offsets, if present.
    explicit = pac_raw.str.contains(r"(?:Z|[+-]\d{2}:?\d{2})$", na=False)
    offset = pd.to_datetime(pac_raw.where(explicit), utc=True, format="mixed", errors="coerce")
    if (utc.isna() | ~ldb.has_time(pac_raw) | pac_wall.ne(pac) | (explicit & offset.ne(utc))).any():
        raise ValueError("Pilot contains invalid or inconsistent finalization timestamps.")
    d["FinalizedAtPacific"] = pac
    d["FinalizedAtUTC"] = utc
    # Preserve original raw dates outside the analytics projection, not as alternate sign events.
    d["ReportDate"] = pac.dt.strftime("%Y-%m-%d")
    d["ReportYearMonth"] = pac.dt.strftime("%Y-%m")
    signer = _identity(d["signing_radiologist"])
    assignee = _identity(d["assigned_radiologist"])
    usable = _identity(d["assignment_match_status"]).isin(comparable) & signer.eq(reader).fillna(False) & assignee.notna()
    d["AssignedTo"] = assignee.where(usable)
    d["AssignmentComparable"] = usable
    d = d.drop(columns=["signing_radiologist", "assigned_radiologist", "RadiologistGroup"])
    # Royal ObservationDateTime is not necessarily signature time. Never fill Study from it.
    d = ldb.normalize(d, fallback=False)
    d["Obs"] = pd.NaT
    d["ObservationDateTime"] = pd.NA
    d["PilotExport"] = True
    return d


def load(path: str, policy: dict) -> pd.DataFrame:
    """Read only the approved projection; do not load referral/staff or raw assignment fields."""
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as con:
        names = {r[1] for r in con.execute(f'PRAGMA table_info("{TABLE}")')}
        if set(FIELDS) - names:
            raise ValueError("Pilot schema is incomplete.")
        cols = ", ".join(f'"{c}"' for c in FIELDS)
        return normalize(pd.read_sql_query(f'SELECT {cols} FROM "{TABLE}"', con), policy)


def readiness(d):
    checks = {"Exam rows": len(d), "WU present": d["WorkUnits"].notna().sum(),
              "wRVU present": d["WorkRVU"].notna().sum(), "Comparable assignment": d["AssignmentComparable"].sum(),
              "Valid finalization": d["FinalizedAtUTC"].notna().sum(),
              "CPT present": d["CPT"].notna().sum()}
    return pd.DataFrame({"Check": list(checks), "Rows": list(checks.values())})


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
    t = d.assign(Weekday=d["FinalizedAtPacific"].dt.day_name(), Hour=d["FinalizedAtPacific"].dt.hour)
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
