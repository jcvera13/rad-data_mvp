"""Read-only km-nc-v1 group coverage snapshot and descriptive pilot aggregates.

Never modifies exam data or infers missing schedule observations. No staff or
exam identifiers are accepted from the snapshot or emitted by its summaries.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, timedelta
import io
from pathlib import Path
import re

import pandas as pd

FIELDS = ("CoverageDate", "CoverageWeekStart", "CoverageSite", "PlannedCoverageGroup",
          "CoverageEvidenceStatus", "CoverageModalityScope", "CoverageCandidates",
          "CalendarZone", "CoveragePrecision", "MappingVersion", "SourceLabelSHA256")
VERSION = "km-nc-v1"
GROUPS = {"RMG", "PRMG"}
RESOLVED = {"Direct group assignment", "Roster-linked assignment", "Inferred alternating coverage"}
DIRECT = RESOLVED - {"Inferred alternating coverage"}
SCOPE = {"KM": "UNKNOWN", "NC": "CT|XR"}
FACILITIES = {"km": "KM", "krny": "KM", "kearnymesa": "KM", "nc": "NC", "nationalcity": "NC"}
RADIOGRAPHY = {"XR", "CR", "DX", "X-RAY", "XRAY"}
MAX_BYTES = 5_000_000


class CoverageError(ValueError):
    """Controlled errors only; never echo source paths, cells or identifiers."""


@dataclass(frozen=True)
class Snapshot:
    rows: tuple[tuple[str, ...], ...]
    duplicate_rows: int = 0

    def frame(self):
        return pd.DataFrame(self.rows, columns=FIELDS)


def _calendar(value):
    try:
        d = date.fromisoformat(value)
        if d.isoformat() == value:
            return d
    except (ValueError, TypeError):
        pass
    raise CoverageError("Coverage snapshot has an invalid calendar date.")


def load(path: str | Path) -> Snapshot:
    """Strictly validate the upstream snapshot; invalid optional source is withheld."""
    try:
        p = Path(path)
        if p.suffix.casefold() != ".csv":
            raise CoverageError("Coverage source must be a CSV snapshot.")
        before = p.stat()
        with p.open("rb") as fh:
            data = fh.read(MAX_BYTES + 1)
        after = p.stat()
        stamp = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if stamp(before) != stamp(after):
            raise CoverageError("Coverage source changed during validation; retry after delivery.")
        if len(data) > MAX_BYTES:
            raise CoverageError("Coverage snapshot exceeds the local size limit.")
        rd = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        if rd.fieldnames is None or len(rd.fieldnames) != len(FIELDS) or set(rd.fieldnames) != set(FIELDS):
            raise CoverageError("Coverage snapshot schema is not the approved group-only schema.")
        cells = {}
        duplicates = 0
        for row in rd:
            if None in row or any(not isinstance(v, str) for v in row.values()):
                raise CoverageError("Coverage snapshot has a malformed CSV record.")
            d = _calendar(row["CoverageDate"])
            week = _calendar(row["CoverageWeekStart"])
            site, group, evidence = (row[k] for k in ("CoverageSite", "PlannedCoverageGroup", "CoverageEvidenceStatus"))
            candidates = row["CoverageCandidates"].split("|") if row["CoverageCandidates"] else []
            if (week != d - timedelta(days=d.weekday()) or site not in SCOPE
                    or row["CoverageModalityScope"] != SCOPE[site]
                    or row["CoveragePrecision"] != "date" or row["MappingVersion"] != VERSION
                    or not re.fullmatch(r"[0-9a-f]{64}", row["SourceLabelSHA256"])
                    or any(x not in GROUPS for x in candidates) or len(set(candidates)) != len(candidates)):
                raise CoverageError("Coverage snapshot violates the km-nc-v1 contract.")
            if evidence in RESOLVED:
                if group not in GROUPS or candidates != [group] or row["CalendarZone"] != "America/Los_Angeles":
                    raise CoverageError("Coverage snapshot has inconsistent resolved evidence.")
                if evidence == "Inferred alternating coverage" and (site != "NC" or d.weekday() >= 5):
                    raise CoverageError("Coverage snapshot has unsupported inferred evidence.")
            elif evidence in {"Unresolved", "Conflicting groups"}:
                if (group or row["CalendarZone"] or
                        (evidence == "Conflicting groups" and set(candidates) != GROUPS)
                        or (evidence == "Unresolved" and len(candidates) > 1)):
                    raise CoverageError("Coverage snapshot has inconsistent unresolved evidence.")
            else:
                raise CoverageError("Coverage snapshot has an unsupported evidence status.")
            key = (row["CoverageDate"], site)
            record = tuple(row[f] for f in FIELDS)
            if key in cells:
                if cells[key] != record:
                    raise CoverageError("Coverage snapshot has contradictory site-date records.")
                duplicates += 1
            else:
                cells[key] = record
        return Snapshot(tuple(cells[key] for key in sorted(cells)), duplicates)
    except CoverageError:
        raise
    except (OSError, UnicodeError, csv.Error, ValueError, TypeError, OverflowError):
        raise CoverageError("Coverage snapshot is unavailable or invalid.") from None


def _group(value):
    return "SHIPMG" if value == "RMG" else value or "Unresolved"


def selected_plan(snapshot, start, end):
    frame = snapshot.frame()
    dates = frame["CoverageDate"]
    return frame.loc[dates.between(str(start), str(end))].copy()


def plan_days(plan):
    """One row per observed site-day; missing days are not counted as absence."""
    frame = plan[["CoverageDate", "CoverageWeekStart", "CoverageSite", "PlannedCoverageGroup",
                  "CoverageEvidenceStatus", "CoverageModalityScope"]].copy()
    frame["PlannedCoverageGroup"] = frame["PlannedCoverageGroup"].map(_group)
    return frame.rename(columns={"CoverageDate": "Date", "CoverageWeekStart": "Week start", "CoverageSite": "Site",
                                 "PlannedCoverageGroup": "Planned group", "CoverageEvidenceStatus": "Evidence",
                                 "CoverageModalityScope": "Modality scope"})


def plan_summary(plan):
    days = plan_days(plan)
    return (days.groupby(["Site", "Planned group", "Evidence"], dropna=False, sort=True)
            .size().rename("Observed site-days").reset_index())


def _site(value):
    if pd.isna(value) or not str(value).strip():
        return "Facility unavailable"
    key = "".join(c for c in str(value).casefold() if c.isalnum())
    return FACILITIES.get(key, "Outside KM/NC")


def _modality(value):
    if pd.isna(value) or not str(value).strip():
        return "Unknown"
    v = str(value).strip().upper()
    if v in RADIOGRAPHY:
        return "Radiography"
    return "CT" if v == "CT" else "Other modality"


def _report_date(row, basis):
    # Normalized historical/legacy pilot rows have an original date established
    # by verified evidence or explicit cohort attestation in pilot_export.
    day = row.ReportDay
    if pd.isna(day):
        return None
    if basis in ("historical_completed", "legacy_completed"):
        return day.date().isoformat()
    # Latest-final pilot only: require explicit Final and an actual compatible
    # latest-final Pacific date; do not borrow uncertain dates from addenda.
    if (basis == "latest_final_status" and not pd.isna(row.LatestReportStatus)
            and row.LatestReportStatus == "Final"
            and not pd.isna(row.FinalizedAtPacific)
            and row.FinalizedAtPacific.date() == day.date()):
        return day.date().isoformat()
    return None


def exam_summary(exams, plan):
    """Aggregate-only descriptive comparison against the validated SHIPMG cohort.

    No exam row is added, dropped, attributed, or revalued. No raw exam field
    other than the permitted date, facility, modality and WU is projected.
    """
    cols = ["Site", "Modality scope category", "Planned group", "Evidence", "Coverage comparison",
            "Exam rows", "Rows with WU", "Recorded WU"]
    fields = ["Facility", "Modality", "ReportDay", "LatestReportStatus", "FinalizedAtPacific", "WorkUnits"]
    if exams.empty or not set(fields) <= set(exams):
        return pd.DataFrame(columns=cols)
    basis = exams.attrs.get("reporting_basis")
    if basis not in ("historical_completed", "legacy_completed", "latest_final_status"):
        return pd.DataFrame(columns=cols)
    lookup = {(r.CoverageDate, r.CoverageSite): r for r in plan.itertuples(index=False)}
    records = []
    for row in exams[fields].itertuples(index=False):
        site, modality = _site(row.Facility), _modality(row.Modality)
        day = _report_date(row, basis)
        group, evidence = "Unresolved", "No dated coverage evidence"
        if site not in SCOPE:
            evidence, status = "Not applicable", "Site outside mapping or unavailable"
        elif day is None:
            evidence, status = "Reporting date unresolved", "Not comparable"
        else:
            match = lookup.get((day, site))
            if match is None:
                status = "Not comparable"
            else:
                group, evidence = _group(match.PlannedCoverageGroup), match.CoverageEvidenceStatus
                if not match.PlannedCoverageGroup:
                    status = "Not comparable"
                elif site == "KM":
                    status = "Modality scope unknown"
                elif modality == "Unknown":
                    status = "Modality unavailable"
                elif modality not in ("CT", "Radiography"):
                    status = "Outside documented modality scope"
                elif evidence == "Inferred alternating coverage":
                    status = "Inferred plan — review"
                else:
                    status = "Same group (date/modality)" if group == "SHIPMG" else "Different group (date/modality)"
        records.append((site, modality, group, evidence, status, row.WorkUnits))
    result = pd.DataFrame(records, columns=cols[:5]+["WU"])
    grouped = result.groupby(cols[:5], dropna=False, sort=True)["WU"]
    return pd.concat([grouped.size().rename("Exam rows"), grouped.count().rename("Rows with WU"),
                      grouped.sum(min_count=1).rename("Recorded WU")], axis=1).reset_index()
