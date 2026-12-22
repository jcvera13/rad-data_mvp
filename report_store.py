"""Protected reporting store. The application connects with a separate, read-only reporting role."""
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import os
from uuid import uuid4

import pandas as pd

import localdb


# SQL Server uses the same tables with explicit sizes and grants in deploy/reporting.sql.
SQLITE_SCHEMA = """
CREATE TABLE rd_batch (
    batch_id TEXT PRIMARY KEY, checksum TEXT NOT NULL, schema_version TEXT NOT NULL,
    window_start DATE NOT NULL, window_end DATE NOT NULL, received_at TEXT NOT NULL,
    completed_at TEXT NOT NULL, status TEXT NOT NULL, row_count INTEGER NOT NULL,
    missing_count INTEGER NOT NULL, failure_code TEXT, key_id TEXT NOT NULL
);
CREATE TABLE rd_state (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), active_batch TEXT);
INSERT INTO rd_state VALUES (1, NULL);
CREATE TABLE rd_exam (
    version_id TEXT NOT NULL REFERENCES rd_batch(batch_id), exam_key TEXT NOT NULL, reader_key BLOB NOT NULL,
    source_day DATE NOT NULL, report_day DATE NOT NULL, modality TEXT NOT NULL,
    cpt TEXT, job_time_secs INTEGER, job_time_mins INTEGER, wrvu REAL, wu REAL, payload TEXT NOT NULL,
    PRIMARY KEY (version_id, exam_key)
);
CREATE TABLE rd_release_exam (
    release_id TEXT NOT NULL REFERENCES rd_batch(batch_id), exam_key TEXT NOT NULL, version_id TEXT NOT NULL, quarantined_at TEXT, retired INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (release_id, exam_key), FOREIGN KEY (version_id, exam_key) REFERENCES rd_exam
);
CREATE TABLE rd_quarantine_decision (
    release_id TEXT PRIMARY KEY REFERENCES rd_batch(batch_id),
    prior_release_id TEXT NOT NULL REFERENCES rd_batch(batch_id),
    exam_key TEXT NOT NULL, action TEXT NOT NULL CHECK (action IN ('retire', 'restore')),
    actor TEXT NOT NULL, reason TEXT NOT NULL, decided_at TEXT NOT NULL
);
CREATE TABLE rd_exam_change (
    batch_id TEXT NOT NULL, exam_key TEXT NOT NULL, prior_version TEXT NOT NULL, field_name TEXT NOT NULL,
    PRIMARY KEY (batch_id, exam_key, field_name),
    FOREIGN KEY (batch_id, exam_key) REFERENCES rd_exam(version_id, exam_key),
    FOREIGN KEY (prior_version, exam_key) REFERENCES rd_exam(version_id, exam_key)
);
CREATE TABLE rd_audit (
    event_id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, actor TEXT NOT NULL,
    role TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(variable: str):
    """Open an encrypted ODBC connection configured by the deployment operator."""
    import pyodbc

    dsn = os.environ.get(variable)
    if not dsn:
        raise RuntimeError("Reporting connection is not configured.")
    return pyodbc.connect(dsn, timeout=10, autocommit=False)


def reader_key(reader: str) -> bytes:
    # Binary comparison keeps database collations from treating different reader IDs as equal.
    return reader.strip().encode("utf-8")


@dataclass(frozen=True)
class ReportMetadata:
    release_id: str
    window_start: date
    window_end: date
    refreshed_at: str
    first_report: date | None
    last_report: date | None


_RELEASE = """
FROM rd_state s JOIN rd_release_exam r ON r.release_id = s.active_batch
JOIN rd_exam e ON e.version_id = r.version_id AND e.exam_key = r.exam_key
WHERE s.singleton = 1 AND r.quarantined_at IS NULL
"""
_PINNED_RELEASE = """
FROM rd_release_exam r JOIN rd_exam e ON e.version_id = r.version_id AND e.exam_key = r.exam_key
WHERE r.release_id = ? AND r.quarantined_at IS NULL
"""


def metadata(db) -> ReportMetadata | None:
    row = db.cursor().execute("""
        SELECT b.batch_id, b.window_start, b.window_end, b.completed_at, MIN(e.report_day), MAX(e.report_day)
        FROM rd_state s JOIN rd_batch b ON b.batch_id = s.active_batch
        LEFT JOIN rd_release_exam r ON r.release_id = b.batch_id AND r.quarantined_at IS NULL
        LEFT JOIN rd_exam e ON e.version_id = r.version_id AND e.exam_key = r.exam_key
        WHERE s.singleton = 1
        GROUP BY b.batch_id, b.window_start, b.window_end, b.completed_at
    """).fetchone()
    if row is None:
        return None

    def day(value):
        return date.fromisoformat(str(value)) if value is not None else None

    return ReportMetadata(row[0], day(row[1]), day(row[2]), row[3], day(row[4]), day(row[5]))


_PAYLOAD_COLUMNS = tuple(c for c in localdb.COLUMNS if c != "AccessionNumber") + (
    "AssignedTo", "StudyInstantUTC", "ObservationInstantUTC"
)


def exam_rows(db, *, reader: str | None = None, administrator: bool = False,
              release_id: str | None = None) -> pd.DataFrame:
    source, params = (_PINNED_RELEASE, (release_id,)) if release_id else (_RELEASE, ())
    if administrator:
        rows = db.cursor().execute("SELECT e.payload " + source, params)
    elif reader and reader.strip():
        rows = db.cursor().execute("SELECT e.payload " + source + " AND e.reader_key = ?", (*params, reader_key(reader)))
    else:
        raise PermissionError("An approved reader or administrator is required.")
    frame = pd.DataFrame.from_records((json.loads(row[0]) for row in rows), columns=_PAYLOAD_COLUMNS)
    return localdb.normalize(frame)


def group_months(db, min_cell: int, min_readers: int, release_id: str | None = None) -> pd.DataFrame:
    """Return one approved partition of group data. Filter cells in the database."""
    source, params = (_PINNED_RELEASE, (release_id,)) if release_id else (_RELEASE, ())
    rows = db.cursor().execute("""
        SELECT SUBSTRING(CAST(e.report_day AS VARCHAR(10)), 1, 7), e.modality,
               COUNT(*), SUM(e.wu)
        """ + source + """
        GROUP BY SUBSTRING(CAST(e.report_day AS VARCHAR(10)), 1, 7), e.modality
        HAVING COUNT(*) >= ? AND COUNT(DISTINCT e.reader_key) >= ?
        ORDER BY 1 DESC, 2
    """, (*params, max(10, min_cell), max(5, min_readers))).fetchall()
    return pd.DataFrame.from_records([tuple(r) for r in rows], columns=["Report month", "Modality", "Exams", "WU"])


def reconciliation(exams: pd.DataFrame) -> pd.DataFrame:
    """Admin totals use recorded read time and keep productivity and billing units separate."""
    timed = exams.assign(ReadHours=exams["JobMins"].where(exams["JobMins"] > 0) / 60)
    return (timed.groupby(["ReportMonth", "Radiologist", "Facility"], dropna=False)
            .agg(Exams=("WorkUnits", "size"), WU=("WorkUnits", "sum"), wRVU=("WorkRVU", "sum"),
                 RecordedReadHours=("ReadHours", "sum"), TimedExams=("ReadHours", "count"))
            .reset_index())


def audit(db, actor: str, role: str, action: str, detail: str = "") -> None:
    db.cursor().execute(
        "INSERT INTO rd_audit (event_id, occurred_at, actor, role, action, detail) VALUES (?, ?, ?, ?, ?, ?)",
        (uuid4().hex, utc_now(), actor, role, action, detail),
    )
    db.commit()


def open_reporting():
    return closing(connect("RAD_DATA_REPORT_DSN"))
