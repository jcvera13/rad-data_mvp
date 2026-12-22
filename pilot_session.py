"""Local-only pilot session state: retain a validated snapshot on a failed refresh."""
from pathlib import Path
import hashlib
import json
import sqlite3

import pandas as pd

import access
import pilot_export

ERRORS = (pilot_export.PilotValidationError, ValueError, OSError, pd.errors.DatabaseError, sqlite3.Error)


def context_key(cfg, user):
    # Reset on account, policy, path, key or environment changes; never share a cache across sessions.
    payload = [cfg.get("environment"), cfg.get("database"), cfg.get("pilot_export"),
               cfg.get("demo"), cfg.get("auth_mode"), cfg["hash_key"], user.login, user.role, user.reader]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _stamp(path):
    meta = path.stat()
    # Detect replacement, not only last-modified time.
    return (meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns)


def refresh(state, cfg):
    """Return (validated rows or None, safe warning or None). No disk writes."""
    path = Path(cfg["database"])
    try:
        stamp = _stamp(path)
        if state.get("stamp") != stamp or "rows" not in state:
            rows = access.read_pilot(str(path), cfg["hash_key"], cfg["pilot_export"])
            if _stamp(path) != stamp:
                raise pilot_export.PilotValidationError("The source changed during validation. Retry after delivery completes.")
            state.update(stamp=stamp, rows=rows)
        return state["rows"], None
    except ERRORS as exc:
        message = str(exc) if isinstance(exc, pilot_export.PilotValidationError) else "Pilot source is unavailable or invalid."
        return state.get("rows"), message
