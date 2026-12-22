"""Build dated rad-cycle releases using radfetch's PHP cache."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


CYCLE = ("AccessionNumber", "SignedBy", "Modality", "ExamCode", "ExamDesc", "DictationDate",
         "CreateReadDurationSecs", "CreateReadDurationMins")
COLUMNS = ("cpt", "modality", "facility", "examcode", "examdescription", "radiologist", "accessionnumber",
           "observationdatetime", "reportdate", "reportyearmonth", "CreateReadDurationSecs",
           "CreateReadDurationMins", "WorkRVU", "ExamValue")
NUMERIC = frozenset(COLUMNS[10:])
PAGES = {
    "completed": ("completed", "completed_detail", ("accession", "examcode", "observationdatetime", "reportdate", "examvalue")),
    "assigned_read": ("assigned", "assigned_detail", ("accession", "examcode", "facility")),
    "rotations": ("rotations", "rotations_detail", ("accession", "examcode", "facility")),
    "read_validation": ("validation", "read_validation", ("accession", "code", "facility")),
}
PHI = {"mrn": "drop", "accession": "keep"}
OK = ("ok", "empty")
CPT = re.compile(r"^(?:[0-9]{5}|[0-9]{4}[FTU])(?![0-9])")
PACIFIC = ZoneInfo("America/Los_Angeles")


class InputError(ValueError):
    pass


def text(value):
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def key(value):
    return " ".join((text(value) or "").upper().split())


def accession_key(value):
    return (text(value) or "").upper()


def number(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def clock_day(value):
    value = text(value)
    if value:
        token = re.split(r"[ T]", value, maxsplit=1)[0]
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y%m%d"):
            try:
                return datetime.strptime(token, fmt).date()
            except ValueError:
                continue
    return None


def fields_at(obj, allowed, name):
    if not isinstance(obj, dict):
        raise InputError(f"{name} must be an object")
    if unknown := sorted(set(obj) - set(allowed)):
        raise InputError(f"{name} has unknown key(s): {', '.join(unknown)}")


def json_object(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise InputError(f"duplicate config key: {name}")
        obj[name] = value
    return obj


def config(path, fetcher):
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=json_object)
    except json.JSONDecodeError as exc:
        raise InputError(f"{path}: invalid JSON at line {exc.lineno}, column {exc.colno}") from exc
    fields_at(cfg, ("root", "rad_cycle", "seed_cache", "workunit_lookup", "exam_reference",
                    "auth", "domain", "throttle_seconds", "max_consecutive_errors", "pages"), "config")
    base = path.resolve().parent

    def location(name, default=None, required=False, directory=None):
        value = cfg.get(name, default)
        if value is None and not required:
            return None
        if not isinstance(value, str) or not value.strip():
            raise InputError(f"config.{name} needs a path")
        try:
            result = (base / os.path.expandvars(os.path.expanduser(value))).resolve()
        except ValueError as exc:
            raise InputError(f"config.{name} is not a valid path") from exc
        if directory is True and result.exists() and not result.is_dir():
            raise InputError(f"config.{name} is not a directory: {result}")
        if directory is False and not result.is_file():
            raise InputError(f"config.{name} file not found: {result}")
        return result

    cfg["root"] = location("root", "radfetch-data", required=True, directory=True)
    for name in ("rad_cycle", "workunit_lookup", "exam_reference"):
        cfg[name] = location(name, required=True, directory=False)
    cfg["seed_cache"] = location("seed_cache", directory=False)
    for folder in ("inbox", "inbox/cycle", "inbox/reference", "state", "releases"):
        p = cfg["root"] / folder
        if p.exists() and not p.is_dir():
            raise InputError(f"expected a directory: {p}")
    cfg.setdefault("auth", "ntlm")
    cfg.setdefault("domain", "")
    cfg.setdefault("throttle_seconds", 1.5)
    cfg.setdefault("max_consecutive_errors", 5)
    if cfg["auth"] not in ("ntlm", "negotiate"):
        raise InputError("config.auth must be ntlm or negotiate")
    if not isinstance(cfg["domain"], str):
        raise InputError("config.domain must be text")
    delay = cfg["throttle_seconds"]
    if type(delay) not in (int, float) or not math.isfinite(delay) or delay < 0:
        raise InputError("config.throttle_seconds must be a nonnegative number")
    limit = cfg["max_consecutive_errors"]
    if type(limit) is not int or limit < 1:
        raise InputError("config.max_consecutive_errors must be a positive integer")

    pages = cfg.get("pages", {})
    fields_at(pages, PAGES, "config.pages")
    for name, (kind, table, _) in PAGES.items():
        page = pages.setdefault(name, {})
        label = f"config.pages.{name}"
        fields_at(page, ("url", "date_param", "verify_column"), label)
        for field in ("url", "date_param", "verify_column"):
            if field in page and page[field] is not None and not isinstance(page[field], str):
                raise InputError(f"{label}.{field} must be text")
            page[field] = text(page.get(field))
        if page["url"]:
            try:
                url = urlsplit(page["url"])
                valid = url.scheme in ("http", "https") and url.hostname and not (url.username or url.password)
            except ValueError:
                valid = False
            if not valid:
                raise InputError(f"{label}.url must be an HTTP(S) URL without embedded credentials")
        verification = page["verify_column"] or fetcher.SCHEMAS[table].date_col or "ReportDate"
        if verification not in fetcher.SCHEMAS[table].headers:
            raise InputError(f"{label}.verify_column {verification!r} is not a column of {table}")
        page.update(kind=kind, verify_date=True, verify_column=verification)
    cfg["pages"] = pages
    cfg["output_directory"] = str(cfg["root"] / "state")
    cfg["phi"] = PHI.copy()
    return cfg


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def require_columns(columns, required, label):
    if missing := sorted(set(required) - set(columns)):
        raise InputError(f"{label}: missing column(s) {', '.join(missing)}")
    named_columns = [column for column in columns if column not in (None, "")]
    if len(named_columns) != len(set(named_columns)):
        raise InputError(f"{label}: duplicate column names")


def table_columns(db, table, columns, label):
    available = [row[1] for row in db.execute(f"PRAGMA table_info({quote(table)})")]
    if not available:
        raise InputError(f"{label}: missing SQLite table {table}")
    require_columns(available, columns, f"{label} table {table}")


@contextmanager
def readonly(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        try:
            yield db
        except sqlite3.Error as exc:
            raise InputError(f"{path}: cannot read SQLite database ({exc})") from exc


def read_csv(path, columns):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, strict=True)
        try:
            require_columns(reader.fieldnames or [], columns, str(path))
            for row in reader:
                if None in row or any(row[name] is None for name in columns):
                    raise InputError(f"{path}: malformed CSV row ending at line {reader.line_num}")
                yield tuple(row[name] for name in columns)
        except (csv.Error, UnicodeError) as exc:
            raise InputError(f"{path}: invalid CSV near line {reader.line_num} ({type(exc).__name__})") from exc


def read_cycle(path):
    with readonly(path) as db:
        table_columns(db, "radcycle", CYCLE, path)
        yield from db.execute(f"SELECT {', '.join(map(quote, CYCLE))} FROM radcycle")


def read_workunits(path):
    try:
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            if "Sheet1" not in book.sheetnames:
                raise InputError(f"{path}: missing workbook sheet Sheet1")
            rows = book["Sheet1"].values
            columns = tuple(next(rows, ()))
            required = ("exam", "modality", "wu")
            require_columns(columns, required, f"{path} sheet Sheet1")
            positions = [columns.index(name) for name in required]
            return [tuple(row[i] if i < len(row) else None for i in positions) for row in rows]
        finally:
            book.close()
    except InputError:
        raise
    except (OSError, ValueError, KeyError, RuntimeError, SyntaxError, zipfile.BadZipFile, InvalidFileException) as exc:
        raise InputError(f"{path}: cannot read work-unit workbook ({type(exc).__name__})") from exc


def fingerprint(path, role):
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    result = {"role": role, "file": path.name, "sha256": digest}
    wal = path.with_name(path.name + "-wal")
    if path.suffix == ".db" and wal.is_file():
        with wal.open("rb") as handle:
            result["wal_sha256"] = hashlib.file_digest(handle, "sha256").hexdigest()
    return result


def cycle_rows(cfg, inputs):
    path = cfg["rad_cycle"]
    inputs.append(fingerprint(path, "rad_cycle"))
    yield from read_cycle(path)
    for path in sorted((cfg["root"] / "inbox" / "cycle").glob("*.csv")):
        inputs.append(fingerprint(path, "cycle_csv"))
        yield from read_csv(path, CYCLE)


def cache_manifest(path):
    if path is None:
        return {}
    if not path.is_file():
        raise InputError(f"cache is not a file: {path}")
    with readonly(path) as db:
        table_columns(db, "meta", ("key", "value"), path)
        meta = dict(db.execute("SELECT key, value FROM meta WHERE key IN ('scope', 'phi', 'salt')"))
        try:
            good = meta.get("scope") == "group" and json.loads(meta.get("phi", "null")) == PHI and meta.get("salt")
        except (TypeError, ValueError):
            good = False
        if not good:
            raise InputError(f"{path}: cache must be group scope with retained accession and dropped MRN")
        table_columns(db, "manifest", ("page", "day", "status", "fetched_at", "n_seen", "n_kept",
                                        "n_summary", "sha256", "note"), path)
        for _, table, columns in PAGES.values():
            table_columns(db, table, ("page", "page_date", "row_key", "fetched_at", *columns), path)
        allowed = {"ok", "empty", "error", "mismatch", "partial"}
        manifest = {}
        for page, day, status in db.execute("SELECT page, day, status FROM manifest"):
            if page not in PAGES:
                continue
            if status not in allowed or clock_day(day) is None or clock_day(day).isoformat() != day:
                raise InputError(f"{path}: invalid manifest date or status for page {page}")
            if (page, day) in manifest:
                raise InputError(f"{path}: duplicate manifest entry for page {page}")
            manifest[page, day] = status
        return manifest


@dataclass
class Preflight:
    rows: list
    days: list
    workunits: list
    references: list
    inputs: list
    initial_cache: Path | None
    coverage: dict
    invalid_cycle_dates: int


def coverage(cfg, days, manifest):
    report = {}
    for name, page in cfg["pages"].items():
        statuses = defaultdict(list)
        for day in days:
            tag = day.isoformat()
            statuses[manifest.get((name, tag), "missing")].append(tag)
        report[name] = {
            "ready_for_backfill": bool(page["url"] and page["date_param"]),
            "missing_settings": [field for field in ("url", "date_param") if not page[field]],
            "ok": len(statuses["ok"]),
            "empty": len(statuses["empty"]),
            "missing": statuses["missing"],
            "error": statuses["error"],
            "mismatch": statuses["mismatch"],
            "partial": statuses["partial"],
        }
    return report


def preflight(cfg, args, fetcher):
    inputs = []
    rows = list(cycle_rows(cfg, inputs))
    dates = [day for row in rows if (day := clock_day(row[5])) is not None]
    if not rows or (not dates and not (args.date_from and args.date_to)):
        raise InputError("rad_cycle needs exam rows and usable DictationDate values to infer the fetch window")
    start = args.date_from or min(dates)
    end = args.date_to or max(dates)
    if start > end or end > datetime.now(PACIFIC).date():
        raise InputError("fetch dates must be in order and end no later than today (America/Los_Angeles)")
    days = list(fetcher.daterange(start, end))
    refs = cfg["exam_reference"]
    workbook = cfg["workunit_lookup"]
    inputs.extend((fingerprint(refs, "exam_reference"), fingerprint(workbook, "workunit_lookup")))
    references = list(read_csv(refs, ("ExamCode", "CPT", "WorkRVU", "WorkUnits")))
    workunits = read_workunits(workbook)
    cache = Path(cfg["output_directory"]) / "radfetch_group.db"
    initial = cache if cache.exists() else cfg["seed_cache"]
    if initial is not None and initial != cache:
        inputs.append(fingerprint(initial, "seed_cache"))
    manifest = cache_manifest(initial)
    return Preflight(rows, days, workunits, references, inputs, initial, coverage(cfg, days, manifest),
                     len(rows) - len(dates))


def has_gaps(info):
    return any(info[state] for state in ("missing", "error", "mismatch", "partial"))


def describe_check(check):
    print(f"Fetch window: {check.days[0]} through {check.days[-1]}")
    for page, info in check.coverage.items():
        print(f"{page}: ok={info['ok']}, verified empty={info['empty']}")
        for status in ("missing", "error", "mismatch", "partial"):
            if info[status]:
                print(f"  {status}: {', '.join(info[status])}")
        if has_gaps(info) and info["missing_settings"]:
            print(f"  historical backfill needs: {', '.join(info['missing_settings'])}")
    if check.invalid_cycle_dates:
        print(f"Cycle rows with unusable DictationDate: {check.invalid_cycle_dates}")


def cache_rows(path, page):
    if path is None:
        return
    _, table, names = PAGES[page]
    cols = ", ".join(f"d.{quote(name)}" for name in names)
    with readonly(path) as db:
        yield from db.execute(
            f"SELECT {cols} FROM {quote(table)} AS d JOIN manifest AS m ON d.page=m.page AND d.page_date=m.day "
            "WHERE d.page=? AND m.status='ok'", (page,)
        )


def index_pacs(path, name):
    result = defaultdict(set)
    for accession, code, *values in cache_rows(path, name):
        identity = accession_key(accession)
        if not identity:
            continue
        if name == "completed":
            obs, report, value = values
            day = clock_day(report)
            payload = text(obs) if clock_day(obs) else None, day.isoformat() if day else None, number(value)
        else:
            facility = key(values[0])
            if not facility:
                continue
            payload = (facility,)
        result[identity].add((key(code), payload))
    return result


def match(index, accession, code):
    candidates = index.get(accession, set())
    exact = {payload for candidate, payload in candidates if code and candidate == code}
    if len(exact) == 1:
        return "exact_code", next(iter(exact))
    if not exact and len(candidates) == 1:
        candidate, payload = next(iter(candidates))
        return ("code_disagreement" if code and candidate and code != candidate else "accession_only"), payload
    return ("ambiguous" if candidates else "unmatched"), None


def values_by_key(rows, key_for, value_for):
    result = defaultdict(set)
    invalid = 0
    for row in rows:
        identity, raw = key_for(row), value_for(row)
        if not identity or text(raw) is None:
            continue
        value = number(raw)
        if value is None:
            invalid += 1
        else:
            result[identity].add(value)
    return result, invalid


def unique(values):
    return next(iter(values)) if len(values) == 1 else None


def build_rows(check, cache):
    indexes = {name: index_pacs(cache, name) for name in PAGES}
    ref_cpt = defaultdict(set)
    for code, cpt, _, _ in check.references:
        if key(code) and CPT.fullmatch(key(cpt)):
            ref_cpt[key(code)].add(key(cpt))
    ref_rvu, invalid_rvu = values_by_key(check.references, lambda row: key(row[0]), lambda row: row[2])
    ref_wu, invalid_wu = values_by_key(check.references, lambda row: key(row[0]), lambda row: row[3])
    book_wu, invalid_book = values_by_key(check.workunits,
                                         lambda row: (key(row[0]), key(row[1])) if all(map(key, row[:2])) else None,
                                         lambda row: row[2])
    methods_available = ("exact_code", "accession_only", "code_disagreement", "ambiguous", "unmatched")
    matches = {name: Counter(dict.fromkeys(methods_available, 0)) for name in PAGES}
    by_code = defaultdict(Counter)
    stats = Counter()
    codes = Counter()
    accession_counts = Counter()
    records = []
    seen = set()
    for raw in check.rows:
        accession, reader, modality, code, desc, dictation = map(text, raw[:6])
        secs, mins = map(number, raw[6:])
        source = (accession, reader, modality, code, desc, text(dictation),
                  secs if secs is not None else text(raw[6]), mins if mins is not None else text(raw[7]))
        label = code or "(missing exam code)"
        if source in seen:
            stats["duplicates_removed"] += 1
            codes[label] += 1
            continue
        seen.add(source)
        identity, normalized_code = accession_key(accession), key(code)
        if identity:
            accession_counts[identity] += 1
        stats["invalid_duration_cells"] += sum(v is None and text(raw[i]) is not None
                                                for i, v in ((6, secs), (7, mins)))
        candidate = {}
        methods = {}
        for name, index in indexes.items():
            method, candidate[name] = match(index, identity, normalized_code)
            methods[name] = method
            matches[name][method] += 1
        if methods["completed"] in ("ambiguous", "unmatched", "code_disagreement"):
            by_code[methods["completed"]][label] += 1
        obs, report_date, exam_value = candidate["completed"] or (None, None, None)

        facilities = {name: payload[0] for name, payload in candidate.items()
                      if name != "completed" and payload is not None}
        facility_values = set(facilities.values())
        conflict = len(facility_values) > 1 or any(methods[name] == "ambiguous" for name in PAGES if name != "completed")
        if conflict:
            by_code["facility_conflict"][label] += 1
        facility = facilities.get("assigned_read")
        if not facility and not conflict:
            facility = unique(facility_values)
        if facility:
            stats["facility_from_assigned_read" if "assigned_read" in facilities else "facility_from_fallback"] += 1
        else:
            by_code["facility_missing"][label] += 1

        cpt_prefix = CPT.match(normalized_code)
        cpt_refs = ref_cpt.get(normalized_code, ())
        rvu_refs = ref_rvu.get(normalized_code, ())
        cpt = cpt_prefix.group() if cpt_prefix else unique(cpt_refs)
        if len(cpt_refs) > 1 or (cpt_prefix and cpt_refs and set(cpt_refs) != {cpt}):
            by_code["cpt_reference_disagreement"][label] += 1
        if not cpt:
            by_code["cpt_unresolved"][label] += 1
        if len(rvu_refs) > 1:
            by_code["rvu_reference_conflict"][label] += 1
        wrvu = unique(rvu_refs)
        if wrvu is not None:
            stats["work_rvu_from_reference"] += 1
        wu_values = book_wu.get((key(desc), key(modality)), ())
        if exam_value is None:
            exam_value = unique(wu_values)
            if len(wu_values) > 1:
                by_code["workbook_conflict"][label] += 1
            if exam_value is not None:
                stats["exam_value_from_workbook"] += 1
        else:
            stats["exam_value_from_pacs"] += 1
        csv_values = ref_wu.get(normalized_code, ())
        if len(csv_values) > 1 or (csv_values and exam_value is not None and
                                  not any(math.isclose(value, exam_value, rel_tol=1e-9, abs_tol=1e-9)
                                          for value in csv_values)):
            by_code["work_units_csv_disagreement"][label] += 1
        records.append((cpt, modality, facility, code, desc, reader, accession, obs, report_date,
                        report_date[:7] if report_date else None, secs, mins, wrvu, exam_value))
    quality = {
        "source_rows": len(check.rows),
        "output_rows": len(records),
        "duplicates_removed": stats.pop("duplicates_removed", 0),
        "duplicates_by_exam_code": dict(codes),
        "repeated_accessions": sum(count > 1 for count in accession_counts.values()),
        "rows_with_repeated_accessions": sum(count for count in accession_counts.values() if count > 1),
        "matches_by_page": {name: dict(counts) for name, counts in matches.items()},
        "issues_by_exam_code": {issue: dict(counts) for issue, counts in by_code.items()},
        "empty_by_column": {name: sum(row[i] is None for row in records) for i, name in enumerate(COLUMNS)},
        "enrichment_counts": dict(stats),
        "invalid_cycle_dates": check.invalid_cycle_dates,
        "invalid_reference_values": {"workbook_wu": invalid_book, "csv_work_rvu": invalid_rvu, "csv_work_units": invalid_wu},
    }
    return records, quality


@contextmanager
def run_lock(state):
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(state / "run-lock.db", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise InputError("another release run is using this state directory") from exc
            raise
        yield


def seed_once(cache, seed):
    if cache.exists() or seed is None:
        return
    with tempfile.TemporaryDirectory(prefix=".seed-", dir=cache.parent) as staging:
        target = Path(staging) / cache.name
        with readonly(seed) as source, closing(sqlite3.connect(target)) as db:
            source.backup(db)
        target.chmod(0o600)
        os.rename(target, cache)


def fetch_missing(cfg, check, args, fetcher, cache):
    manifest = cache_manifest(cache if cache.exists() else None)
    tasks = [
        (name, day) for name, page in cfg["pages"].items() if page["url"] and page["date_param"]
        for day in check.days if manifest.get((name, day.isoformat())) not in OK
    ]
    result = {"planned": len(tasks), "attempted": 0, "outcomes": {}, "stop_reason": None}
    if not tasks:
        return result
    if not args.confirm_group:
        try:
            confirmed = input("Confirm authorized storage of group radiology data. Type GROUP to proceed: ") == "GROUP"
        except EOFError:
            confirmed = False
        if not confirmed:
            result["stop_reason"] = "group fetch authorization was not confirmed"
            return result

    outcomes = Counter()
    try:
        with fetcher.make_session(cfg) as session:
            con, salt = fetcher.open_db(cfg, "group")
            with closing(con):
                cache.chmod(0o600)
                ctx = fetcher.Ctx(salt=salt, phi=cfg["phi"], release=True)
                consecutive = 0
                for name, day in tasks:
                    if result["attempted"]:
                        fetcher.time.sleep(cfg["throttle_seconds"] + fetcher.random.uniform(0, 0.5))
                    result["attempted"] += 1
                    status = fetcher.pull_day(con, session, name, cfg["pages"][name], day, ctx)
                    outcomes[status] += 1
                    consecutive = 0 if status in OK else consecutive + 1
                    if consecutive >= cfg["max_consecutive_errors"]:
                        result["stop_reason"] = "consecutive fetch failure limit reached"
                        break
    except fetcher.AuthError:
        result["stop_reason"] = "PHP authentication rejected"
    except (ImportError, SystemExit):
        result["stop_reason"] = "authentication could not be initialized"
    except KeyboardInterrupt:
        result["stop_reason"] = "fetch interrupted"
    result["outcomes"] = dict(outcomes)
    return result


def write_json(path, payload):
    path.write_text(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")


def config_snapshot(cfg, path):
    snapshot = {name: cfg[name].name if cfg[name] else None
                for name in ("rad_cycle", "seed_cache", "workunit_lookup", "exam_reference")}
    snapshot.update(
        config_file=path.name, auth=cfg["auth"], throttle_seconds=cfg["throttle_seconds"],
        max_consecutive_errors=cfg["max_consecutive_errors"], phi=cfg["phi"],
        pages={name: {"historical_url_configured": bool(page["url"]), "date_param": page["date_param"],
                      "verify_column": page["verify_column"]} for name, page in cfg["pages"].items()},
    )
    return snapshot


def write_db(path, records, quality):
    column_sql = ", ".join(f"{quote(name)} {'REAL' if name in NUMERIC else 'TEXT'}" for name in COLUMNS)
    placeholders = ", ".join("?" for _ in COLUMNS)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"CREATE TABLE exams ({column_sql})")
        db.executemany(f"INSERT INTO exams VALUES ({placeholders})", records)
        columns = tuple(row[1] for row in db.execute("PRAGMA table_info(exams)"))
        count = db.execute("SELECT COUNT(*) FROM exams").fetchone()[0]
        if (columns != COLUMNS or count != quality["output_rows"] or
                count + quality["duplicates_removed"] != quality["source_rows"] or
                db.execute("PRAGMA quick_check").fetchone()[0] != "ok"):
            raise InputError("built database failed schema, integrity or row-count checks")


def release_path(parent, stamp, extension=""):
    path = parent / f"{stamp}{extension}"
    suffix = 2
    while path.exists():
        path = parent / f"{stamp}_{suffix}{extension}"
        suffix += 1
    return path


def publish(cfg, stamp, path, report, records, quality):
    releases = cfg["root"] / "releases"
    releases.mkdir(parents=True, exist_ok=True, mode=0o700)
    final = release_path(releases, stamp)
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=releases) as stage:
        stage = Path(stage)
        write_db(stage / "rad_data.db", records, quality)
        write_json(stage / "config.json", config_snapshot(cfg, path))
        write_json(stage / f"report-{final.name}.json", report)
        os.rename(stage, final)
    return final


def save_failure(state, stamp, report):
    failures = state / "failures"
    failures.mkdir(exist_ok=True, mode=0o700)
    final = release_path(failures, stamp, ".json")
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=failures) as staging:
        tmp = Path(staging) / final.name
        write_json(tmp, report)
        os.rename(tmp, final)
    print(f"Release stopped. Report: {final}", file=sys.stderr)


def run(cfg, cfg_path, config_input, args, fetcher):
    state = Path(cfg["output_directory"])
    with run_lock(state):
        check = preflight(cfg, args, fetcher)
        describe_check(check)
        for folder in ("cycle", "reference"):
            (cfg["root"] / "inbox" / folder).mkdir(parents=True, exist_ok=True, mode=0o700)
        cache = state / "radfetch_group.db"
        seed_once(cache, check.initial_cache if check.initial_cache != cache else None)
        fetch = fetch_missing(cfg, check, args, fetcher, cache)
        used_cache = cache if cache.exists() else None
        after = coverage(cfg, check.days, cache_manifest(used_cache))
        incomplete = has_gaps(after["completed"])
        now = datetime.now(PACIFIC)
        stamp = now.strftime("%Y-%m-%d_%H%M%S")
        inputs = [config_input, *check.inputs]
        if used_cache:
            inputs.append(fingerprint(used_cache, "pacs_cache"))
        report = {
            "generated_at": now.isoformat(timespec="seconds"),
            "fetch_window": {"from": check.days[0].isoformat(), "to": check.days[-1].isoformat()},
            "coverage_before": check.coverage, "coverage_after": after, "fetch": fetch,
            "inputs": inputs, "completed_coverage_incomplete": incomplete,
            "allow_incomplete": args.allow_incomplete,
        }
        interrupted = fetch["stop_reason"] == "fetch interrupted"
        if interrupted or (incomplete and not args.allow_incomplete):
            report["status"] = "failed"
            report["reason"] = "fetch interrupted" if interrupted else "completed-report coverage is incomplete"
            save_failure(state, stamp, report)
            return 130 if interrupted else 2

        records, quality = build_rows(check, used_cache)
        report.update(status="incomplete" if incomplete else "complete", quality=quality)
        final = publish(cfg, stamp, cfg_path, report, records, quality)
        print(f"Published {report['status']} release with {quality['output_rows']:,} exams: {final}")
        return 0


def run_command(args, path, fetcher):
    path = path.resolve()
    try:
        config_input = fingerprint(path, "config")
        cfg = config(path, fetcher)
        if args.cmd == "check":
            describe_check(preflight(cfg, args, fetcher))
            return 0
        return run(cfg, path, config_input, args, fetcher)
    except (InputError, OSError, sqlite3.Error, csv.Error, UnicodeError) as exc:
        print(f"{args.cmd}: {exc}", file=sys.stderr)
        return 1
