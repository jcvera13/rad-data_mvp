"""Isolated historical-completed staging. No production store or source-system access.

CSV snapshots are manifest-bound; immutable candidates become visible only on explicit
promotion. Key grain is one accession per confirmed issuer; original report day is the
window basis. Never store clear accession or unprojected source fields.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

import pandas as pd
import pilot_export as pilot

SCHEMA = Path(__file__).parent / "deploy" / "historical_staging.sql"
HEX = re.compile(r"[0-9a-f]{64}")
NUMERIC = {"WorkUnits", "WorkRVU", "JobTimeSecs", "JobTimeMins", "JobMins", "TurnaroundDays",
           "ReportTurnaroundMins", "ReportTurnaroundHrs", "InferredAddendumCount", "AssignedReadOccurrenceCount"}
UTC = {"FinalizedAtUTC", "OriginalSigningUTC"}
DATES = {"FinalizedAtPacific", "SigningPacific", "Study", "Obs", "Sched", "Report", "StudyRaw", "StudyDay", "ReportDay"}
BOOL = {"AssignmentComparable", "PilotExport"}


class StageError(ValueError):
    """Controlled error without source identifiers or payload values."""


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _hmac(key, value):
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def init_sqlite(path):
    path = Path(path)
    # Exclusive creation avoids applying a schema to an existing store.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA.read_text().replace("NVARCHAR(MAX)", "TEXT"))


def connect_sqlite(path, readonly=False):
    uri = Path(path).resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rw")
    db = sqlite3.connect(uri, uri=True, timeout=15)
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _manifest(meta, data):
    try:
        if not isinstance(meta, dict) or set(meta) != {"schema_version", "issuer", "start", "end",
                "generated_at", "rows", "sha256", "complete_window"}:
            raise ValueError
        if (meta["schema_version"] != "historical-v1" or meta["complete_window"] is not True
                or type(meta["rows"]) is not int or meta["rows"] <= 0
                or not isinstance(meta["issuer"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", meta["issuer"])
                or not HEX.fullmatch(meta["sha256"]) or meta["sha256"] != _digest(data)):
            raise ValueError
        start, end = date.fromisoformat(meta["start"]), date.fromisoformat(meta["end"])
        if start.isoformat() != meta["start"] or end.isoformat() != meta["end"] or start > end:
            raise ValueError
        time = datetime.fromisoformat(meta["generated_at"])
        if time.utcoffset() is None or time.utcoffset().total_seconds() != 0:
            raise ValueError
        return {**meta, "generated_at": time.astimezone(timezone.utc).isoformat(timespec="microseconds")}
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise StageError("Invalid historical manifest, declared coverage or checksum.") from None


def _policy(policy, key, issuer):
    if (not isinstance(key, bytes) or len(key) < 32 or not isinstance(policy, dict)
            or policy.get("reporting_basis") != "historical_completed"
            or policy.get("confirmed_single_issuer_historical_completed") is not True
            or policy.get("confirmed_radiologist_is_signer") is not True
            or policy.get("staging_issuer") != issuer):
        raise StageError("Confirm historical issuer, attribution and a persistent staging key.")
    approved = {k: v for k, v in policy.items() if k not in {"allow_synthetic_csv_upload", "table", "staging_issuer"}}
    return _hmac(key, "historical-v1:policy:" + _json([issuer, approved]))


def _payload(row, key, issuer):
    item = {}
    for name, value in row.items():
        if pd.isna(value):
            item[name] = None
        elif name in NUMERIC:
            item[name] = float(value)
        elif name in DATES | UTC:
            item[name] = value.isoformat()
        elif name in BOOL:
            item[name] = bool(value)
        else:
            item[name] = str(value)
    exam_key = _hmac(key, "historical-v1:exam:" + _json([issuer, item["AccessionNumber"]]))
    item["AccessionNumber"] = exam_key
    return exam_key, item


def _frame(payloads):
    rows = pd.DataFrame(payloads)
    for field in DATES:
        rows[field] = pd.to_datetime(rows[field], format="mixed", errors="raise")
    for field in UTC:
        rows[field] = pd.to_datetime(rows[field], format="mixed", utc=True, errors="raise")
    for field in NUMERIC:
        rows[field] = pd.to_numeric(rows[field], errors="raise").astype("Float64")
    for field in BOOL:
        rows[field] = rows[field].astype("boolean")
    for field in set(rows) - NUMERIC - DATES - UTC - BOOL:
        rows[field] = rows[field].astype("string")
    rows.attrs["reporting_basis"] = "historical_completed"
    return rows


def _totals(payloads):
    counts = {}
    for item in payloads:
        month = item["ReportDay"][:7]
        r = counts.setdefault(month, {"month": month, "exams": 0, "wu": None, "wrvu": None,
                                      "wu_present": 0, "wrvu_present": 0})
        r["exams"] += 1
        for label, field in (("wu", "WorkUnits"), ("wrvu", "WorkRVU")):
            if item[field] is not None:
                r[label] = (r[label] or 0) + item[field]
                r[label + "_present"] += 1
    return [counts[k] for k in sorted(counts)]


def _lock(cur):
    cur.execute("UPDATE hs_state SET active_release=active_release WHERE singleton=1")
    state = cur.execute("SELECT active_release, policy_seal FROM hs_state WHERE singleton=1").fetchone()
    if not state:
        raise StageError("Historical staging store not initialized.")
    return tuple(state)


def _members(cur, release):
    if not release:
        return {}
    return {k: (v, json.loads(payload), code) for k, v, payload, code in cur.execute(
        "SELECT m.exam_key,m.version_id,v.payload,m.known_code_digest FROM hs_member m JOIN hs_version v "
        "ON v.exam_key=m.exam_key AND v.version_id=m.version_id WHERE m.release_id=?", (release,)).fetchall()}


def _event(cur, release, action, operator):
    if not isinstance(operator, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", operator):
        raise StageError("Use an approved pseudonymous operator ID.")
    cur.execute("INSERT INTO hs_event VALUES (?,?,?,?,?)", (uuid4().hex, release, action, operator, _now()))


def stage(db, data, manifest, policy, key, operator):
    """Validate and save one candidate; return aggregate-only preview. No activation."""
    meta = _manifest(manifest, data)
    seal = _policy(policy, key, meta["issuer"])
    try:
        frame = pilot.load_csv_bytes(data, policy)
    except pilot.PilotValidationError as exc:
        raise StageError(str(exc)) from None
    info = frame.attrs["import_diagnostics"]
    if info["input_rows"] != meta["rows"] or info["excluded_rows"]:
        raise StageError("Manifest row count mismatch or withheld completion evidence; resolve before staging.")
    if not frame["ReportDay"].between(pd.Timestamp(meta["start"]), pd.Timestamp(meta["end"])).all():
        raise StageError("Original report day outside declared window.")
    incoming = dict(_payload(row, key, meta["issuer"]) for row in frame.to_dict("records"))
    candidate = uuid4().hex
    token = _digest(_json([meta["issuer"], meta["start"], meta["end"], meta["sha256"], meta["generated_at"]]).encode())
    try:
        cur = db.cursor()
        active, stored_seal = _lock(cur)
        if stored_seal is not None and stored_seal != seal:
            raise StageError("Staging issuer, policy or key differs from the initialized store.")
        replay = cur.execute("SELECT release_id, summary, status FROM hs_release WHERE import_token=?", (token,)).fetchone()
        if replay:
            db.rollback()
            return {"release_id": replay[0], "status": "replay", "existing_status": replay[2], **json.loads(replay[1])}
        high = cur.execute("SELECT MAX(generated_at) FROM hs_release WHERE status='promoted'").fetchone()[0]
        if high is not None and meta["generated_at"] <= high:
            raise StageError("Source generation is not newer than the last promoted generation.")
        latest = cur.execute("SELECT release_id FROM hs_release WHERE status='promoted' ORDER BY generated_at DESC").fetchone()
        if latest and latest[0] != active:
            raise StageError("Restore the newest promoted release before staging additional history.")
        old = _members(cur, active)
        within = lambda p: meta["start"] <= p["ReportDay"][:10] <= meta["end"]
        if any(within(p) and k not in incoming for k, (_, p, _) in old.items()):
            raise StageError("Known exams missing from declared complete window; reconcile before promotion.")
        merged = dict(old)
        new = corrected = unchanged = 0
        changed_fields = {}
        versions = []
        existing_versions = {tuple(r) for r in cur.execute("SELECT exam_key,version_id FROM hs_version").fetchall()}
        for k, p in incoming.items():
            prior = old.get(k)
            code = _digest(p["ExamCode"].encode()) if p["ExamCode"] else None
            if prior:
                prev = prior[1]
                if prior[2] and code and prior[2] != code:
                    raise StageError("ExamCode conflict for a known accession; reconcile before promotion.")
                if not within(prev):
                    raise StageError("Existing exam's prior report date is outside this correction window.")
                code = code or prior[2]
                if prev == p:
                    unchanged += 1
                    continue
                corrected += 1
                for f in p:
                    if p[f] != prev.get(f):
                        changed_fields[f] = changed_fields.get(f, 0) + 1
            else:
                new += 1
            version = _digest(_json(p).encode())
            if (k, version) not in existing_versions:
                versions.append((k, version, _json(p)))
            merged[k] = (version, p, code)
        summary = {"new": new, "corrected": corrected, "unchanged": unchanged,
                   "retained_outside_window": len(old.keys() - incoming.keys()),
                   "input_rows": len(incoming), "release_rows": len(merged),
                   "changed_fields": changed_fields, "source_window": _totals(incoming.values()),
                   "candidate_window": _totals(p for _, p, _ in merged.values() if within(p)),
                   "release_months": _totals(p for _, p, _ in merged.values()),
                   "import_diagnostics": info}
        cur.execute("INSERT INTO hs_release VALUES (?,?,?,?,?,?,?,?,?)",
                    (candidate, active, token, meta["generated_at"], meta["start"], meta["end"],
                     "staged", _json(meta), _json(summary)))
        if versions:
            cur.executemany("INSERT INTO hs_version VALUES (?,?,?)", versions)
        cur.executemany("INSERT INTO hs_member VALUES (?,?,?,?)", [(candidate, k, v, code) for k, (v, _, code) in merged.items()])
        if stored_seal is None:
            cur.execute("UPDATE hs_state SET policy_seal=? WHERE singleton=1", (seal,))
        _event(cur, candidate, "stage", operator)
        db.commit()
        return {"release_id": candidate, "status": "staged", **summary}
    except Exception:
        db.rollback()
        raise


def promote(db, release, operator):
    """CAS against preview parent; no implicit promotion on replay."""
    try:
        cur = db.cursor()
        active, _ = _lock(cur)
        row = cur.execute("SELECT parent_id,status,generated_at FROM hs_release WHERE release_id=?", (release,)).fetchone()
        high = cur.execute("SELECT MAX(generated_at) FROM hs_release WHERE status='promoted'").fetchone()[0]
        if not row or row[1] != "staged" or row[0] != active or (high and row[2] <= high):
            raise StageError("Candidate is not staged, is stale, or its parent changed. Revalidate a fresh export.")
        cur.execute("UPDATE hs_release SET status='promoted' WHERE release_id=?", (release,))
        cur.execute("UPDATE hs_state SET active_release=? WHERE singleton=1", (release,))
        _event(cur, release, "promote", operator)
        db.commit()
    except Exception:
        db.rollback()
        raise


def activate(db, release, operator):
    """Explicit rollback/restore of a previously promoted immutable release."""
    try:
        cur = db.cursor()
        _lock(cur)
        if not cur.execute("SELECT 1 FROM hs_release WHERE release_id=? AND status='promoted'", (release,)).fetchone():
            raise StageError("Only a previously promoted release can be activated.")
        cur.execute("UPDATE hs_state SET active_release=? WHERE singleton=1", (release,))
        _event(cur, release, "activate", operator)
        db.commit()
    except Exception:
        db.rollback()
        raise


def history(db):
    cur = db.cursor()
    active = cur.execute("SELECT active_release FROM hs_state WHERE singleton=1").fetchone()[0]
    return [{"release_id": r[0], "parent_id": r[1], "status": r[2], "generated_at": r[3],
             "window_start": r[4], "window_end": r[5], "active": r[0] == active,
             "input_rows": json.loads(r[6])["input_rows"], "release_rows": json.loads(r[6])["release_rows"]}
            for r in cur.execute("SELECT release_id,parent_id,status,generated_at,window_start,window_end,summary "
                                 "FROM hs_release ORDER BY generated_at DESC").fetchall()]


def preview(db, release):
    row = db.cursor().execute("SELECT summary,status FROM hs_release WHERE release_id=?", (release,)).fetchone()
    if not row:
        raise StageError("Unknown staging candidate.")
    return {"release_id": release, "status": row[1], **json.loads(row[0])}


def active_rows(db):
    cur = db.cursor()
    active = cur.execute("SELECT active_release FROM hs_state WHERE singleton=1").fetchone()[0]
    if not active:
        raise StageError("No promoted historical release.")
    rows = _frame([p for _, p, _ in _members(cur, active).values()])
    rows.attrs["import_diagnostics"] = preview(db, active)["import_diagnostics"]
    rows.attrs["stage_release"] = active
    return rows


def connect_isolated_sqlserver():
    """Explicit operator-only connection for a separately provisioned synthetic stage."""
    import pyodbc
    dsn = os.environ.get("RAD_DATA_STAGE_DSN")
    if not dsn:
        raise StageError("Set the dedicated synthetic staging DSN.")
    db = pyodbc.connect(dsn, timeout=10, autocommit=False)
    try:
        if db.cursor().execute("SELECT DB_NAME()").fetchone()[0] != "RadDataHistoricalStage":
            raise StageError("The database must be the separate RadDataHistoricalStage synthetic database.")
        db.rollback()
        return db
    except Exception:
        db.close()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--db", help="isolated synthetic SQLite store")
    target.add_argument("--sqlserver", action="store_true", help="dedicated synthetic SQL Server staging DSN")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    p = sub.add_parser("stage")
    p.add_argument("config")
    p.add_argument("manifest")
    p.add_argument("csv")
    p.add_argument("--operator", required=True)
    for command in ("promote", "activate"):
        p = sub.add_parser(command)
        p.add_argument("release")
        p.add_argument("--operator", required=True)
    p = sub.add_parser("preview")
    p.add_argument("release")
    sub.add_parser("history")
    args = parser.parse_args()
    if os.environ.get("RAD_DATA_ENV", "demo") != "demo":
        parser.error("Historical staging CLI is synthetic-only; production is unchanged.")
    try:
        if args.command == "init":
            if args.sqlserver:
                raise StageError("Have the DBA provision the new synthetic SQL Server staging schema separately.")
            init_sqlite(args.db)
            return 0
        with closing(connect_isolated_sqlserver() if args.sqlserver else connect_sqlite(args.db, args.command in {"history", "preview"})) as db:
            if args.command == "stage":
                cfg = json.loads(Path(args.config).read_text())
                if cfg.get("environment") != "demo" or cfg.get("demo") is not True:
                    raise StageError("Only isolated synthetic configuration is supported.")
                result = stage(db, Path(args.csv).read_bytes(), json.loads(Path(args.manifest).read_text()),
                               cfg["pilot_export"], os.environ.get("RAD_DATA_STAGE_KEY", "").encode(), args.operator)
                print(json.dumps(result, indent=2))
            elif args.command in {"promote", "activate"}:
                (promote if args.command == "promote" else activate)(db, args.release, args.operator)
                print("Release activated.")
            else:
                print(json.dumps(history(db) if args.command == "history" else preview(db, args.release), indent=2))
        return 0
    except Exception as exc:
        print(str(exc) if isinstance(exc, StageError) else "Historical staging operation failed.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
