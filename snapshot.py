"""Validate and promote producer manifests with immutable exam versions and release membership."""
from contextlib import closing
import argparse
import csv
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
import math
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

import localdb
import report_store


class Rejected(ValueError):
    """Public reason codes. Never include values from CSV records."""


_DATE_FIELDS = ("StudyDateTime", "ObservationDateTime", "ScheduledDateTime", "ReportDate")
_REQUIRED = {"WorkUnits", "WorkRVU", "Radiologist", "Facility", "Modality", "ExamDescription",
             "ReportDate", "StudyDateTime", "ObservationDateTime"}
_ALLOWED = set(localdb.COLUMNS) | {"AssignedTo"}
_HEX = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
_DATE_ONLY = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})")
_TIME_RE = re.compile(r"[T ]\d{1,2}:\d{2}")


@dataclass(frozen=True)
class Contract:
    schema_version: str
    columns: dict[str, str]  # reporting name -> CSV heading
    key_columns: tuple[str, ...]  # CSV headings, as approved by the source owner
    window_basis: str
    timezone: str
    key_id: str

    def __post_init__(self):
        if (
            not _NAME.fullmatch(self.schema_version) or not _NAME.fullmatch(self.key_id)
            or not _REQUIRED <= self.columns.keys() <= _ALLOWED
            or len(set(self.columns.values())) != len(self.columns)
            or any("accession" in source.casefold() and name != "AccessionNumber"
                   for name, source in self.columns.items())
            or not {"JobTimeSecs", "JobTimeMins"}.intersection(self.columns)
            or tuple(self.key_columns) != (self.columns.get("AccessionNumber"), self.columns.get("ExamCode"))
            or None in self.key_columns
            or self.window_basis != "ReportDate"
        ):
            raise Rejected("invalid_contract")
        ZoneInfo(self.timezone)


@dataclass(frozen=True)
class Manifest:
    schema_version: str
    start: date
    end: date
    sha256: str
    rows: int

    def __post_init__(self):
        if (
            not _NAME.fullmatch(self.schema_version) or self.end < self.start
            or type(self.rows) is not int or self.rows < 1 or not _HEX.fullmatch(self.sha256)
        ):
            raise Rejected("invalid_manifest")

    @classmethod
    def read(cls, path: Path):
        values = json.loads(path.read_text())
        for name in ("start", "end"):
            values[name] = date.fromisoformat(values[name])
        return cls(**values)


def _value(value: str) -> str | None:
    trimmed = value.strip()
    return trimmed if trimmed.casefold() not in localdb.NULL_TOKENS else None


def _timestamp(value: str | None, zone: ZoneInfo) -> tuple[str | None, str | None]:
    """Store local display time and an unambiguous UTC instant only when precision permits."""
    if value is None:
        return None, None
    if _DATE_ONLY.fullmatch(value):
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m/%d/%y"):
            try:
                return datetime.strptime(value, fmt).date().isoformat(), None
            except ValueError:
                continue
        raise Rejected("invalid_timestamp")
    if not _TIME_RE.search(value):
        raise Rejected("invalid_timestamp")
    try:
        stamp = datetime.fromisoformat(re.sub(r"\s+(?=[+-]\d{2}:\d{2}$)", "", value))
    except ValueError:
        for fmt in ("%m/%d/%Y %H:%M:%S", "%m/%d/%y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%y %H:%M",
                    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                stamp = datetime.strptime(value, fmt)
                break
            except ValueError:
                continue
        else:
            raise Rejected("invalid_timestamp") from None
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(zone)
    else:
        first, second = stamp.replace(tzinfo=zone, fold=0), stamp.replace(tzinfo=zone, fold=1)
        if first.utcoffset() != second.utcoffset():
            return stamp.date().isoformat(), None
        stamp = first
    return stamp.replace(tzinfo=None).isoformat(" "), stamp.astimezone(timezone.utc).isoformat()


_INTEGER_FIELDS = ("JobTimeSecs", "JobTimeMins")


def _number(value: str | None, name: str) -> int | float | None:
    if value is None:
        return None
    if name in _INTEGER_FIELDS:
        if not re.fullmatch(r"[+-]?[0-9]{1,10}", value):
            raise Rejected("invalid_integer")
        integer = int(value)
        if not -(2**31) <= integer < 2**31:
            raise Rejected("invalid_integer")
        if name.startswith("JobTime") and integer < 0:
            raise Rejected("negative_read_time")
        return integer
    try:
        number = float(value)
    except ValueError:
        raise Rejected("invalid_number") from None
    if not math.isfinite(number):
        raise Rejected("invalid_number")
    return number


def _read(data: bytes, contract: Contract, manifest: Manifest, key: bytes) -> list[tuple]:
    if manifest.schema_version != contract.schema_version:
        raise Rejected("schema_version_mismatch")
    if hashlib.sha256(data).hexdigest() != manifest.sha256:
        raise Rejected("checksum_mismatch")
    csv_rows = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    header = next(csv_rows, [])
    expected = set(contract.columns.values()) | set(contract.key_columns)
    if len(header) != len(expected) or set(header) != expected:
        raise Rejected("header_mismatch")
    zone = ZoneInfo(contract.timezone)
    records, seen = [], set()
    for row in csv_rows:
        if len(row) != len(header) or len(records) == manifest.rows:
            raise Rejected("invalid_row_count_or_width")
        source = dict(zip(header, row))
        parts = [_value(source[column]) for column in contract.key_columns]
        if any(part is None for part in parts):
            raise Rejected("missing_source_key")
        exam_key = hmac.new(key, b"exam\0" + json.dumps(parts, ensure_ascii=False).encode(), "sha256").hexdigest()
        if exam_key in seen:
            raise Rejected("duplicate_source_key")
        seen.add(exam_key)
        fields = {name: _value(source[column]) for name, column in contract.columns.items() if name != "AccessionNumber"}
        if fields.get("ReportDate") and not _DATE_ONLY.fullmatch(fields["ReportDate"]):
            raise Rejected("report_date_must_be_date_only")
        for name in _DATE_FIELDS:
            if name != "ReportDate":
                fields[name + "Source"] = fields.get(name)
            fields[name], instant = _timestamp(fields.get(name), zone)
            if name in ("StudyDateTime", "ObservationDateTime"):
                fields[name.replace("DateTime", "InstantUTC")] = instant
        cpt = fields.get("CPT")
        if cpt is not None and not re.fullmatch(r"[A-Za-z0-9]{1,64}", cpt):
            raise Rejected("invalid_cpt")
        for name in localdb.NUMERIC:
            fields[name] = _number(fields.get(name), name)
        if not fields.get("Radiologist") or not fields.get("Facility") or not fields.get("Modality"):
            raise Rejected("missing_reader_facility_or_modality")
        normalized_reader = report_store.reader_key(fields["Radiologist"])
        if len(normalized_reader) > 512 or len(fields["Modality"]) > 64:
            raise Rejected("reporting_dimension_too_long")
        if not fields["ReportDate"] or not fields[contract.window_basis]:
            raise Rejected("missing_report_or_window_date")
        report_day = date.fromisoformat(fields["ReportDate"][:10])
        source_day = date.fromisoformat(fields[contract.window_basis][:10])
        if not manifest.start <= source_day <= manifest.end:
            raise Rejected("row_outside_manifest_window")
        records.append((exam_key, normalized_reader, source_day.isoformat(), report_day.isoformat(), fields["Modality"],
                        fields["CPT"], fields["JobTimeSecs"], fields["JobTimeMins"], fields["WorkRVU"],
                        fields["WorkUnits"], json.dumps(fields, allow_nan=False)))
    if len(records) != manifest.rows:
        raise Rejected("row_count_mismatch")
    return records


@dataclass(frozen=True)
class Outcome:
    status: str
    batch_id: str
    rows: int
    flagged_missing: int = 0
    reason: str | None = None


def _record(cur, batch: str, manifest: Manifest, received: str, status: str, key_id: str,
            count: int, missing: int = 0, reason: str | None = None) -> None:
    cur.execute("""INSERT INTO rd_batch
        (batch_id, checksum, schema_version, window_start, window_end, received_at, completed_at,
         status, row_count, missing_count, failure_code, key_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (batch, manifest.sha256, manifest.schema_version, manifest.start.isoformat(), manifest.end.isoformat(), received,
         report_store.utc_now(), status, count, missing, reason, key_id))


def promote(db, data: bytes, contract: Contract, manifest: Manifest, key: bytes) -> Outcome:
    if len(key) < 32:
        raise Rejected("invalid_import_key")
    received, batch = report_store.utc_now(), uuid4().hex
    # Record a non-secret signature so a renamed or replaced key cannot silently create new exams.
    key_contract = [contract.key_id, contract.key_columns, contract.window_basis]
    seal = hmac.new(key, b"rad-data-storage-key:" + json.dumps(key_contract).encode(), "sha256").hexdigest()
    try:
        rows = _read(data, contract, manifest, key)
        cur = db.cursor()
        # Serialize promotions and pointer changes across workers.
        cur.execute("UPDATE rd_state SET active_batch = active_batch WHERE singleton = 1")
        prior = cur.execute("""SELECT batch_id, window_start, window_end, row_count, schema_version
            FROM rd_batch WHERE checksum = ? AND status = 'promoted'""", (manifest.sha256,)).fetchone()
        stored = cur.execute("SELECT DISTINCT key_id FROM rd_batch WHERE status = 'promoted'").fetchall()
        if stored and any(row[0] != seal for row in stored):
            raise Rejected("key_rotation_required")
        if prior:
            if (str(prior[1]), str(prior[2]), prior[3], prior[4]) != (
                manifest.start.isoformat(), manifest.end.isoformat(), manifest.rows, manifest.schema_version
            ):
                raise Rejected("manifest_replay_mismatch")
            db.rollback()
            return Outcome("replayed", prior[0], prior[3])
        newest = cur.execute("SELECT MAX(window_end) FROM rd_batch WHERE status = 'promoted'").fetchone()[0]
        if newest and manifest.end < date.fromisoformat(str(newest)):
            raise Rejected("out_of_order_window")
        active = cur.execute("SELECT active_batch FROM rd_state WHERE singleton = 1").fetchone()[0]
        previous_end = cur.execute("SELECT window_end FROM rd_batch WHERE batch_id = ?", (active,)).fetchone() if active else None
        gap = bool(previous_end and manifest.start > date.fromisoformat(str(previous_end[0])) + timedelta(days=1))
        reason = "source_window_gap" if gap else None
        _record(cur, batch, manifest, received, "promoted", seal, len(rows), reason=reason)
        cur.executemany("""INSERT INTO rd_exam
            (version_id, exam_key, reader_key, source_day, report_day, modality, cpt, job_time_secs,
             job_time_mins, wrvu, wu, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", [(batch, *row) for row in rows])
        cur.execute("""INSERT INTO rd_release_exam (release_id, exam_key, version_id, quarantined_at, retired)
            SELECT n.version_id, n.exam_key, n.version_id, p.quarantined_at, COALESCE(p.retired, 0)
            FROM rd_exam n LEFT JOIN rd_release_exam p ON p.release_id = ? AND p.exam_key = n.exam_key
            WHERE n.version_id = ?""", (active, batch))
        missing = 0
        if active:
            changes = cur.execute("""SELECT n.exam_key, e.version_id, e.payload, n.payload
                FROM rd_release_exam r JOIN rd_exam e ON e.version_id = r.version_id AND e.exam_key = r.exam_key
                JOIN rd_exam n ON n.version_id = ? AND n.exam_key = r.exam_key
                WHERE r.release_id = ?""", (batch, active)).fetchall()
            fields = []
            for exam_key, prior_version, old, new in changes:
                before, after = json.loads(old), json.loads(new)
                if type(before.get("CPT")) is int:
                    before["CPT"] = str(before["CPT"])
                fields.extend((batch, exam_key, prior_version, name) for name in sorted(before.keys() | after.keys())
                              if before.get(name) != after.get(name))
            if fields:
                cur.executemany("INSERT INTO rd_exam_change VALUES (?, ?, ?, ?)", fields)
            cur.execute("""INSERT INTO rd_release_exam (release_id, exam_key, version_id, quarantined_at, retired)
                SELECT ?, r.exam_key, r.version_id,
                    CASE WHEN e.source_day BETWEEN ? AND ? THEN COALESCE(r.quarantined_at, ?)
                         ELSE r.quarantined_at END, r.retired
                FROM rd_release_exam r JOIN rd_exam e ON e.version_id = r.version_id AND e.exam_key = r.exam_key
                WHERE r.release_id = ?
                AND NOT EXISTS (SELECT 1 FROM rd_exam n WHERE n.version_id = ? AND n.exam_key = r.exam_key)""",
                (batch, manifest.start.isoformat(), manifest.end.isoformat(), received, active, batch))
            missing = cur.execute("SELECT COUNT(*) FROM rd_release_exam WHERE release_id = ? AND quarantined_at IS NOT NULL AND retired = 0",
                                  (batch,)).fetchone()[0]
        cur.execute("UPDATE rd_batch SET missing_count = ?, completed_at = ? WHERE batch_id = ?",
                    (missing, report_store.utc_now(), batch))
        cur.execute("UPDATE rd_state SET active_batch = ? WHERE singleton = 1", (batch,))
        db.commit()
        return Outcome("promoted", batch, len(rows), missing, reason)
    except (Rejected, UnicodeError, csv.Error) as exc:
        db.rollback()
        reason = str(exc) if isinstance(exc, Rejected) else "invalid_csv"
        _record(db.cursor(), batch, manifest, received, "rejected", seal, 0, reason=reason)
        db.commit()
        return Outcome("rejected", batch, 0, reason=reason)
    except Exception:
        db.rollback()
        raise


def activate(db, batch: str, operator: str) -> None:
    """Roll back or restore the visible release without modifying immutable memberships."""
    if not re.fullmatch(r"[0-9a-f]{32}", batch):
        raise Rejected("invalid_batch_id")
    try:
        cur = db.cursor()
        cur.execute("UPDATE rd_state SET active_batch = active_batch WHERE singleton = 1")
        if not cur.execute("SELECT 1 FROM rd_batch WHERE batch_id = ? AND status IN ('promoted', 'reviewed')", (batch,)).fetchone():
            raise Rejected("unknown_release")
        cur.execute("UPDATE rd_state SET active_batch = ? WHERE singleton = 1", (batch,))
        report_store.audit(db, operator, "operator", "activate-release", batch)
    except Exception:
        db.rollback()
        raise


def quarantine_queue(db) -> list[dict]:
    """List current pending cases without returning raw accession or exam details."""
    rows = db.cursor().execute("""SELECT r.release_id, r.exam_key, e.report_day, r.quarantined_at
        FROM rd_state s JOIN rd_release_exam r ON r.release_id = s.active_batch
        JOIN rd_exam e ON e.version_id = r.version_id AND e.exam_key = r.exam_key
        WHERE s.singleton = 1 AND r.quarantined_at IS NOT NULL AND r.retired = 0
        ORDER BY r.quarantined_at, r.exam_key""").fetchall()
    queue = []
    for release, key, report_day, started in rows:
        due = datetime.fromisoformat(started).astimezone(ZoneInfo("America/Los_Angeles")).date()
        for _ in range(5):
            due += timedelta(days=1)
            while due.weekday() >= 5:
                due += timedelta(days=1)
        queue.append({"release_id": release, "case_id": key, "report_day": str(report_day),
                      "quarantined_at": started, "review_due": due.isoformat()})
    return queue


def resolve_quarantine(db, release: str, case: str, action: str, actor: str, reason: str) -> str:
    """Publish an audited disposition as a new release without refreshing source data."""
    if not re.fullmatch(r"[0-9a-f]{32}", release) or not _HEX.fullmatch(case):
        raise Rejected("invalid_quarantine_reference")
    actor, reason = actor.strip(), reason.strip()
    if action not in ("retire", "restore") or not (1 <= len(actor) <= 512 and 1 <= len(reason) <= 512):
        raise Rejected("invalid_quarantine_decision")
    revised = uuid4().hex
    try:
        cur = db.cursor()
        cur.execute("UPDATE rd_state SET active_batch = active_batch WHERE singleton = 1")
        active = cur.execute("SELECT active_batch FROM rd_state WHERE singleton = 1").fetchone()[0]
        if active != release:
            raise Rejected("stale_quarantine_release")
        if not cur.execute("""SELECT 1 FROM rd_release_exam
                WHERE release_id = ? AND exam_key = ? AND quarantined_at IS NOT NULL AND retired = 0""",
                (release, case)).fetchone():
            raise Rejected("quarantine_case_not_pending")
        cur.execute("""INSERT INTO rd_batch
            (batch_id, checksum, schema_version, window_start, window_end, received_at, completed_at,
             status, row_count, missing_count, failure_code, key_id)
            SELECT ?, checksum, schema_version, window_start, window_end, received_at, completed_at,
                   'reviewed', row_count, missing_count - 1, failure_code, key_id
            FROM rd_batch WHERE batch_id = ?""", (revised, release))
        cur.execute("""INSERT INTO rd_release_exam (release_id, exam_key, version_id, quarantined_at, retired)
            SELECT ?, exam_key, version_id,
                   CASE WHEN exam_key = ? AND ? = 'restore' THEN NULL ELSE quarantined_at END,
                   CASE WHEN exam_key = ? AND ? = 'retire' THEN 1 ELSE retired END
            FROM rd_release_exam WHERE release_id = ?""", (revised, case, action, case, action, release))
        cur.execute("""INSERT INTO rd_quarantine_decision
            (release_id, prior_release_id, exam_key, action, actor, reason, decided_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)""", (revised, release, case, action, actor, reason, report_store.utc_now()))
        cur.execute("UPDATE rd_state SET active_batch = ? WHERE singleton = 1", (revised,))
        db.commit()
        return revised
    except Exception:
        db.rollback()
        raise


def status(db, max_age_hours: int) -> tuple[dict, bool]:
    active = report_store.metadata(db)
    latest = db.cursor().execute("""SELECT batch_id, status, failure_code, missing_count FROM rd_batch WHERE status != 'reviewed'
        ORDER BY completed_at DESC, CASE WHEN status = 'rejected' THEN 0 ELSE 1 END, batch_id""").fetchone()
    pending = db.cursor().execute("SELECT missing_count FROM rd_batch WHERE batch_id = ?", (active.release_id,)).fetchone() if active else None
    age = datetime.now(timezone.utc) - datetime.fromisoformat(active.refreshed_at) if active else None
    healthy = age is not None and age <= timedelta(hours=max_age_hours) and (
        latest is None or latest[1] == "promoted" and latest[2] is None and pending is not None and pending[0] == 0
    )
    return {"active": asdict(active) if active else None, "last_attempt": tuple(latest) if latest else None,
            "pending_quarantines": pending[0] if pending else None}, healthy


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    run = modes.add_parser("import")
    for field in ("contract", "manifest", "csv"):
        run.add_argument(field, type=Path)
    watch = modes.add_parser("status")
    watch.add_argument("--max-age-hours", type=int, required=True)
    rollback = modes.add_parser("activate")
    rollback.add_argument("batch")
    rollback.add_argument("--operator", required=True)
    modes.add_parser("quarantine-list")
    review = modes.add_parser("quarantine-resolve")
    review.add_argument("release")
    review.add_argument("case")
    review.add_argument("action", choices=("retire", "restore"))
    review.add_argument("--operator", required=True)
    review.add_argument("--reason-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "import":
            contract = Contract(**json.loads(args.contract.read_text()))
            manifest = Manifest.read(args.manifest)
            key = os.environ.get("RAD_DATA_IMPORT_HMAC_KEY", "").encode()
            with closing(report_store.connect("RAD_DATA_IMPORT_DSN")) as db:
                result = promote(db, args.csv.read_bytes(), contract, manifest, key)
            print(json.dumps(asdict(result)))
            return 0 if result.status in ("promoted", "replayed") and not result.flagged_missing and not result.reason else 2
        if args.command == "status":
            if args.max_age_hours < 1:
                raise Rejected("invalid_max_age")
            with report_store.open_reporting() as db:
                state, healthy = status(db, args.max_age_hours)
            print(json.dumps(state, default=str))
            return 0 if healthy else 2
        if args.command in ("quarantine-list", "quarantine-resolve"):
            with closing(report_store.connect("RAD_DATA_REVIEW_DSN")) as db:
                if args.command == "quarantine-list":
                    print(json.dumps(quarantine_queue(db)))
                else:
                    revised = resolve_quarantine(db, args.release, args.case, args.action,
                                                 args.operator, args.reason_file.read_text(encoding="utf-8"))
                    print(json.dumps({"release_id": revised}))
            return 0
        with closing(report_store.connect("RAD_DATA_IMPORT_DSN")) as db:
            activate(db, args.batch, args.operator)
        return 0
    except Exception as exc:
        # Driver diagnostics and parsing errors can contain sensitive input.
        print(json.dumps({"status": "error", "code": str(exc) if isinstance(exc, Rejected) else type(exc).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
