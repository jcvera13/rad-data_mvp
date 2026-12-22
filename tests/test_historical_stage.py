"""Synthetic isolated staging acceptance and SQL Server parity."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import time

import pandas as pd
import pytest

import historical_stage as hs
import pilot_export as pilot
from test_historical_pilot import historical, POLICY

KEY = b"synthetic-stage-test-key-only-123456789"
POL = dict(POLICY, staging_issuer="synthetic")
ACTOR = "synthetic-operator"


def batch(raw, start="2026-11-01", end="2026-12-31", seq=1):
    data = raw.to_csv(index=False).encode()
    meta = dict(schema_version="historical-v1", issuer="synthetic", start=start, end=end,
                generated_at=f"2027-01-{seq:02}T00:00:00Z", rows=len(raw),
                sha256=hashlib.sha256(data).hexdigest(), complete_window=True)
    return data, meta


def prepare(db, raw, **kw):
    data, meta = batch(raw, **kw)
    return hs.stage(db, data, meta, POL, KEY, ACTOR)


@pytest.fixture
def stage_db(tmp_path):
    path = tmp_path / "stage.db"
    hs.init_sqlite(path)
    with closing(hs.connect_sqlite(path)) as db:
        yield db


def exercise(db):
    raw = historical()
    # Same 2 exams in overlapping windows, one new exam and one correction.
    first = prepare(db, raw)
    assert first["new"] == 2 and first["source_window"] == first["candidate_window"]
    with pytest.raises(hs.StageError):
        hs.active_rows(db)
    hs.promote(db, first["release_id"], ACTOR)
    rows = hs.active_rows(db)
    assert len(rows) == 2 and rows["WorkUnits"].sum() == 4
    assert rows["InferredAddendumCount"].dropna().tolist() == [2]
    assert rows["AccessionNumber"].str.fullmatch(r"[0-9a-f]{64}").all()
    assert rows["SigningPacific"].notna().sum() == 1
    assert rows["ReportDay"].dt.month.tolist() == [11, 12] or sorted(rows["ReportDay"].dt.month) == [11, 12]
    assert hs.preview(db, first["release_id"])["status"] == "promoted"
    assert prepare(db, raw)["status"] == "replay"
    updated = raw.copy()
    updated.loc[0, "WorkUnits"] = 6
    new = raw.iloc[[1]].copy()
    new["AccessionNumber"] = "SYNTH_03"
    updated = pd.concat([updated, new], ignore_index=True)
    second = prepare(db, updated, seq=2)
    assert (second["new"], second["corrected"], second["unchanged"]) == (1, 1, 1)
    assert len(hs.active_rows(db)) == 2
    hs.promote(db, second["release_id"], ACTOR)
    assert len(hs.active_rows(db)) == 3 and hs.active_rows(db)["WorkUnits"].sum() == 6
    assert second["changed_fields"] == {"WorkUnits": 1}
    assert db.cursor().execute("SELECT COUNT(*) FROM hs_version").fetchone()[0] == 4
    assert len(hs.history(db)) == 2
    # Block omissions and code changes rather than silently dropping/duplicating an exam.
    with pytest.raises(hs.StageError, match="missing"):
        prepare(db, raw, seq=3)
    conflicting = updated.copy()
    conflicting.loc[0, "ExamCode"] = "SYNTH_CONFLICT"
    with pytest.raises(hs.StageError, match="ExamCode conflict"):
        prepare(db, conflicting, seq=3)
    assert len(hs.active_rows(db)) == 3
    hs.activate(db, first["release_id"], ACTOR)
    assert len(hs.active_rows(db)) == 2
    with pytest.raises(hs.StageError, match="newest promoted"):
        prepare(db, updated, seq=3)
    hs.activate(db, second["release_id"], ACTOR)
    assert len(hs.active_rows(db)) == 3
    assert db.cursor().execute("SELECT COUNT(*) FROM hs_event").fetchone()[0] == 6
    # Stored payloads contain no source accession.
    for row in db.cursor().execute("SELECT payload FROM hs_version").fetchall():
        assert not json.loads(row[0])["AccessionNumber"].startswith("SYNTH")


def test_sqlite_parity_and_rollback(stage_db):
    exercise(stage_db)


def test_partial_window_and_optional(stage_db):
    raw = historical()
    first = prepare(stage_db, raw.iloc[[0]], end="2026-11-30")
    hs.promote(stage_db, first["release_id"], ACTOR)
    minimal = raw.iloc[[1]][["AccessionNumber", "Radiologist", "ReportDate", "WorkUnits"]]
    second = prepare(stage_db, minimal, start="2026-12-01", seq=2)
    assert second["retained_outside_window"] == 1
    hs.promote(stage_db, second["release_id"], ACTOR)
    rows = hs.active_rows(stage_db)
    assert len(rows) == 2
    assert pilot.capabilities(rows).set_index("Capability").loc["WU", "Status"] == "Partial"
    assert pilot.signing_hours(rows)["Exams"].sum() == 1


def test_reject_integrity_and_stale_preview(stage_db):
    raw = historical()
    data, meta = batch(raw)
    for change in ({"sha256": "a" * 64}, {"rows": 3}, {"end": "2026-11-30"}, {"complete_window": False}):
        with pytest.raises(hs.StageError):
            hs.stage(stage_db, data, {**meta, **change}, POL, KEY, ACTOR)
    assert hs.history(stage_db) == []
    first = prepare(stage_db, raw)
    candidate = prepare(stage_db, raw, seq=2)
    hs.promote(stage_db, first["release_id"], ACTOR)
    with pytest.raises(hs.StageError, match="parent changed"):
        hs.promote(stage_db, candidate["release_id"], ACTOR)
    with pytest.raises(hs.StageError, match="policy or key"):
        hs.stage(stage_db, data, meta, POL, b"x"*32, ACTOR)
    with pytest.raises(hs.StageError, match="previously promoted"):
        hs.activate(stage_db, candidate["release_id"], ACTOR)


def test_sql_server_historical_stage():
    dsn = os.getenv("RAD_DATA_TEST_MSSQL_DSN")
    if not dsn:
        pytest.skip("SQL Server integration service is unavailable")
    assert "SERVER=127.0.0.1,1433;" in dsn and "DATABASE=" not in dsn.upper()
    import pyodbc
    for attempt in range(25):
        try:
            db = pyodbc.connect(dsn + "DATABASE=master;", autocommit=True, timeout=3)
            break
        except pyodbc.Error:
            if attempt == 24:
                raise
            time.sleep(2)
    with closing(db) as master:
        master.execute("CREATE DATABASE RadDataHistoricalTest")
    with closing(pyodbc.connect(dsn + "DATABASE=RadDataHistoricalTest;", autocommit=True)) as admin:
        admin.execute(hs.SCHEMA.read_text())
        admin.execute(hs.SCHEMA.with_name("historical_staging_roles.sql").read_text())
        admin.execute("""CREATE USER stage_operator WITHOUT LOGIN;
            ALTER ROLE rad_data_historical_stage_operator ADD MEMBER stage_operator;
            CREATE USER stage_reader WITHOUT LOGIN;
            ALTER ROLE rad_data_historical_stage_reader ADD MEMBER stage_reader;""")
    with closing(pyodbc.connect(dsn + "DATABASE=RadDataHistoricalTest;")) as stage:
        stage.execute("EXECUTE AS USER = 'stage_operator'")
        try:
            exercise(stage)
        finally:
            stage.rollback()
            stage.execute("REVERT")
            stage.commit()
    with closing(pyodbc.connect(dsn + "DATABASE=RadDataHistoricalTest;")) as reader:
        reader.execute("EXECUTE AS USER = 'stage_reader'")
        try:
            assert len(hs.active_rows(reader)) == 3
            with pytest.raises(pyodbc.Error, match=r"\(229\)"):
                reader.execute("UPDATE hs_state SET active_release=NULL")
        finally:
            reader.rollback()
            reader.execute("REVERT")
            reader.commit()


def test_known_code_conflict_after_optional_omission(stage_db):
    raw = historical()
    first = prepare(stage_db, raw)
    hs.promote(stage_db, first["release_id"], ACTOR)
    no_code = raw.drop(columns="ExamCode")
    second = prepare(stage_db, no_code, seq=2)
    hs.promote(stage_db, second["release_id"], ACTOR)
    assert hs.active_rows(stage_db)["ExamCode"].isna().all()
    conflict = raw.copy()
    conflict.loc[0, "ExamCode"] = "SYNTH_CONFLICT"
    with pytest.raises(hs.StageError, match="ExamCode conflict"):
        prepare(stage_db, conflict, seq=3)


def test_staging_app(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest
    import access
    path = tmp_path / "stage.db"
    hs.init_sqlite(path)
    with closing(hs.connect_sqlite(path)) as db:
        first = prepare(db, historical())
        hs.promote(db, first["release_id"], ACTOR)
    cfg = {"environment": "demo", "demo": True, "auth_mode": "dev", "database": path.name,
           "historical_staging": True, "pilot_export": POL, "min_readers": 1, "min_cell": 1,
           "users": {"admin": {"role": "admin", "reader": None},
                     "member": {"role": "member", "reader": "synth_a"}}}
    config = tmp_path / "config.json"
    config.write_text(json.dumps(cfg))
    monkeypatch.setenv("RAD_DATA_CONFIG", str(config))
    monkeypatch.setenv("RAD_DATA_ENV", "demo")
    app = AppTest.from_file(str(Path(access.__file__).with_name("app.py")), default_timeout=15)
    app.query_params["as"] = "admin"
    app.run()
    assert not app.exception
    app._page_hash = next(k for k, info in app._registered_pages.items() if info["url_pathname"] == "admin")
    app.run()
    assert not app.exception
    assert not app.file_uploader
    for view in ("Productivity", "Assignment vs read", "Signing hours", "Data readiness", "WU vs wRVU",
                 "Acquisition vs reporting", "Turnaround", "Addendum audit", "Release history"):
        app.radio(key="pilot_admin_view").set_value(view).run()
        assert not app.exception, view
    assert any("All active release months" in el.value for el in app.subheader)
    app._page_hash = next(k for k, info in app._registered_pages.items() if info["url_pathname"] == "my-data")
    app.selectbox(key="dev_user").set_value("member").run()
    assert not app.exception
    assert not app.file_uploader
    assert not any(info["url_pathname"] == "admin" for info in app._registered_pages.values())
    assert any(m.label == "Exam rows" and m.value == "2" for m in app.metric)
