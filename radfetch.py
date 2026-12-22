#!/usr/bin/env python3
"""radfetch - read-only pull of the internal PHP/SQL Server radiology reports into a local SQLite file for rad-data.

Forked from radaudit. Raw report tables are kept per day (lossless); `build` then writes the one-table, 16-column
exams database that the rad-data prototype reads. Group scope is the intended use.

Commands
  probe   fetch ONE date, print structure/counts only (no row values), store nothing
  fetch   backfill a date range into a local SQLite file (resumable, throttled)
  status  show coverage: what was pulled, gaps, failures, possible retention limit
  export  write CSV or XLSX (with Info, Coverage, Summary and Reconciliation sheets)
  build   write the rad-data exams database (one table, 16 columns) from the fetched tables
  check   validate release inputs and list historical fetch gaps without network access
  run     backfill missing days and publish a dated rad-cycle release

Safety defaults: read-only requests, one request at a time with a delay, abort on
401/403 (avoids account lockout), no raw HTML kept, MRN dropped at ingest, group
scope needs explicit confirmation, logs contain counts and statuses only.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import sqlite3
import sys
import time
import warnings
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

VERSION = "2.0"
log = logging.getLogger("radfetch")
warnings.filterwarnings("ignore", category=UserWarning)

XLSX_MAX_ROWS = 1_048_000
PHI_COLS = {"MRN": "mrn", "Accession": "accession"}
OK_STATES = ("ok", "empty")

# --------------------------------------------------------------------------
# Table schemas (matched by header signature, never by position)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Schema:
    name: str
    kind: str
    headers: tuple
    signature: frozenset
    numeric: frozenset = frozenset()
    stamps: frozenset = frozenset()
    person_col: str | None = None
    date_col: str | None = None
    is_summary: bool = False
    pairs: frozenset = frozenset()  # headers whose cell reads "exams - total value" (e.g. "57 - 275.26")

    def dbcols(self) -> list:
        """(database column, SQL type, label used in frames/exports) for every stored column, in header order.
        A pair header stores two columns: the exam count under col(h) and the total value under col(h)_wu."""
        out = []
        for h in self.headers:
            if h in self.pairs:
                out += [(col(h), "REAL", f"{h} (exams)"), (f"{col(h)}_wu", "REAL", f"{h} (WU)")]
            else:
                out.append((col(h), "REAL" if h in self.numeric else "TEXT", h))
        return out


_MODS = ("CR", "CT", "DEXA", "IR", "MR", "MG", "NM", "PT", "RF", "US")
_CS = (("ReportDate", "Radiologist")
       + tuple(f"{m} ({u})" for m in _MODS for u in ("WU", "AMT"))
       + ("Total Assigned (WU)", "Total (WU)", "Total (AMT)"))
_CD = ("ObservationDateTime", "ReportDate", "MRN", "Accession", "ExamCode",
       "ExamDescription", "Modality", "ExamAmt", "ExamValue", "Radiologist", "Assignment", "IsMinor")
_AS = ("Assignment", "CR", "CT", "DEXA", "IR", "MG", "MR", "NM", "PT", "RF", "US", "Total")
_AD = ("StatusTime", "CurrentStatus", "Assignment", "Reservation", "StudyDate",
       "SignedDateTime", "ReportDate", "Facility", "MRN", "Accession", "ExamCode",
       "ExamDescription", "Modality", "ReadBy", "WorkUnits")

_RV = ("ValidationReason", "ObservationDateTime", "ReportDate", "StudyDate", "Assignment", "MRN", "Accession",
       "Facility", "Code", "Description", "Modality", "ExamAmt", "Radiologist")
_NW = ("ExamCode", "ExamDescription", "Modality", "StudyCount")
_RS = ("Facility", "CR", "CT", "DEXA", "IR", "MG", "MR", "PT", "RF", "US", "StudyCount")
_RD = ("StatusTime", "CurrentStatus", "Assignment", "Reservation", "StudyDate", "ObservationDateTime", "ReportDate",
       "Facility", "MRN", "Accession", "ExamCode", "ExamDescription", "Modality", "ReadBy")

SCHEMAS = {s.name: s for s in (
    Schema("completed_summary", "completed", _CS,
           frozenset({"ReportDate", "Radiologist", "Total (WU)"}),
           numeric=frozenset(_CS[2:]), stamps=frozenset({"ReportDate"}),
           person_col="Radiologist", date_col="ReportDate", is_summary=True),
    Schema("completed_detail", "completed", _CD,
           frozenset({"ObservationDateTime", "Accession", "ExamValue"}),
           numeric=frozenset({"ExamAmt", "ExamValue"}),
           stamps=frozenset({"ObservationDateTime", "ReportDate"}),
           person_col="Radiologist", date_col="ReportDate"),
    Schema("assigned_summary", "assigned", _AS,
           frozenset({"Assignment", "Total", "CT"}),
           numeric=frozenset(_AS[1:]), pairs=frozenset(_AS[1:]), person_col="Assignment", is_summary=True),
    Schema("assigned_detail", "assigned", _AD,
           frozenset({"StatusTime", "CurrentStatus", "WorkUnits"}),
           numeric=frozenset({"WorkUnits"}),
           stamps=frozenset({"StatusTime", "StudyDate", "SignedDateTime", "ReportDate"}),
           person_col="Assignment"),
    Schema("read_validation", "validation", _RV,
           frozenset({"ValidationReason", "Accession", "Radiologist"}),
           numeric=frozenset({"ExamAmt"}), stamps=frozenset({"ObservationDateTime", "ReportDate", "StudyDate"}),
           person_col="Radiologist", date_col="ReportDate"),
    Schema("exams_without_wu", "nowu", _NW,
           frozenset({"ExamCode", "ExamDescription", "StudyCount"}), numeric=frozenset({"StudyCount"})),
    Schema("rotations_summary", "rotations", _RS,
           frozenset({"Facility", "StudyCount", "CT"}), numeric=frozenset(_RS[1:]), is_summary=True),
    Schema("rotations_detail", "rotations", _RD,
           frozenset({"ObservationDateTime", "CurrentStatus", "ReadBy"}),
           stamps=frozenset({"StatusTime", "StudyDate", "ObservationDateTime", "ReportDate"}), person_col="Assignment"),
)}
KINDS = sorted({s.kind for s in SCHEMAS.values()})


def col(h: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", h.lower()).strip("_")


class SchemaDrift(Exception):
    pass


class AuthError(Exception):
    pass


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def to_num(s: str):
    s = (s or "").strip().replace(",", "").replace("$", "")
    if s in ("", "-", "\u2014"):
        return None
    neg = s.startswith("(") and s.endswith(")")
    v = float(s.strip("()").rstrip("%"))
    return -v if neg else v


_PAIR = re.compile(r"^\s*([\d,]+)\s*[-\u2013\u2014]\s*(-?\(?\$?[\d,]*\.?\d+\)?)\s*$")


def to_pair(s: str):
    """'57 - 275.26' -> (57.0, 275.26): exams read, total exam value. Blank or '-' -> (None, None). Anything else raises ValueError."""
    s = (s or "").strip()
    if s in ("", "-", "\u2014"):
        return None, None
    m = _PAIR.match(s)
    if not m:
        raise ValueError(s)
    return float(m.group(1).replace(",", "")), to_num(m.group(2))


def norm_dt(s: str):
    s = (s or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?(\.\d+)?", s):   # a time with no date: keep as text, never invent today's date
        return s
    if re.fullmatch(r"\d{8}", s):                              # StudyDate comes as YYYYMMDD
        try:
            return datetime.strptime(s, "%Y%m%d").strftime("%Y-%m-%d")
        except ValueError:
            return s
    ts = pd.to_datetime(s, errors="coerce")
    if pd.isna(ts):
        return s
    return ts.strftime("%Y-%m-%d %H:%M:%S") if re.search(r"\d:\d", s) else ts.strftime("%Y-%m-%d")


def iso_day(s: str):
    v = norm_dt(s)
    return v[:10] if v and re.match(r"^\d{4}-\d{2}-\d{2}", v) else None


def tokens(s: str) -> frozenset:
    return frozenset(re.findall(r"[a-z0-9]+", (s or "").lower()))


def pseudo(v: str, salt: str) -> str:
    return hmac.new(salt.encode(), v.strip().encode(), hashlib.sha256).hexdigest()[:16]


def offset_buckets(values: list, day: date) -> dict:
    """How far each date lies before the requested day. Counts only, so probe never prints a row value."""
    c = dict(same=0, d1_3=0, d4_30=0, older=0, later=0, unparseable=0, blank=0)
    for v in values:
        if not (v or "").strip():
            c["blank"] += 1
            continue
        iso = iso_day(v)
        if iso is None:
            c["unparseable"] += 1
            continue
        k = (day - date.fromisoformat(iso)).days
        c["same" if k == 0 else "later" if k < 0 else "d1_3" if k <= 3 else "d4_30" if k <= 30 else "older"] += 1
    return c


def parse_day(s: str) -> date:
    for f in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), f).date()
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"bad date {s!r}; use MM/DD/YYYY or YYYY-MM-DD")


def parse_last(s: str) -> tuple[int, str]:
    m = re.fullmatch(r"(\d+)\s*([dwmy])", s.strip().lower())
    if not m or int(m.group(1)) < 1:
        raise argparse.ArgumentTypeError("use --last like 3d, 1w, 1m, 1y or 365d (d=days, w=weeks, m=months, y=years)")
    return int(m.group(1)), m.group(2)


def resolve_range(last, date_from, date_to, today: date):
    """Window ending today (inclusive). 3d = today and the 2 days before; 1m/1y = calendar-aware."""
    if last:
        if date_from or date_to:
            raise SystemExit("Use either --last or --from/--to, not both.")
        n, unit = last
        if unit == "d":
            start = today - timedelta(days=n - 1)
        elif unit == "w":
            start = today - timedelta(days=7 * n - 1)
        else:
            off = pd.DateOffset(months=n) if unit == "m" else pd.DateOffset(years=n)
            start = (pd.Timestamp(today) - off).date() + timedelta(days=1)
        return start, today
    start = date_from or today - timedelta(days=365)
    end = date_to or today
    if start > end:
        raise SystemExit("--from is after --to")
    return start, end


def daterange(a: date, b: date):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)


def ranges(days: list[date]) -> list[str]:
    out, days = [], sorted(days)
    i = 0
    while i < len(days):
        j = i
        while j + 1 < len(days) and days[j + 1] == days[j] + timedelta(days=1):
            j += 1
        out.append(days[i].isoformat() if i == j else f"{days[i]}..{days[j]}")
        i = j + 1
    return out


def csv_safe(df: pd.DataFrame) -> pd.DataFrame:
    """Neutralise spreadsheet formula injection in text cells."""
    df = df.copy()
    for c in df.columns:
        if not pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_bool_dtype(df[c]):
            df[c] = df[c].map(lambda v: "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v)
    return df


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------


def _no_dupes(pairs):
    seen = set()
    for k, _ in pairs:
        if k in seen:
            raise ValueError(f"config has duplicate key '{k}' (JSON silently keeps only the last one). Remove the extra line.")
        seen.add(k)
    return dict(pairs)


def load_config(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"Config not found: {p}. Copy config.example.json to config.json and edit it.")
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"), object_pairs_hook=_no_dupes)
    except json.JSONDecodeError as e:
        raise SystemExit(f"config is not valid JSON: {e}")
    except ValueError as e:
        raise SystemExit(str(e))
    out = cfg.get("output_directory")
    if not out:
        raise SystemExit("config: output_directory is required (an approved, encrypted location).")
    risky = [w for w in ("desktop", "downloads", "onedrive", "dropbox", "google drive") if w in str(out).lower()]
    if risky and not cfg.get("allow_unsafe_output_dir"):
        raise SystemExit(f"config: output_directory looks like a synced/unsecured folder ({risky[0]}). "
                         "Choose an approved encrypted location (or set allow_unsafe_output_dir=true if IT approves).")
    od = Path(os.path.expandvars(os.path.expanduser(str(out))))
    if not od.is_absolute():            # relative paths are anchored to the config file, never the current folder
        od = p.resolve().parent / od
    cfg["output_directory"] = str(od)
    cfg.setdefault("auth", "negotiate")
    cfg.setdefault("domain", "")
    cfg.setdefault("throttle_seconds", 1.5)
    cfg.setdefault("refresh_days", 2)
    cfg.setdefault("max_consecutive_errors", 5)
    cfg.setdefault("me_names", [])
    phi = {"mrn": "drop", "accession": "keep"}   # rad-data has no MRN column; the accession stays so the build can check duplicates
    phi.update(cfg.get("phi", {}))
    for k, v in phi.items():
        if v not in ("keep", "hash", "drop"):
            raise SystemExit(f"config: phi.{k} must be keep, hash or drop")
    cfg["phi"] = phi
    em = {"source_page": "completed", "radiologist": "Radiologist", "assigned_to": "Assignment", "facility": None,
          "study": None, "report": "ReportDate", "observation": "ObservationDateTime", "scheduled": None,
          "workunits": "ExamValue",
          # joins fill a still-empty exam column from another fetched page, matched on accession; earlier entries win
          "joins": []}   # e.g. {"target": "Facility", "page": "rotations", "column": "Facility"}
    em.update(cfg.get("exams_map") or {})
    for j in em["joins"]:
        if not {"target", "page", "column"} <= set(j) or j["target"] not in JOIN_TARGETS:
            raise SystemExit(f"config: exams_map.joins entries need target ({', '.join(JOIN_TARGETS)}), page and column: {j}")
    cfg["exams_map"] = em
    fl = {"path": "", "accession": "AccessionNumber", "examcode": "ExamCode",
          "fill": ["JobTimeSecs", "JobTimeMins", "WorkRVU", "ScheduledDateTime", "StudyDateTime", "ObservationDateTime"], "columns": {}}
    fl.update(cfg.get("fluency") or {})
    bad = [t for t in fl["fill"] if t not in FLUENCY_TARGETS]
    if bad:
        raise SystemExit(f"config: fluency.fill has unknown column(s) {bad}; choose from {', '.join(FLUENCY_TARGETS)}")
    cfg["fluency"] = fl
    rf = {"path": "", "key": "ExamCode", "fill": {"WorkRVU": "WorkRVU", "WorkUnits": "WorkUnits"}}
    rf.update(cfg.get("reference") or {})
    badr = [t for t in rf["fill"] if t not in REFERENCE_TARGETS]
    if badr:
        raise SystemExit(f"config: reference.fill has unknown column(s) {badr}; choose from {', '.join(REFERENCE_TARGETS)}")
    cfg["reference"] = rf
    pages = cfg.get("pages") or {}
    if not pages:
        raise SystemExit("config: 'pages' is required (see config.example.json).")
    for n, pg in pages.items():
        if pg.get("kind") not in KINDS:
            raise SystemExit(f"config: page '{n}' needs kind ({'|'.join(KINDS)}). The url may stay blank until it is known.")
        vc = pg.get("verify_column")
        if vc is not None and vc not in {h for sc in SCHEMAS.values() if sc.kind == pg["kind"] for h in sc.headers}:
            raise SystemExit(f"config: page '{n}' verify_column {vc!r} is not a column of its tables.")
        sf = pg.get("scope_filter")
        if sf is not None:
            modes = [k for k in ("equals", "contains") if k in sf]
            vals = sf.get(modes[0]) if len(modes) == 1 else None
            vals = [vals] if isinstance(vals, str) else (vals or [])
            vals = [str(x).strip() for x in vals]
            valid = {h for sc in SCHEMAS.values() if sc.kind == pg["kind"] for h in sc.headers}
            if len(modes) != 1 or sf.get("column") not in valid or not vals or any(not x for x in vals):
                raise SystemExit(f"config: page '{n}' scope_filter needs a valid column, exactly one of "
                                 "'equals' or 'contains', and a non-empty list of non-blank text.")
            pg["scope_filter"] = {"column": sf["column"], modes[0]: vals}
    return cfg


def setup_logging(cfg: dict):
    out = Path(cfg["output_directory"])
    out.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(out / "radfetch.log", encoding="utf-8")):
        h.setFormatter(fmt)
        root.addHandler(h)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------


@dataclass
class Ctx:
    salt: str
    phi: dict
    me: set | None = None
    filters: dict = field(default_factory=dict)
    release: bool = False


def open_db(cfg: dict, scope: str, create: bool = True):
    out = Path(cfg["output_directory"])
    dbp = out / f"radfetch_{scope}.db"
    if not create and not dbp.exists():
        raise SystemExit(f"No database at {dbp}\n"
                         f"Run 'fetch --scope {scope}' first, or you are in/pointing at the wrong place "
                         "(check output_directory in config; to find old databases: dir /s radfetch_*.db).")
    out.mkdir(parents=True, exist_ok=True)
    log.info("Database: %s", dbp)
    con = sqlite3.connect(dbp)
    con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    con.execute("""CREATE TABLE IF NOT EXISTS manifest(
        page TEXT, day TEXT, status TEXT, fetched_at TEXT, n_seen INT, n_kept INT,
        n_summary INT, sha256 TEXT, note TEXT, PRIMARY KEY(page, day))""")
    for s in SCHEMAS.values():
        cols = ", ".join(f'"{c}" {t}' for c, t, _ in s.dbcols())
        con.execute(f"""CREATE TABLE IF NOT EXISTS {s.name}(
            page TEXT, page_date TEXT, row_key TEXT, fetched_at TEXT, {cols},
            PRIMARY KEY(page, page_date, row_key))""")
    for s in SCHEMAS.values():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({s.name})")}
        for c, t, _ in s.dbcols():
            if c not in have:
                con.execute(f'ALTER TABLE {s.name} ADD COLUMN "{c}" {t}')
    meta = dict(con.execute("SELECT key, value FROM meta"))
    phi = json.dumps(cfg["phi"], sort_keys=True)
    if "salt" not in meta:
        meta = {"salt": secrets.token_hex(16), "phi": phi, "scope": scope, "created": datetime.now().isoformat(timespec="seconds")}
        con.executemany("INSERT INTO meta VALUES(?,?)", meta.items())
    else:
        try:
            same_phi = json.loads(meta.get("phi", "null")) == cfg["phi"]
        except (TypeError, ValueError):
            same_phi = False
        if not same_phi:
            con.close()
            raise SystemExit("config phi settings differ from those used when this database was created. "
                             "Changing them would leave mixed data. Use a new output directory or delete the old database.")
    con.commit()
    return con, meta["salt"]


def save_manifest(con, page, day, status, now, n_seen=0, n_kept=0, n_summary=0, sha=None, note=""):
    con.execute("INSERT OR REPLACE INTO manifest VALUES(?,?,?,?,?,?,?,?,?)",
                (page, day.isoformat() if isinstance(day, date) else day, status, now, n_seen, n_kept, n_summary, sha, note[:500]))
    con.commit()


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


@dataclass
class Parsed:
    status: str = "ok"
    note: str = ""
    tables: dict = field(default_factory=dict)
    malformed: int = 0
    footers: int = 0
    missing: list = field(default_factory=list)
    other_dates: int = 0
    unparsed_dates: int = 0


def _rows(table) -> list[list[str]]:
    out = []
    for tr in table.find_all("tr"):
        if tr.find_parent("table") is not table:
            continue  # belongs to a nested table
        row = []
        for c in tr.find_all(["td", "th"], recursive=False):
            row.append(" ".join(c.get_text(" ", strip=True).split()))
            try:
                span = int(c.get("colspan", 1) or 1)
            except ValueError:
                span = 1
            row.extend([""] * (span - 1))
        out.append(row)
    return out


def describe_html(html: str) -> list[str]:
    """Structure summary for diagnosing unrecognised pages. Prints a header row only when every cell is a <th>."""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True)[:80] if soup.title else "(none)"
    tables = soup.find_all("table")
    out = [f"  title: {title}",
           f"  tables={len(tables)} forms={len(soup.find_all('form'))} iframes={len(soup.find_all('iframe'))} "
           f"scripts={len(soup.find_all('script'))} chars={len(html):,}"]
    for i, t in enumerate(tables[:8], 1):
        rows = _rows(t)
        first = t.find("tr")
        cells = first.find_all(["td", "th"], recursive=False) if first else []
        if cells and all(c.name == "th" for c in cells):
            head = [" ".join(c.get_text(" ", strip=True).split()) for c in cells][:20]
            out.append(f"  table {i}: {len(rows)} rows; headers: {head}")
        else:
            out.append(f"  table {i}: {len(rows)} rows; first row is not a <th> header row (not shown)")
    return out


def parse_page(html: str, kind: str, day: date, verify_date: bool = True, verify_column: str | None = None) -> Parsed:
    p = Parsed()
    soup = BeautifulSoup(html, "html.parser")
    wanted = {n: s for n, s in SCHEMAS.items() if s.kind == kind}
    try:
        for table in soup.find_all("table"):
            rows = _rows(table)
            if not rows:
                continue
            headers = rows[0]
            for name, s in wanted.items():
                if not s.signature <= set(headers):
                    continue
                if len(set(headers)) != len(headers) or set(headers) != set(s.headers):
                    miss = sorted(set(s.headers) - set(headers))
                    extra = sorted(set(headers) - set(s.headers))
                    raise SchemaDrift(f"{name}: missing {miss} extra {extra}")
                for r in rows[1:]:
                    if not any(r):
                        continue
                    if s.is_summary and r and r[0].strip().lower() in ("total", "totals", "grand total"):
                        p.footers += 1
                        continue
                    if len(r) != len(headers):
                        p.malformed += 1
                        continue
                    p.tables.setdefault(name, []).append(dict(zip(headers, r)))
                p.tables.setdefault(name, [])
                break
    except SchemaDrift as e:
        p.status, p.note = "error", f"schema drift: {e}"
        return p
    if not p.tables:
        p.status, p.note = "error", "no recognized tables (login page, error page or layout change?)"
        return p
    p.missing = [n for n in wanted if n not in p.tables]
    if verify_date:
        want = day.isoformat()
        checked = 0
        for n, rows in p.tables.items():
            dc = verify_column if verify_column in SCHEMAS[n].headers else SCHEMAS[n].date_col
            if not dc:
                continue
            checked += len(rows)
            for r in rows:
                d = iso_day(r[dc])
                if d is None:
                    p.unparsed_dates += 1
                elif d != want:
                    p.other_dates += 1
        if p.other_dates:
            p.status = "mismatch"
            p.note = (f"{p.other_dates} of {checked} rows dated other than requested day in {verify_column or 'the date column'} "
                      "(server ignored or reinterpreted the date; set verify_column or verify_date=false for this page)")
            return p
    total = sum(len(r) for r in p.tables.values())
    notes = []
    if p.malformed:
        notes.append(f"{p.malformed} malformed rows skipped")
    if p.unparsed_dates:
        notes.append(f"{p.unparsed_dates} unparseable dates")
    if p.footers:
        notes.append(f"{p.footers} footer rows skipped")
    if p.missing and total:
        notes.append(f"missing tables {p.missing}")
    p.note = "; ".join(notes)
    if total == 0:
        p.status = "empty"
    elif p.malformed or p.unparsed_dates or (p.missing and total):
        p.status = "partial"
    return p


# --------------------------------------------------------------------------
# Network
# --------------------------------------------------------------------------


def make_auth(cfg: dict):
    mode = cfg["auth"].lower()
    if mode == "negotiate":
        try:
            from requests_negotiate_sspi import HttpNegotiateAuth
        except ImportError:
            raise SystemExit("auth=negotiate needs Windows and 'pip install requests-negotiate-sspi'. "
                             "Otherwise set auth to 'ntlm' in config.")
        return HttpNegotiateAuth()
    if mode == "ntlm":
        from requests_ntlm import HttpNtlmAuth
        user = getpass.getuser()
        full = f"{cfg['domain']}\\{user}" if cfg["domain"] else user
        pwd = getpass.getpass(f"Password for {full}: ")
        if not pwd:
            raise SystemExit("Empty password.")
        return HttpNtlmAuth(full, pwd)
    raise SystemExit("config: auth must be 'negotiate' or 'ntlm'.")


def make_session(cfg: dict) -> requests.Session:
    s = requests.Session()
    retry = Retry(total=3, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=frozenset({"GET", "POST"}), respect_retry_after_header=True)
    ad = HTTPAdapter(max_retries=retry)
    s.mount("http://", ad)
    s.mount("https://", ad)
    s.auth = make_auth(cfg)
    s.headers["User-Agent"] = f"radfetch/{VERSION} (read-only report pull)"
    return s


def fetch_html(session, page: dict, day: date) -> str:
    t = (5, 60)
    if page.get("date_param"):
        r = session.post(page["url"], data={page["date_param"]: day.strftime("%m/%d/%Y")}, timeout=t)
    else:
        r = session.get(page["url"], timeout=t)
    if r.status_code in (401, 403):
        raise AuthError(f"HTTP {r.status_code}")
    r.raise_for_status()
    return r.text


# --------------------------------------------------------------------------
# Storing one day
# --------------------------------------------------------------------------


def convert(s: Schema, r: dict, ctx: Ctx):
    out, bad = [], 0
    for h in s.headers:
        v = r[h].strip()
        if h in PHI_COLS:
            mode = ctx.phi[PHI_COLS[h]]
            v = None if (mode == "drop" or not v) else (pseudo(v, ctx.salt) if mode == "hash" else v)
        elif h in s.pairs:
            try:
                n, w = to_pair(v)
            except ValueError:
                n = w = None
                bad += 1
            out += [n, w]
            continue
        elif h in s.numeric:
            try:
                v = to_num(v)
            except ValueError:
                v, bad = None, bad + 1
        elif h in s.stamps:
            if ctx.release and h == "ObservationDateTime" and re.search(r"\d:\d", v) and iso_day(v):
                stamp = pd.to_datetime(v, errors="coerce")
                v = stamp.isoformat(sep=" ") if pd.notna(stamp) else norm_dt(v)
            else:
                v = norm_dt(v)
        elif h == "IsMinor":
            k = v.lower()
            v = ("Yes" if k in ("yes", "y", "true", "1") else "No" if k in ("no", "n", "false", "0") else v or None)
            bad += v is None and bool(r[h].strip())
        else:
            v = v or None
        out.append(v)
    return out, bad


def scope_rows(s: Schema, rows: list, ctx: Ctx, page_name: str) -> list:
    """Scope 'me': the page's scope_filter (equals/contains, case-insensitive) if set, else exact match of the
    table's person column (Radiologist, or Assignment = userid) against me_names."""
    if ctx.me is None:
        return rows
    f = ctx.filters.get(page_name)
    if f and f[0] in s.headers:
        column, mode, vals = f
        if mode == "equals":
            return [r for r in rows if r[column].strip().lower() in vals]
        return [r for r in rows if any(x in r[column].lower() for x in vals)]
    if s.person_col:
        return [r for r in rows if tokens(r[s.person_col]) in ctx.me]
    return rows


def store(con, page_name, day: date, p: Parsed, ctx: Ctx, now: str, sha: str) -> str:
    seen = kept = nsum = bad = 0
    with con:
        for name, s in SCHEMAS.items():
            if name not in p.tables and not (name in p.missing):
                continue
            con.execute(f"DELETE FROM {name} WHERE page=? AND page_date=?", (page_name, day.isoformat()))
        for name, rows in p.tables.items():
            s = SCHEMAS[name]
            if not s.is_summary:
                seen += len(rows)
            rows = scope_rows(s, rows, ctx, page_name)
            seq: dict = {}
            names = ", ".join(f'"{c}"' for c, _, _ in s.dbcols())
            marks = ",".join("?" * (4 + len(s.dbcols())))
            for r in rows:
                base = hmac.new(ctx.salt.encode(), "|".join(r[h] for h in s.headers).encode(), hashlib.sha256).hexdigest()[:20]
                n = seq.get(base, 0)
                seq[base] = n + 1
                vals, b = convert(s, r, ctx)
                bad += b
                con.execute(f"INSERT INTO {name}(page, page_date, row_key, fetched_at, {names}) VALUES({marks})",
                            (page_name, day.isoformat(), f"{base}#{n}", now, *vals))
            if s.is_summary:
                nsum += len(rows)
            else:
                kept += len(rows)
        status = "partial" if (bad or p.status == "partial") else p.status
        note = p.note + (f"; {bad} unparseable numeric cells" if bad else "")
        save_manifest(con, page_name, day, status, now, seen, kept, nsum, sha, note.strip("; "))
    return status


def pull_day(con, session, page_name, page, day: date, ctx: Ctx) -> str:
    now = datetime.now().isoformat(timespec="seconds")
    try:
        html = fetch_html(session, page, day)
    except AuthError:
        raise
    except requests.RequestException as e:
        code = getattr(getattr(e, "response", None), "status_code", "")
        save_manifest(con, page_name, day, "error", now, note=f"{type(e).__name__} {code}".strip())
        return "error"
    sha = hashlib.sha256(html.encode("utf-8", "replace")).hexdigest()
    p = parse_page(html, page["kind"], day, page.get("verify_date", True), page.get("verify_column"))
    if ctx.release and p.status in OK_STATES:
        detail = next(s.name for s in SCHEMAS.values() if s.kind == page["kind"] and not s.is_summary)
        if detail not in p.tables:
            p.status, p.note = "partial", "missing detail table"
        elif p.malformed:
            p.status = "partial"
    if p.status in ("error", "mismatch"):
        seen = sum(len(r) for n, r in p.tables.items() if not SCHEMAS[n].is_summary)
        save_manifest(con, page_name, day, p.status, now, n_seen=seen, sha=sha, note=p.note)
        return p.status
    return store(con, page_name, day, p, ctx, now, sha)


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


def make_ctx(cfg, scope, salt) -> Ctx:
    me = None
    if scope == "me":
        names = cfg["me_names"] or [getpass.getuser()]
        if not cfg["me_names"]:
            log.warning("config me_names is empty; falling back to Windows username %r. "
                        "Run 'probe' to see how your name is displayed and set me_names.", names[0])
        me = {tokens(n) for n in names if tokens(n)}
    filters = {}
    if scope == "me":
        for n, pg in cfg["pages"].items():
            f = pg.get("scope_filter")
            if f:
                mode = "equals" if "equals" in f else "contains"
                filters[n] = (f["column"], mode, [x.lower() for x in f[mode]])
    return Ctx(salt=salt, phi=cfg["phi"], me=me, filters=filters)


def build_plan(done: dict, pages: dict, start: date, end: date, today: date, refresh_days: int, refetch: bool):
    cutoff = today - timedelta(days=refresh_days)
    plan = []
    for name, pg in pages.items():
        if pg.get("date_param"):
            for d in daterange(start, end):
                if refetch or done.get((name, d.isoformat())) not in OK_STATES or d >= cutoff:
                    plan.append((name, d))
        else:
            plan.append((name, today))  # live snapshot page
    return plan


def select_pages(cfg, names):
    pages = cfg["pages"]
    if names:
        unknown = [n for n in names if n not in pages]
        if unknown:
            raise SystemExit(f"unknown page(s) {unknown}; configured: {list(pages)}")
        pages = {n: pages[n] for n in names}
    blank = [n for n, p in pages.items() if not p.get("url")]
    if blank:
        log.warning("No url yet for: %s (skipped). Add it to config.json.", ", ".join(blank))
    pages = {n: p for n, p in pages.items() if p.get("url")}
    if not pages:
        raise SystemExit("No page has a url yet. Fill in the url of at least one page in config.json.")
    return pages


def cmd_fetch(args, cfg):
    scope = args.scope
    pages = select_pages(cfg, args.pages)
    today = date.today()
    start, end = resolve_range(args.last, args.date_from, args.date_to, today)
    con, salt = open_db(cfg, scope)
    ctx = make_ctx(cfg, scope, salt)
    done = {(p, d): s for p, d, s in con.execute("SELECT page, day, status FROM manifest")}
    plan = build_plan(done, pages, start, end, today, cfg["refresh_days"], args.refetch)
    est = len(plan) * (cfg["throttle_seconds"] + 1)
    log.info("Plan: %d requests across %d page(s), %s..%s, scope=%s, about %.0f min",
             len(plan), len(pages), start, end, scope, est / 60)
    if args.dry_run or not plan:
        return 0
    if scope == "group" and not args.confirm_group:
        print("\nGROUP scope stores PHI for every radiologist in this group on this machine.\n"
              "Confirm you are authorised to do so and the output location is approved.")
        if input("Type GROUP to continue: ").strip() != "GROUP":
            raise SystemExit("Cancelled.")
    if len(plan) > 60 and not args.yes:
        if input(f"Proceed with {len(plan)} requests? [y/N] ").strip().lower() != "y":
            raise SystemExit("Cancelled.")
    session = make_session(cfg)
    counts: dict = {}
    consecutive = 0
    try:
        for i, (name, d) in enumerate(plan, 1):
            st = pull_day(con, session, name, pages[name], d, ctx)
            counts[st] = counts.get(st, 0) + 1
            consecutive = consecutive + 1 if st in ("error", "mismatch") else 0
            if i % 10 == 0 or st in ("error", "mismatch"):
                log.info("[%d/%d] %s %s -> %s", i, len(plan), name, d, st)
            if consecutive >= cfg["max_consecutive_errors"]:
                log.error("Stopping: %d consecutive failures. Progress is saved; run 'status' and 'probe'.", consecutive)
                return 2
            time.sleep(cfg["throttle_seconds"] + random.uniform(0, 0.5))
    except AuthError as e:
        log.error("Authentication rejected (%s). Stopped immediately to avoid locking the account.", e)
        return 3
    except KeyboardInterrupt:
        log.warning("Interrupted. Progress saved; rerun the same command to resume.")
        return 130
    log.info("Done: %s", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return 0


def cmd_probe(args, cfg):
    page = cfg["pages"].get(args.page) or raise_exit(f"unknown page {args.page}")
    if not page.get("url"):
        raise SystemExit(f"page {args.page} has no url yet. Add it to config.json first.")
    day = args.date
    session = make_session(cfg)
    t0 = time.time()
    try:
        html = fetch_html(session, page, day)
    except AuthError as e:
        raise SystemExit(f"Authentication rejected ({e}). Not retrying.")
    print(f"HTTP ok, {time.time() - t0:.1f}s, {len(html):,} chars")
    p = parse_page(html, page["kind"], day, page.get("verify_date", True), page.get("verify_column"))
    print(f"status would be: {p.status}  {p.note}")
    for name in (n for n, s in SCHEMAS.items() if s.kind == page["kind"]):
        print(f"  {name}: {'rows=' + str(len(p.tables[name])) if name in p.tables else 'NOT FOUND'}")
    if p.malformed or p.footers:
        print(f"  malformed rows={p.malformed}, footer rows={p.footers}")
    for name, rows in p.tables.items():                      # which date column follows the requested day? (counts only)
        for h in (h for h in SCHEMAS[name].headers if h in SCHEMAS[name].stamps):
            b = offset_buckets([r[h] for r in rows], day)
            print(f"  date check {name}.{h}: same day {b['same']}, 1-3 days earlier {b['d1_3']}, 4-30 earlier {b['d4_30']}, "
                  f"over 30 earlier {b['older']}, later {b['later']}, unparseable {b['unparseable']}, blank {b['blank']}")
        if "ReadBy" in SCHEMAS[name].headers:
            rb = [r["ReadBy"].strip() for r in rows]
            vals = sorted({v for v in rb if v})
            print(f"  distinct {name}.ReadBy ({len(vals)}): {vals[:40]}; blank on {sum(not v for v in rb)} of {len(rb)} rows")
    if any(p.tables.values()):
        print("  Set the page's verify_column to the column where every row is on the requested day.")
    for name, rows in p.tables.items():
        pc = SCHEMAS[name].person_col
        if pc:
            vals = sorted({r[pc] for r in rows if r[pc]})
            print(f"  distinct {name}.{pc} ({len(vals)}): {vals[:40]}")
        if "Assignment" in SCHEMAS[name].headers and SCHEMAS[name].person_col != "Assignment":
            av = sorted({r["Assignment"] for r in rows if r["Assignment"]})
            print(f"  distinct {name}.Assignment ({len(av)}): {av[:40]}")
    if p.status == "error" or p.missing:
        print("What the response contains (headers/counts only):")
        for line in describe_html(html):
            print(line)
        if "<table" not in html.lower():
            print("  No <table> in the HTML the script receives. If the browser shows one, the table is probably "
                  "loaded by JavaScript from another URL (check the browser's Network tab) or needs a form submit.")
    print("(no row values other than staff names were printed; nothing was stored)")
    return 0


def raise_exit(msg):
    raise SystemExit(msg)


def cmd_status(args, cfg):
    con, _ = open_db(cfg, args.scope, create=False)
    rows = con.execute("SELECT page, day, status, n_seen, n_kept, note FROM manifest ORDER BY page, day").fetchall()
    if not rows:
        print("Nothing pulled yet.")
        return 0
    for name in sorted({r[0] for r in rows}):
        mine = [r for r in rows if r[0] == name]
        by: dict = {}
        for r in mine:
            by[r[2]] = by.get(r[2], 0) + 1
        days = [date.fromisoformat(r[1]) for r in mine]
        print(f"\n== {name}  {min(days)} .. {max(days)}   " + ", ".join(f"{k}={v}" for k, v in sorted(by.items())))
        if cfg["pages"].get(name, {}).get("date_param"):
            have = set(days)
            gaps = [d for d in daterange(min(days), max(days)) if d not in have]
            if gaps:
                print("   not fetched:", ", ".join(ranges(gaps)))
            ok_days = [date.fromisoformat(r[1]) for r in mine if r[2] == "ok"]
            if ok_days:
                lead = [date.fromisoformat(r[1]) for r in mine if r[2] == "empty" and date.fromisoformat(r[1]) < min(ok_days)]
                if lead:
                    print(f"   {len(lead)} empty day(s) before the first day with data ({min(ok_days)}): "
                          "possible server retention limit (or no activity).")
        seen_days = [r for r in mine if (r[3] or 0) > 0 and r[2] in OK_STATES]   # days that were stored
        zero = [r for r in seen_days if (r[4] or 0) == 0]
        if args.scope == "me" and seen_days and len(zero) == len(seen_days):
            print(f"   WARNING: every day with rows on the page kept 0 after the scope filter ({len(zero)} day(s)). "
                  "me_names / scope_filter probably does not match; run probe to see the exact values.")
        bad = [r for r in mine if r[2] not in OK_STATES]
        for r in bad[:25]:
            print(f"   {r[1]} {r[2]}: {r[5] or ''}")
        if len(bad) > 25:
            print(f"   ... and {len(bad) - 25} more")
    print()
    for n in SCHEMAS:
        print(f"{n}: {con.execute(f'SELECT COUNT(*) FROM {n}').fetchone()[0]:,} rows")
    return 0


# --------------------------------------------------------------------------
# Export
# --------------------------------------------------------------------------


def load_frames(con, start: date, end: date) -> dict:
    frames = {}
    for name, s in SCHEMAS.items():
        cols = ", ".join(f'"{c}" AS "{lab}"' for c, _, lab in s.dbcols())
        frames[name] = pd.read_sql_query(
            f'SELECT page AS "Page", page_date AS "PageDate", fetched_at AS "FetchedAt", {cols} '
            f"FROM {name} WHERE page_date BETWEEN ? AND ? ORDER BY page_date, row_key",
            con, params=(start.isoformat(), end.isoformat()))
    return frames


def coverage_frame(con, cfg, start: date, end: date) -> pd.DataFrame:
    m = {(p, d): (s, n) for p, d, s, n in con.execute("SELECT page, day, status, note FROM manifest")}
    rows = []
    for name, pg in cfg["pages"].items():
        if not pg.get("url"):
            continue
        if not pg.get("date_param"):
            rows += [{"Page": p, "Day": d, "Status": s, "Note": n} for (p, d), (s, n) in sorted(m.items()) if p == name and start.isoformat() <= d <= end.isoformat()]
            continue
        for d in daterange(start, end):
            s, n = m.get((name, d.isoformat()), ("not_fetched", ""))
            rows.append({"Page": name, "Day": d.isoformat(), "Status": s, "Note": n})
    return pd.DataFrame(rows, columns=["Page", "Day", "Status", "Note"])


def reconcile(f: dict):
    cs, cd = f.get("completed_summary"), f.get("completed_detail")
    if cs is None or cd is None or (cs.empty and cd.empty):
        return None
    a = cd.assign(ReportDate=cd["ReportDate"].astype(str).str[:10]).groupby(["ReportDate", "Radiologist"], as_index=False).agg(
        DetailExams=("Modality", "size"), DetailWU=("ExamValue", "sum"), DetailAMT=("ExamAmt", "sum"))
    b = cs.assign(ReportDate=cs["ReportDate"].astype(str).str[:10])[["ReportDate", "Radiologist", "Total (WU)", "Total (AMT)"]]
    m = b.merge(a, on=["ReportDate", "Radiologist"], how="outer", indicator=True)
    m["DiffWU"] = m["Total (WU)"].fillna(0) - m["DetailWU"].fillna(0)
    m["DiffAMT"] = m["Total (AMT)"].fillna(0) - m["DetailAMT"].fillna(0)
    m["Flag"] = (m["DiffWU"].abs() > 0.01) | (m["DiffAMT"].abs() > 0.01) | (m["_merge"] != "both")
    m["_merge"] = m["_merge"].astype(str).map({"both": "both", "left_only": "summary only", "right_only": "detail only"})
    return m.rename(columns={"_merge": "Present in"})


def build_summaries(f: dict) -> dict:
    out = {}
    cs = f.get("completed_summary")
    if cs is not None and not cs.empty:
        d = cs.assign(Month=cs["ReportDate"].astype(str).str[:7])
        out["Summary_Monthly"] = d.groupby(["Month", "Radiologist"], as_index=False)[["Total (WU)", "Total (AMT)"]].sum()
    cd = f.get("completed_detail")
    if cd is not None and not cd.empty:
        d = cd.assign(Month=cd["ReportDate"].astype(str).str[:7])
        out["Summary_Modality"] = d.groupby(["Month", "Modality"], as_index=False).agg(
            Exams=("Modality", "size"), ExamValue=("ExamValue", "sum"), ExamAmt=("ExamAmt", "sum"))
    return out


def export(con, cfg, scope, start: date, end: date, fmt="xlsx", no_detail=False, no_identifiers=False, me_filter=None) -> Path:
    f = load_frames(con, start, end)
    cov = coverage_frame(con, cfg, start, end)
    recon = reconcile(f)
    summaries = build_summaries(f)
    if no_identifiers:
        for n in f:
            f[n] = f[n].drop(columns=[c for c in ("MRN", "Accession") if c in f[n].columns])
    if no_detail:
        f = {n: df for n, df in f.items() if not (n.endswith("_detail") or n == "read_validation")}
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    outdir = Path(cfg["output_directory"]) / "exports"
    outdir.mkdir(parents=True, exist_ok=True)
    nongood = int((~cov["Status"].isin(OK_STATES)).sum()) if not cov.empty else 0
    info = pd.DataFrame([
        ("Tool", f"radfetch {VERSION}"),
        ("Generated", datetime.now().isoformat(timespec="seconds")),
        ("Scope", scope),
        ("Date range", f"{start} to {end}"),
        ("Patient identifiers", "excluded (MRN, Accession removed)" if no_identifiers else f"MRN={cfg['phi']['mrn']}, Accession={cfg['phi']['accession']}"),
        ("Row-level detail", "excluded (aggregates only)" if no_detail else "included"),
        ("Days not ok/empty in range", nongood),
        ("Handling", "Treat as PHI unless identifiers AND row-level data are excluded. Not a formal de-identification."),
        ("Reconciliation", "Assumes ExamValue sums to Total (WU) and ExamAmt to Total (AMT); verify the mapping against a known day."),
    ] + [(f"Rows: {n}", len(df)) for n, df in f.items()], columns=["Item", "Value"])
    extras = {"Coverage": cov, **summaries}
    if recon is not None:
        extras["Reconciliation"] = recon
    base = f"radfetch_{scope}_{start}_{end}_{stamp}"
    if fmt == "csv":
        d = outdir / base
        d.mkdir()
        info.to_csv(d / "info.csv", index=False)
        for n, df in {**extras, **f}.items():
            csv_safe(df).to_csv(d / f"{n.lower()}.csv", index=False, encoding="utf-8-sig")
        return d
    big = [n for n, df in f.items() if len(df) > XLSX_MAX_ROWS]
    if big:
        raise SystemExit(f"{big} exceed Excel's row limit. Use --format csv or --no-detail.")
    path = outdir / f"{base}.xlsx"
    with pd.ExcelWriter(path, engine="openpyxl") as w:
        csv_safe(info).to_excel(w, sheet_name="Info", index=False)
        for n, df in {**extras, **f}.items():
            csv_safe(df).to_excel(w, sheet_name=n[:31], index=False)
        for ws in w.book.worksheets:
            ws.freeze_panes = "A2"
            for c in ws.columns:
                ws.column_dimensions[c[0].column_letter].width = min(40, max(10, len(str(c[0].value or "")) + 2))
    return path


def export_checks(con, cfg, scope: str, start: date, end: date) -> list[str]:
    msgs = []
    s, e = start.isoformat(), end.isoformat()
    for name, pg in cfg["pages"].items():
        if not pg.get("url"):
            continue
        rows = con.execute("SELECT day, status, n_seen, n_kept FROM manifest WHERE page=? ORDER BY day", (name,)).fetchall()
        inr = [r for r in rows if s <= r[0] <= e]
        if not rows:
            msgs.append(f"Page '{name}' has never been fetched into this database. "
                        f"Run: fetch --scope {scope} --pages {name}")
        elif not pg.get("date_param") and not inr:
            msgs.append(f"Page '{name}' is a live snapshot and has none in {start}..{end}; latest stored: {rows[-1][0]}. "
                        "Fetch it, or widen the range to include that date.")
        seen = [r for r in inr if (r[2] or 0) > 0]
        if seen and all((r[3] or 0) == 0 for r in seen):
            msgs.append(f"Page '{name}': the scope filter kept 0 of {sum(r[2] for r in seen)} rows in range. "
                        "Compare me_names / scope_filter with the values 'probe' prints.")
    return msgs


def cmd_export(args, cfg):
    con, _ = open_db(cfg, args.scope, create=False)
    today = date.today()
    start, end = resolve_range(args.last, args.date_from, args.date_to, today)
    path = export(con, cfg, args.scope, start, end, args.format, args.no_detail, args.no_identifiers)
    cov = coverage_frame(con, cfg, start, end)
    bad = cov[~cov["Status"].isin(OK_STATES)]
    if len(bad):
        log.warning("%d page-day(s) in range are not ok/empty (see Coverage). Run 'status'.", len(bad))
    for m in export_checks(con, cfg, args.scope, start, end):
        log.warning(m)
    counts = {n: con.execute(f"SELECT COUNT(*) FROM {n} WHERE page_date BETWEEN ? AND ?",
                             (start.isoformat(), end.isoformat())).fetchone()[0] for n in SCHEMAS}
    log.info("Rows in range: %s", ", ".join(f"{n}={c}" for n, c in counts.items()))
    log.info("Exported: %s", path)
    return 0


# --------------------------------------------------------------------------
# Build: raw report tables -> the one-table exams database rad-data reads
# --------------------------------------------------------------------------

JOIN_TARGETS = ("Modality", "Facility", "ExamCode", "ExamDescription", "Radiologist", "AssignedTo", "ScheduledDateTime",
                "ObservationDateTime", "ReportDate", "StudyDateTime")
DATE_TARGETS = {"ScheduledDateTime", "ObservationDateTime", "ReportDate", "StudyDateTime"}
EXTRA_COLUMNS = ("AssignedTo",)   # who Merge PACS assigned the exam to; rad-data ignores extra columns
EXAMS_COLUMNS = ("CPT", "Modality", "Facility", "ExamCode", "ExamDescription", "Radiologist", "AccessionNumber",
                 "ScheduledDateTime", "ObservationDateTime", "ReportDate", "ReportYearMonth", "JobTimeSecs",
                 "JobTimeMins", "StudyDateTime", "WorkRVU", "WorkUnits")   # same as rad-data localdb.COLUMNS
FLUENCY_TARGETS = ("JobTimeSecs", "JobTimeMins", "WorkRVU", "ScheduledDateTime", "ObservationDateTime", "StudyDateTime", "WorkUnits")
FLUENCY_NUMERIC = {"JobTimeSecs", "JobTimeMins", "WorkRVU", "WorkUnits"}
REFERENCE_TARGETS = ("WorkRVU", "WorkUnits")
_SCI = re.compile(r"^\d(?:\.\d+)?[eE][+-]?\d+$")   # an accession Excel turned into scientific notation
_TZ_TAIL = re.compile(r"\s*(?:Z|[+-]\d{2}(?::?\d{2})?)$")


def _isoish(v):
    """Keep only values that start with a full ISO date (what fetch stored); anything else (time only, text) becomes null."""
    return v if isinstance(v, str) and re.match(r"^\d{4}-\d{2}-\d{2}", v) else None


def build_frame(raw: pd.DataFrame, em: dict) -> pd.DataFrame:
    """Map one detail table (db column names) to the 16 exam columns using exams_map (header names, or null for 'not available')."""
    def pick(header):
        c = col(header) if header else None
        return raw[c] if c in raw.columns else pd.Series([None] * len(raw), index=raw.index, dtype=object)
    code = pick("ExamCode")
    out = pd.DataFrame(index=raw.index)
    cpt = code.astype("string").str.strip().str[:5]       # CPT is the first 5 characters of the exam code
    out["CPT"] = cpt.where(cpt.notna() & cpt.ne(""), None)
    out["Modality"] = pick("Modality")
    out["Facility"] = pick(em.get("facility"))
    out["ExamCode"] = code
    out["ExamDescription"] = pick("ExamDescription")
    out["Radiologist"] = pick(em["radiologist"])
    out["AssignedTo"] = pick(em.get("assigned_to"))
    out["AccessionNumber"] = pick("Accession")
    out["ScheduledDateTime"] = pick(em["scheduled"]).map(_isoish)
    out["ObservationDateTime"] = pick(em.get("observation")).map(_isoish)
    out["ReportDate"] = pick(em["report"]).map(_isoish)
    out["ReportYearMonth"] = out["ReportDate"].map(lambda v: v[:7] if v else None)
    out["JobTimeSecs"] = None      # not in any PHP report; filled from the Fluency extract by build_exams when one is given
    out["JobTimeMins"] = None
    out["StudyDateTime"] = pick(em.get("study")).map(_isoish)
    out["WorkRVU"] = None
    out["WorkUnits"] = pd.to_numeric(pick(em["workunits"]), errors="coerce")
    for c in ("Modality", "Facility", "Radiologist", "AssignedTo", "ExamDescription"):
        out[c] = out[c].map(lambda v: v.strip() if isinstance(v, str) and v.strip() else None)
    return out[list(EXAMS_COLUMNS + EXTRA_COLUMNS)]


def _fl_date(s: pd.Series) -> pd.Series:
    """Fluency date text -> 'YYYY-MM-DD HH:MM:SS' (UTC offset dropped, local wall time kept; M/D/YYYY and M/D/YY read month first)."""
    txt = s.astype("string").str.strip()
    txt = txt.str.replace(r"(\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)\s*(?:Z|[+-]\d{2}(?::?\d{2})?)$", r"\1", regex=True)
    t = pd.to_datetime(txt, errors="coerce", format="mixed")
    return t.dt.strftime("%Y-%m-%d %H:%M:%S").astype(object).where(t.notna(), None)


def _code_key(s: pd.Series) -> pd.Series:
    return s.astype("string").str.upper().str.replace(r"\s+", " ", regex=True).str.strip()


def csv_files(path: str) -> list:
    """One CSV, a folder of CSVs, or a pattern such as D:/data/radcycle*.csv; oldest first (by modified time, then name) so the newest wins."""
    import fnmatch
    p = Path(path)
    if p.is_dir():
        found = [f for f in p.iterdir() if f.is_file() and f.suffix.lower() == ".csv"]
    elif any(ch in p.name for ch in "*?["):                      # pattern in the file name; case-insensitive like Windows
        found = [f for f in p.parent.iterdir() if f.is_file() and fnmatch.fnmatch(f.name.lower(), p.name.lower())] if p.parent.is_dir() else []
    else:
        found = [p] if p.is_file() else []
    if not found:
        raise SystemExit(f"No CSV found for {path}")
    return sorted(found, key=lambda f: (f.stat().st_mtime, f.name.lower()))


def fill_from_reference(ex: pd.DataFrame, rf: dict, path: str) -> dict:
    """Fill still-empty WorkRVU / WorkUnits from a reference CSV keyed on ExamCode (suffix kept: '73060 BIL' is not '73060').
    Blank, '-' and text become empty; 0 is a real value. Never overwrites, never adds exams."""
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"Reference file not found: {p}")
    raw = pd.read_csv(p, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    key = rf.get("key", "ExamCode")
    need = [key, *rf["fill"].values()]
    missing = [c for c in need if c not in raw.columns]
    if missing:
        raise SystemExit(f"Reference file {p.name} has no column(s) {missing}. Its columns: {', '.join(raw.columns)}.")
    raw["_c"] = _code_key(raw[key])
    raw = raw[raw["_c"].notna() & raw["_c"].ne("")]
    exk = _code_key(ex["ExamCode"])
    stats = {"file": p.name, "rows": int(len(raw)), "codes": int(raw["_c"].nunique()), "filled": {}, "was_empty": {}, "conflicts": {},
             "still_empty_codes": {}}
    for tgt, src in rf["fill"].items():
        v = pd.to_numeric(raw[src].str.strip().replace({"": None, "-": None}), errors="coerce")
        d = pd.DataFrame({"c": raw["_c"].values, "v": v.values}).dropna()
        stats["conflicts"][tgt] = int((d.groupby("c")["v"].nunique() > 1).sum())
        look = d.drop_duplicates("c").set_index("c")["v"]
        before = ex[tgt].isna()
        ex[tgt] = pd.to_numeric(ex[tgt], errors="coerce")
        ex[tgt] = ex[tgt].where(ex[tgt].notna(), exk.map(look))
        stats["filled"][tgt] = int((before & ex[tgt].notna()).sum())
        stats["was_empty"][tgt] = int(before.sum())
        stats["still_empty_codes"][tgt] = int(exk[ex[tgt].isna()].nunique())
    return stats


def drop_duplicate_exams(ex: pd.DataFrame):
    """Exact repeats of one exam (same accession, ExamCode, reader, sign time and value) are one exam listed twice: keep the first,
    return the removed rows so they can be stored and reported."""
    key = ["AccessionNumber", "ExamCode", "Radiologist", "ObservationDateTime", "WorkUnits"]
    has = ex["AccessionNumber"].notna()
    dup = has & ex.duplicated(subset=key, keep="first")
    return ex[~dup].reset_index(drop=True), ex[dup][["AccessionNumber", "ExamCode", "Radiologist", "ObservationDateTime", "ReportDate", "WorkUnits"]].reset_index(drop=True)


def fill_from_fluency(ex: pd.DataFrame, fl: dict, path: str) -> dict:
    """Fill still-empty exam columns from the Fluency CSV. Never adds exams: the PHP completed page decides which exams exist.
    Matching: accession + ExamCode first; an exam whose pair is not in the extract falls back to its accession alone, but only when that
    accession appears once in the extract (a repeated accession is ambiguous, so those exams stay empty and are counted).
    A date that has only a day (YYYY-MM-DD) is upgraded to the extract's date-and-time when it is the same day. Returns counts for the log."""
    files = csv_files(path)
    p = files[-1]
    raw = pd.concat([pd.read_csv(f, dtype=str, keep_default_na=False, encoding="utf-8-sig").assign(_file=i) for i, f in enumerate(files)],
                    ignore_index=True)
    cols = {t: fl["columns"].get(t, t) for t in fl["fill"]}
    acc_col, code_col = fl["accession"], fl.get("examcode", "ExamCode")
    missing = [c for c in [acc_col, *cols.values()] if c not in raw.columns]
    if missing:
        raise SystemExit(f"Fluency file {p.name} has no column(s) {missing}. Its columns: {', '.join(raw.columns)}. "
                         "Name them in config.json under fluency.accession / fluency.columns.")
    key = lambda s: s.astype("string").str.strip().str.upper()
    raw["_k"] = key(raw[acc_col])
    raw = raw[raw["_k"].notna() & raw["_k"].ne("")].reset_index(drop=True)
    has_code = code_col in raw.columns and "ExamCode" in ex.columns and ex["ExamCode"].notna().any()
    raw["_kc"] = raw["_k"] + "|" + (_code_key(raw[code_col]).fillna("") if has_code else "")
    n_before = len(raw)
    newest = raw.groupby("_kc")["_file"].transform("max")      # the same exam in several files: the newest file's rows replace the older ones
    raw = raw[raw["_file"] == newest].reset_index(drop=True)
    superseded = n_before - len(raw)
    sci = int(raw[acc_col].astype("string").str.strip().str.match(_SCI).fillna(False).sum())
    cnt = raw.groupby("_k").size()
    dup_acc = set(cnt[cnt > 1].index)
    codes_per = raw[raw["_k"].isin(dup_acc)].groupby("_k")["_kc"].nunique() if dup_acc else pd.Series(dtype=int)
    stats = {"file": p.name if len(files) == 1 else f"{len(files)} files, newest {p.name}", "files": [f.name for f in files],
             "superseded": superseded, "sci_notation": sci, "extract_rows": int(len(raw)), "extract_accessions": int(raw["_k"].nunique()), "duplicate_accessions": len(dup_acc),
             "duplicate_same_exam": int((codes_per == 1).sum()), "duplicate_different_exam": int((codes_per > 1).sum()),
             "filled": {}, "was_empty": {}, "upgraded": {}, "pair_matching": bool(has_code)}
    exk = key(ex["AccessionNumber"])
    exkc = exk + "|" + (_code_key(ex["ExamCode"]).fillna("") if has_code else "")
    pair_ok = exkc.isin(set(raw["_kc"]))
    uniq_ok = exk.isin(set(cnt[cnt == 1].index))
    stats["matched"] = int((pair_ok | uniq_ok).sum())
    stats["ambiguous"] = int((~pair_ok & ~uniq_ok & exk.isin(dup_acc)).sum())     # accession repeated in the extract and no ExamCode pair fits
    stats["unmatched"] = int(len(ex) - stats["matched"] - stats["ambiguous"])
    stats["extract_only"] = int(len(set(raw["_k"]) - set(exk.dropna())))
    for tgt, src in cols.items():
        v = raw[src]
        v = _fl_date(v) if tgt in DATE_TARGETS else pd.to_numeric(v.replace("", None), errors="coerce")
        by_pair = pd.Series(v.values, index=raw["_kc"].values).dropna()
        by_pair = by_pair[~by_pair.index.duplicated(keep="first")]
        by_acc = pd.Series(v.values, index=raw["_k"].values).dropna()
        by_acc = by_acc[by_acc.index.isin(cnt[cnt == 1].index)]
        new = exkc.map(by_pair)
        new = new.where(new.notna(), exk.map(by_acc))
        cur = ex[tgt]
        before = cur.isna()
        ex[tgt] = cur.where(cur.notna(), new)
        stats["filled"][tgt] = int((before & ex[tgt].notna()).sum())
        stats["was_empty"][tgt] = int(before.sum())
        if tgt in DATE_TARGETS:
            day_only = cur.map(lambda x: isinstance(x, str) and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", x)))
            same_day = day_only & new.notna() & (cur.astype("string") == new.astype("string").str[:10])
            ex.loc[same_day, tgt] = new[same_day]
            stats["upgraded"][tgt] = int(same_day.sum())
        if tgt in FLUENCY_NUMERIC:
            ex[tgt] = pd.to_numeric(ex[tgt], errors="coerce")
    if "JobTimeSecs" in cols:
        sec = pd.to_numeric(raw[cols["JobTimeSecs"]].replace("", None), errors="coerce")
        stats["zero_secs"], stats["over_2h"] = int((sec == 0).sum()), int((sec > 7200).sum())
    rc = fl["columns"].get("Radiologist", "Radiologist")
    if rc in raw.columns and (pair_ok | uniq_ok).any():
        who_p = pd.Series(raw[rc].str.strip().str.lower().values, index=raw["_kc"].values)
        who_p = who_p[~who_p.index.duplicated(keep="first")]
        who_a = pd.Series(raw[rc].str.strip().str.lower().values, index=raw["_k"].values)
        who_a = who_a[who_a.index.isin(cnt[cnt == 1].index)]
        theirs = exkc.map(who_p)
        theirs = theirs.where(theirs.notna(), exk.map(who_a))
        mine = ex["Radiologist"].str.lower().str.strip()
        both = mine.notna() & theirs.notna()
        stats["reader_checked"], stats["reader_differs"] = int(both.sum()), int((both & (mine != theirs)).sum())
    return stats


def build_exams(cfg: dict, con, out_path: Path, start: date | None = None, end: date | None = None, fluency: str | None = None,
                reference: str | None = None) -> dict:
    em = cfg["exams_map"]
    page = cfg["pages"].get(em["source_page"])
    if not page:
        raise SystemExit(f"exams_map.source_page {em['source_page']!r} is not a page in config.json ({list(cfg['pages'])}).")
    table = next((s.name for s in SCHEMAS.values() if s.kind == page["kind"] and not s.is_summary), None)
    sql, args = f"SELECT * FROM {table} WHERE page=?", [em["source_page"]]
    if start and end:
        sql += " AND page_date BETWEEN ? AND ?"
        args += [start.isoformat(), end.isoformat()]
    sql += " ORDER BY page_date, row_key"
    raw = pd.read_sql_query(sql, con, params=args)
    for need in ("accession", "examdescription", "modality"):
        if need not in raw.columns:
            raise SystemExit(f"table {table} (kind {page['kind']}) has no column {need}; pick a different exams_map.source_page.")
    bad = con.execute("SELECT COUNT(*) FROM manifest WHERE page=? AND status NOT IN ('ok','empty')", (em["source_page"],)).fetchone()[0]
    ex, removed = drop_duplicate_exams(build_frame(raw, em))
    joined = []
    for jn in em.get("joins") or []:
        jp = cfg["pages"].get(jn["page"])
        jt = next((x.name for x in SCHEMAS.values() if jp and x.kind == jp["kind"] and not x.is_summary), None)
        if not jt or col(jn["column"]) not in {r[1] for r in con.execute(f"PRAGMA table_info({jt})")}:
            raise SystemExit(f"exams_map.joins entry {jn} does not name a page and column that exist.")
        look = pd.read_sql_query(f'SELECT accession, "{col(jn["column"])}" AS v FROM {jt} WHERE page=? ORDER BY page_date, row_key',
                                 con, params=[jn["page"]]).dropna()
        look["v"] = look["v"].map(_isoish) if jn["target"] in DATE_TARGETS else look["v"].astype(str).str.strip().replace("", None)
        first = look.dropna(subset=["v"]).groupby("accession")["v"].first()
        tgt = jn["target"]
        before = ex[tgt].isna()
        ex[tgt] = ex[tgt].where(ex[tgt].notna(), ex["AccessionNumber"].map(first))
        joined.append({"target": tgt, "page": jn["page"], "column": jn["column"], "filled": int((before & ex[tgt].notna()).sum()),
                       "was_empty": int(before.sum())})
    ex["ReportYearMonth"] = ex["ReportYearMonth"].where(ex["ReportYearMonth"].notna(), ex["ReportDate"].map(lambda v: v[:7] if v else None))
    flc = cfg.get("fluency") or {"path": "", "accession": "AccessionNumber", "examcode": "ExamCode",
                                 "fill": ["JobTimeSecs", "JobTimeMins", "WorkRVU", "ScheduledDateTime", "StudyDateTime", "ObservationDateTime"], "columns": {}}
    fl_path = fluency or flc.get("path")
    fl_stats = fill_from_fluency(ex, flc, fl_path) if fl_path else None
    rfc = cfg.get("reference") or {"path": "", "key": "ExamCode", "fill": {"WorkRVU": "WorkRVU", "WorkUnits": "WorkUnits"}}
    rf_path = reference or rfc.get("path")
    rf_stats = fill_from_reference(ex, rfc, rf_path) if rf_path else None
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    o = sqlite3.connect(tmp)
    ex.to_sql("exams", o, index=False)
    o.close()
    os.replace(tmp, out_path)     # replaced in one step so rad-data never reads a half-written file
    dup_file = out_path.with_name(out_path.stem + "_duplicates_removed.csv")   # rad-data wants exactly one table, so the removed rows go beside it
    if len(removed):
        removed.to_csv(dup_file, index=False, encoding="utf-8-sig")
    else:
        dup_file.unlink(missing_ok=True)
    dup = int(ex.dropna(subset=["AccessionNumber"]).duplicated(subset=["AccessionNumber", "ExamCode", "Radiologist"], keep=False).sum())
    return {"path": str(out_path), "rows": len(ex), "readers": int(ex["Radiologist"].nunique()),
            "first_study": ex["StudyDateTime"].dropna().astype(str).min() if ex["StudyDateTime"].notna().any() else None,
            "last_study": ex["StudyDateTime"].dropna().astype(str).max() if ex["StudyDateTime"].notna().any() else None,
            "no_study_date": int(ex["StudyDateTime"].isna().sum()), "no_radiologist": int(ex["Radiologist"].isna().sum()),
            "no_wu": int(ex["WorkUnits"].isna().sum()), "no_cpt": int(ex["CPT"].isna().sum()),
            "possible_duplicates": dup, "joins": joined, "fluency": fl_stats, "reference": rf_stats,
            "duplicates_removed": int(len(removed)), "duplicates_file": str(dup_file) if len(removed) else None,
            "no_job_time": int(ex["JobTimeSecs"].isna().sum() if ex["JobTimeSecs"].notna().any() else len(ex)),
            "no_observation": int(ex["ObservationDateTime"].isna().sum()), "no_facility": int(ex["Facility"].isna().sum()),
            "reassigned": int((ex["AssignedTo"].notna() & ex["Radiologist"].notna()
                               & (ex["AssignedTo"].str.lower().str.strip() != ex["Radiologist"].str.lower().str.strip())).sum()), "bad_days": int(bad), "source_page": em["source_page"]}


def cmd_build(args, cfg):
    con, _ = open_db(cfg, "group", create=False)
    start = end = None
    if args.last or args.date_from or args.date_to:
        start, end = resolve_range(args.last, args.date_from, args.date_to, date.today())
    out = Path(args.out) if args.out else Path(cfg["output_directory"]) / "rad_data.db"
    r = build_exams(cfg, con, out, start, end, args.fluency, args.reference)
    log.info("Built %s: %s exams, %s readers, study dates %s..%s (source page %s)", r["path"], f"{r['rows']:,}", r["readers"],
             r["first_study"], r["last_study"], r["source_page"])
    for k, msg in (("no_study_date", "without a usable StudyDate"), ("no_radiologist", "without a reader"),
                   ("no_wu", "without WorkUnits"), ("no_cpt", "without an ExamCode to take the CPT from"),
                   ("possible_duplicates", "rows sharing accession + ExamCode + reader (may be legitimate)"),
                   ("bad_days", "page-day(s) of the source page not ok/empty; run status")):
        if r[k]:
            log.warning("%s %s", f"{r[k]:,}", msg)
    for jn in r["joins"]:
        log.info("%s: %s of %s empty values filled from %s.%s by accession.", jn["target"], f"{jn['filled']:,}", f"{jn['was_empty']:,}", jn["page"], jn["column"])
    if r["rows"]:
        log.info("%s exams (%.1f%%) were read by someone other than the person Merge PACS assigned them to (AssignedTo vs Radiologist).",
                 f"{r['reassigned']:,}", 100 * r["reassigned"] / r["rows"])
        for k, name in (("no_facility", "Facility"), ("no_observation", "ObservationDateTime")):
            if r[k] > 0.1 * r["rows"]:
                log.warning("%s is empty on %s of %s exams: fetch the joined pages for the same days as the source page.", name, f"{r[k]:,}", f"{r['rows']:,}")
    if r["duplicates_removed"]:
        log.warning("%s exam(s) listed twice by the source (same accession, ExamCode, reader, sign time and value) were removed; "
                    "they are listed in %s.", f"{r['duplicates_removed']:,}", r["duplicates_file"])
    rf = r["reference"]
    if rf:
        log.info("Reference %s: %s codes.", rf["file"], f"{rf['codes']:,}")
        for tgt, n in rf["filled"].items():
            log.info("%s: %s of %s empty values filled from the reference by ExamCode; %s distinct ExamCode(s) still empty%s.", tgt, f"{n:,}",
                     f"{rf['was_empty'][tgt]:,}", f"{rf['still_empty_codes'][tgt]:,}",
                     f"; {rf['conflicts'][tgt]} code(s) have conflicting reference values (first used)" if rf["conflicts"][tgt] else "")
    f = r["fluency"]
    if f:
        if f["superseded"]:
            log.info("%s older-file row(s) were replaced by the same exam in a newer file (%s).", f"{f['superseded']:,}", ", ".join(f["files"]))
        if f["sci_notation"]:
            log.warning("%s accession(s) in the CSV look like scientific notation (a spreadsheet rewrote them); those cannot match. Re-export the CSV from the source, not from Excel.", f"{f['sci_notation']:,}")
        log.info("Fluency %s: %s rows, %s accessions. %s of %s exams matched (%s by accession + ExamCode); %s ambiguous (accession repeated, no ExamCode fits); "
                 "%s unmatched; %s extract accessions are not in the exams table.",
                 f["file"], f"{f['extract_rows']:,}", f"{f['extract_accessions']:,}", f"{f['matched']:,}", f"{r['rows']:,}",
                 "yes" if f["pair_matching"] else "no", f"{f['ambiguous']:,}", f"{f['unmatched']:,}", f"{f['extract_only']:,}")
        for tgt, n in f["filled"].items():
            extra = f", {f['upgraded'][tgt]:,} day-only dates upgraded to date and time" if f["upgraded"].get(tgt) else ""
            log.info("%s: %s of %s empty values filled from the Fluency extract%s.", tgt, f"{n:,}", f"{f['was_empty'][tgt]:,}", extra)
        if f["duplicate_accessions"]:
            log.warning("%s accession(s) repeat in the Fluency extract (%s with the same exam repeated, e.g. several reads; %s with different exams on one order). "
                        "Exams that cannot be told apart by ExamCode are left empty.", f"{f['duplicate_accessions']:,}", f["duplicate_same_exam"], f["duplicate_different_exam"])
        if f.get("zero_secs"):
            log.warning("%s Fluency row(s) have a job time of 0 seconds; rad-data ignores exams with no read time in WU/hour.", f"{f['zero_secs']:,}")
        if f.get("over_2h"):
            log.warning("%s Fluency row(s) have a job time over 2 hours (likely left-open reads).", f"{f['over_2h']:,}")
        if f.get("reader_checked") and f["reader_differs"]:
            log.warning("%s of %s matched exams have a different reader in Fluency than in the PHP completed report.", f"{f['reader_differs']:,}", f"{f['reader_checked']:,}")
        if r["rows"] and f["matched"] < 0.8 * r["rows"]:
            log.warning("Only %.0f%% of exams matched the Fluency extract: does it cover the same days as the fetched pages, and is the accession format the same?", 100 * f["matched"] / r["rows"])
    else:
        log.info("JobTimeSecs/JobTimeMins are empty: no CSV given (build --fluency FILE, or fluency.path in config.json).")
    if not r["rows"]:
        log.warning("The exams table is empty. Fetch the source page first.")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_parser():
    ap = argparse.ArgumentParser(prog="radfetch", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default=None,
                    help="default: radfetch.local.json for check/run, config.json for other commands")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("probe", help="fetch one date; print structure only")
    sp.add_argument("--page", required=True)
    sp.add_argument("--date", type=parse_day, required=True)

    sp = sub.add_parser("fetch", help="backfill a date range")
    sp.add_argument("--scope", choices=["group"], default="group", help="group is the only scope in this fork")
    sp.add_argument("--from", dest="date_from", type=parse_day)
    sp.add_argument("--to", dest="date_to", type=parse_day)
    sp.add_argument("--last", type=parse_last, metavar="N[dwmy]", help="e.g. 3d, 1w, 1m, 1y, 365d (ends today)")
    sp.add_argument("--pages", nargs="+")
    sp.add_argument("--refetch", action="store_true", help="re-pull days already ok/empty")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--yes", action="store_true", help="skip the >60 request prompt")
    sp.add_argument("--confirm-group", action="store_true", help="skip the typed GROUP confirmation")

    sp = sub.add_parser("status", help="coverage and gaps")
    sp.add_argument("--scope", choices=["group"], default="group", help="group is the only scope in this fork")

    sp = sub.add_parser("export", help="write XLSX or CSV")
    sp.add_argument("--scope", choices=["group"], default="group", help="group is the only scope in this fork")
    sp.add_argument("--from", dest="date_from", type=parse_day)
    sp.add_argument("--to", dest="date_to", type=parse_day)
    sp.add_argument("--last", type=parse_last, metavar="N[dwmy]", help="e.g. 3d, 1w, 1m, 1y, 365d (ends today)")
    sp.add_argument("--format", choices=["xlsx", "csv"], default="xlsx")
    sp.add_argument("--no-detail", action="store_true", help="aggregates only, no row-level exams")
    sp.add_argument("--no-identifiers", action="store_true", help="drop MRN/Accession columns")
    sp = sub.add_parser("build", help="write the rad-data exams database (one table, 16 columns)")
    sp.add_argument("--from", dest="date_from", type=parse_day)
    sp.add_argument("--to", dest="date_to", type=parse_day)
    sp.add_argument("--last", type=parse_last, metavar="N[dwmy]", help="only fetched days in this window; default is everything fetched")
    sp.add_argument("--out", help="default: rad_data.db in output_directory")
    sp.add_argument("--fluency", help="CSV with read time etc. matched on accession: one file, a folder, or a pattern like radcycle*.csv (newest file wins); overrides fluency.path in config.json")
    sp.add_argument("--reference", help="reference CSV (ExamCode, WorkUnits, WorkRVU) that fills still-empty WU/WorkRVU by ExamCode; overrides reference.path in config.json")
    for name, help_text in (("check", "validate release inputs and show missing PHP days"),
                            ("run", "backfill and build a dated rad-cycle release")):
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("--from", dest="date_from", type=parse_day)
        sp.add_argument("--to", dest="date_to", type=parse_day)
        if name == "run":
            sp.add_argument("--allow-incomplete", action="store_true", help="publish with incomplete completed-report coverage")
            sp.add_argument("--confirm-group", action="store_true", help="confirm authorized group-data storage for live fetches")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd in ("check", "run"):
        from radfetch_release import run_command

        return run_command(args, Path(args.config or "radfetch.local.json"), sys.modules[__name__])
    cfgp = args.config or ("config.json" if Path("config.json").exists() else str(Path(__file__).resolve().with_name("config.json")))
    cfg = load_config(cfgp)
    setup_logging(cfg)
    return {"probe": cmd_probe, "fetch": cmd_fetch, "status": cmd_status, "export": cmd_export, "build": cmd_build}[args.cmd](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
