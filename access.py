"""access - who is signed in, and the single place that decides which rows each person may see.

Rules (same as the migration plan):
  member        -> only rows whose Radiologist equals their mapped reader ID
  admin         -> every row, real reader IDs
  everyone      -> AccessionNumber is replaced by a keyed one-way hash the moment the file is read,
                   so no page can show it (the hash only lets duplicate checks keep working)
  unmapped user -> no data at all

In this local prototype the filter runs in Python on a file anyone on this machine can open, so it shows the
rules and the page behaviour; it is not a security boundary. On a server the same rules move into database
views / row-level security and this module shrinks to 'query the database as this user'.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import json
import os
import time
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import streamlit as st

import localdb as ldb
import report_store
import pilot_export
import historical_stage
import site_coverage

HERE = Path(__file__).resolve().parent
DEFAULTS = {"auth_mode": "dev", "default_days": 180, "range_presets": [30, 90, 180, 365], "min_readers": 5,
            "min_cell": 10, "demo": False, "fallback": True, "users": {}, "hash_key": "change-me"}


# ---------------------------------------------------------------- configuration
def load_config(path: str | Path | None = None) -> dict:
    p = Path(path or os.environ.get("RAD_DATA_CONFIG") or HERE / "rad_data.json")
    cfg = {**DEFAULTS, **json.loads(p.read_text(encoding="utf-8"))}
    for k in ("database", "reference", "audit_log"):
        if cfg.get(k) and not Path(cfg[k]).is_absolute():
            cfg[k] = str((p.parent / cfg[k]).resolve())
    # Optional enrichment is deliberately not part of core configuration validation.
    coverage = cfg.get("site_coverage_csv")
    if isinstance(coverage, str) and coverage.strip():
        try:
            if not Path(coverage).is_absolute():
                cfg["site_coverage_csv"] = str((p.parent / coverage).resolve())
        except (ValueError, OSError, RuntimeError):
            # Do not allow an optional path to block core config loading.
            cfg["site_coverage_csv"] = False
    environment = os.environ.get("RAD_DATA_ENV", cfg.get("environment", "production"))
    if environment not in ("demo", "production"):
        raise ValueError("Unknown Rad-Data environment.")
    cfg["environment"] = environment
    cfg.pop("_pilot_rows", None)
    if cfg.get("pilot_export") is not None and environment != "demo":
        raise ValueError("Pilot export is local-only; production release contract unchanged.")
    if cfg.get("historical_staging"):
        if (environment != "demo" or cfg.get("demo") is not True or cfg.get("auth_mode") != "dev"
                or not isinstance(cfg.get("pilot_export"), dict)
                or cfg["pilot_export"].get("reporting_basis") != "historical_completed"
                or cfg["pilot_export"].get("allow_synthetic_csv_upload")):
            raise ValueError("Historical staging is synthetic-only and read-only in the local app.")
    if environment == "production":
        if cfg["auth_mode"] != "oidc" or cfg["demo"]:
            raise ValueError("Production requires approved OIDC configuration.")
        if not isinstance(cfg.get("oidc_issuer"), str) or not cfg["oidc_issuer"].startswith("https://"):
            raise ValueError("Production requires an approved HTTPS issuer.")
        if not os.environ.get("RAD_DATA_REPORT_DSN"):
            raise ValueError("Production reporting connection is missing.")
        if any(type(cfg.get(flag, False)) is not bool for flag in ("group_summary_enabled", "summary_exports_enabled")):
            raise ValueError("Production reporting flags must be booleans.")
        if cfg.get("reference") and (cfg.get("reference_units") != "WU" or not cfg.get("reference_wu_header")):
            raise ValueError("The productivity lookup requires an approved WU value column.")
        for subject, entry in cfg["users"].items():
            reader = entry.get("reader")
            if (not subject or len(subject) > 512 or entry.get("role") not in ("member", "admin")
                or reader is not None and (not isinstance(reader, str) or not reader.strip() or len(report_store.reader_key(reader)) > 512)
                or entry.get("role") == "member" and reader is None):
                raise ValueError("Invalid production identity mapping.")
    else:
        cfg["users"] = {str(k).strip().lower(): v for k, v in cfg["users"].items()}
    cfg["hash_key"] = os.environ.get("RAD_DATA_HASH_KEY") or cfg["hash_key"]
    return cfg


# ---------------------------------------------------------------- identity
@dataclass(frozen=True)
class User:
    login: str
    role: str            # member | admin | none
    reader: str | None   # the Radiologist value this person owns

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def resolve_user(cfg: dict) -> User:
    """Dev mode: a sidebar picker (clearly labelled). oidc mode: Streamlit single sign-on (st.login), needs secrets.toml."""
    users = cfg["users"]
    if cfg["auth_mode"] == "oidc":
        if not getattr(st.user, "is_logged_in", False):
            st.title("rad-data")
            st.write("Sign in with your organisation account to continue.")
            st.button("Sign in", on_click=st.login)
            st.stop()
        if cfg["environment"] == "production":
            claims = st.user.to_dict()
            st.sidebar.button("Sign out", on_click=st.logout)
            user = production_identity(cfg, claims)
            if user is None:
                st.warning("Your session has expired or could not be verified.")
                st.button("End session", on_click=st.logout)
                st.stop()
            return user
        login = str(getattr(st.user, "email", "") or "").strip().lower()
    elif cfg["auth_mode"] == "dev" and cfg["environment"] == "demo":
        st.sidebar.warning("Development sign-in. In production this is single sign-on.")
        opts = [*users, "unmapped.person"]
        want = st.query_params.get("as")
        login = st.sidebar.selectbox("Sign in as", opts, index=opts.index(want) if want in opts else 0, key="dev_user")
    else:
        raise ValueError("Unsupported authentication configuration.")
    entry = users.get(login)
    if not entry or entry.get("role") not in ("member", "admin"):
        return User(login, "none", None)
    return User(login, entry["role"], entry.get("reader"))


def production_identity(cfg: dict, claims: dict) -> User | None:
    """Trust only verified claims from Streamlit's OIDC flow and a server-owned subject map."""
    subject = claims.get("sub")
    expiry = claims.get("exp")
    if (claims.get("iss") != cfg["oidc_issuer"] or not isinstance(subject, str) or not subject
        or len(subject) > 512 or type(expiry) not in (int, float) or not (time.time() < expiry < float("inf"))):
        return None
    entry = cfg["users"].get(subject, {})
    role, reader = entry.get("role"), entry.get("reader")
    if role == "admin" or role == "member" and isinstance(reader, str) and reader.strip():
        return User(subject, role, reader)
    return User(subject, "none", None)


@contextmanager
def reporting_db():
    """Suppress protected data and connection details on reporting or audit failure."""
    try:
        with report_store.open_reporting() as db:
            yield db
    except Exception:
        st.error("The reporting service is unavailable. Contact the Rad-Data operator.")
        st.stop()


# ---------------------------------------------------------------- data (the access layer)
def _hash_ids(s: pd.Series, key: str) -> pd.Series:
    t = s.astype("string")
    m = {v: hmac.new(key.encode(), v.encode(), hashlib.sha256).hexdigest()[:12] for v in t.dropna().unique()}
    return t.map(m)


def _pilot_key(key):
    if not os.environ.get("RAD_DATA_HASH_KEY") or key == "change-me":
        raise pilot_export.PilotValidationError("Set a non-default RAD_DATA_HASH_KEY for pilot use.")


def _protect_pilot(df, key):
    df["AccessionNumber"] = _hash_ids(df["AccessionNumber"], key)
    return df


def read_pilot(path, key, policy):
    _pilot_key(key)
    return _protect_pilot(pilot_export.load(path, policy), key)


def synthetic_upload_allowed(user, cfg):
    return (user.is_admin and not cfg.get("historical_staging") and cfg.get("environment") == "demo" and cfg.get("demo") is True
            and cfg.get("auth_mode") == "dev" and isinstance(cfg.get("pilot_export"), dict)
            and cfg["pilot_export"].get("allow_synthetic_csv_upload") is True)


def read_synthetic_upload(user, cfg, data):
    if not synthetic_upload_allowed(user, cfg):
        raise PermissionError("Synthetic upload not enabled.")
    _pilot_key(cfg["hash_key"])
    if len(data) > 25 * 1024 * 1024:
        raise pilot_export.PilotValidationError("Synthetic CSV exceeds the 25 MiB limit.")
    return _protect_pilot(pilot_export.load_csv_bytes(data, cfg["pilot_export"]), cfg["hash_key"])


def _all_rows(path: str, fallback: bool, key: str, pilot=None) -> pd.DataFrame:
    if pilot is not None:
        try:
            return read_pilot(path, key, pilot)
        except pilot_export.PilotValidationError as exc:
            st.error(str(exc))  # Controlled messages never contain source data.
            st.stop()
        except (ValueError, OSError, pd.errors.DatabaseError, sqlite3.Error):
            st.error("Pilot export failed schema or release validation. Contact the operator.")
            st.stop()
    else:
        df = ldb.load(path, fallback=fallback)
    df["AccessionNumber"] = _hash_ids(df["AccessionNumber"], key)
    return df


def alias_map(df: pd.DataFrame) -> dict:
    """R01, R02... for every reader seen as Radiologist or AssignedTo, so both columns use the same alias."""
    return ldb.anonymize_map(pd.concat([df["Radiologist"], df["AssignedTo"]]))


def _anonymized_rows(df: pd.DataFrame) -> pd.DataFrame:
    m = alias_map(df)
    result = df.assign(Radiologist=df["Radiologist"].map(m), AssignedTo=df["AssignedTo"].map(m)).drop(columns=list(pilot_export.ADMIN_ONLY), errors="ignore")
    result.attrs.pop("import_diagnostics", None)
    return result


def _group_rows(path: str, fallback: bool, key: str, pilot=None) -> pd.DataFrame:
    return _anonymized_rows(_all_rows(path, fallback, key, pilot))


def _configured_rows(cfg):
    # Only the server-side local session loader sets this key; never trust config JSON.
    if cfg.get("pilot_export") is not None and isinstance(cfg.get("_pilot_rows"), pd.DataFrame):
        return cfg["_pilot_rows"].copy()
    if cfg.get("historical_staging"):
        if cfg.get("environment") != "demo" or cfg.get("demo") is not True:
            raise PermissionError("Synthetic staging only.")
        with historical_stage.closing(historical_stage.connect_sqlite(cfg["database"], readonly=True)) as db:
            return historical_stage.active_rows(db)
    return _all_rows(*_db(cfg))


def _db(cfg: dict) -> tuple:
    p = Path(cfg["database"])
    if not p.is_file() and cfg.get("demo") and cfg.get("pilot_export") is None:
        import make_demo_db   # fabricated data only; lets a fresh clone (e.g. Streamlit Community Cloud) start without a committed database
        make_demo_db.main()
    if not p.is_file():
        st.error(f"Database not found: {p}")
        st.stop()
    return str(p), bool(cfg["fallback"]), cfg["hash_key"], cfg.get("pilot_export")


def own_rows(user: User, cfg: dict) -> pd.DataFrame:
    """The signed-in person's own exams, whatever their role. Empty when the login has no reader ID."""
    if cfg.get("environment") == "production":
        if user.role not in ("member", "admin") or not user.reader:
            return ldb.normalize(pd.DataFrame()).drop(columns="AssignedTo")
        with reporting_db() as db:
            return report_store.exam_rows(db, reader=user.reader, release_id=cfg.get("release_id")).drop(columns="AssignedTo")
    df = _configured_rows(cfg)
    if user.role not in ("member", "admin") or not user.reader:
        result = df.iloc[0:0]
    else:
        # AssignedTo would name other readers, so members never receive it.
        result = df[df["Radiologist"].str.casefold().eq(user.reader.casefold()).fillna(False)]
    result = result.drop(columns=["AssignedTo", *pilot_export.ADMIN_ONLY], errors="ignore")
    result.attrs.pop("import_diagnostics", None)
    return result


def all_rows(user: User, cfg: dict) -> pd.DataFrame:
    """Every exam with real reader IDs. Admin only."""
    if not user.is_admin:
        raise PermissionError("admin access required")
    if cfg.get("environment") == "production":
        with reporting_db() as db:
            return report_store.exam_rows(db, administrator=True, release_id=cfg.get("release_id"))
    return _configured_rows(cfg)


def coverage_snapshot(user: User, cfg: dict):
    """Group-only optional plan; existing admin authorization and local pilot boundary."""
    if not user.is_admin or cfg.get("environment") != "demo" or not isinstance(cfg.get("pilot_export"), dict):
        raise PermissionError("Local pilot admin access required")
    path = cfg.get("site_coverage_csv")
    if path is None or path == "":
        return None, "No site coverage snapshot configured."
    if not isinstance(path, str) or not path.strip():
        return None, "Site coverage source configuration is invalid."
    try:
        return site_coverage.load(path), None
    except site_coverage.CoverageError as exc:
        return None, str(exc)


def group_rows(cfg: dict) -> pd.DataFrame:
    """Every exam with readers replaced by R01, R02..., for the anonymised group views."""
    if cfg.get("environment") == "production":
        raise PermissionError("Production group reporting provides aggregate results only.")
    return _anonymized_rows(_configured_rows(cfg))


def group_summary(user: User, cfg: dict) -> pd.DataFrame:
    if cfg.get("environment") != "production" or user.role not in ("member", "admin"):
        raise PermissionError("Group reporting access required.")
    with reporting_db() as db:
        return report_store.group_months(db, cfg["min_cell"], cfg["min_readers"], cfg.get("release_id"))


# ---------------------------------------------------------------- audit log
def _safe(v: str) -> str:
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def audit(cfg: dict, user: User, action: str, detail: str = "") -> None:
    if cfg.get("environment") == "production":
        with reporting_db() as db:
            report_store.audit(db, user.login, user.role, action, detail)
        return
    p = cfg.get("audit_log")
    if not p:
        return
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists()
    with p.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["utc_time", "login", "role", "action", "detail"])
        w.writerow([datetime.now(timezone.utc).isoformat(timespec="seconds"), _safe(user.login), user.role,
                    _safe(action), _safe(detail)])


def audit_once(cfg: dict, user: User, action: str, detail: str = "") -> None:
    """Log a page view once per browser session, not on every rerun."""
    seen = st.session_state.setdefault("_audit_seen", set())
    key = (user.login, user.role, action, detail)
    if key not in seen:
        audit(cfg, user, action, detail)
        seen.add(key)
