import csv
from dataclasses import replace
from datetime import date
import hashlib
import io
import json
import sqlite3

import pandas as pd
import pytest

import access
import examcalc
import localdb
import report_store
import snapshot
import tiles


KEY = b"x" * 32
CONTRACT = snapshot.Contract("synthetic-v1", {c: c for c in localdb.COLUMNS},
                             ("AccessionNumber", "ExamCode"), "ReportDate", "America/Los_Angeles", "test")


def exam(number, report, reader="reader-one", wu="4.5", secs="300", study="2026-06-01 00:00:00",
         observation="2026-06-01 03:00:00"):
    return {
        "CPT": "70450", "Modality": "CT", "Facility": "A", "ExamCode": "X",
        "ExamDescription": "ct head w/o contrast", "Radiologist": reader, "AccessionNumber": "SYNTH" + str(number),
        "ScheduledDateTime": "", "ObservationDateTime": observation, "ReportDate": report,
        "ReportYearMonth": report[:7], "JobTimeSecs": secs, "JobTimeMins": "8", "StudyDateTime": study,
        "WorkRVU": "2.2", "WorkUnits": wu,
    }


def make_extract(rows, start="2026-06-01", end="2026-08-31"):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=list(CONTRACT.columns.values()))
    writer.writeheader()
    writer.writerows(rows)
    data = stream.getvalue().encode()
    return data, snapshot.Manifest(CONTRACT.schema_version, date.fromisoformat(start), date.fromisoformat(end),
                                   hashlib.sha256(data).hexdigest(), len(rows))


@pytest.fixture
def db():
    with sqlite3.connect(":memory:", check_same_thread=False) as con:
        con.execute("PRAGMA foreign_keys = ON")
        con.executescript(report_store.SQLITE_SCHEMA)
        yield con


def load(db, rows, start="2026-06-01", end="2026-08-31", key=KEY):
    data, manifest = make_extract(rows, start, end)
    return snapshot.promote(db, data, CONTRACT, manifest, key)


def test_history_corrections_replay_and_activation(db):
    first = load(db, [exam(1, "2026-06-01"), exam(2, "2026-08-01"), exam(3, "2026-08-10")])
    assert first.status == "promoted"
    assert report_store.metadata(db).release_id == first.batch_id
    later = [exam(2, "2026-08-01", wu="6"), exam(4, "2026-09-01")]
    second = load(db, later, "2026-07-01", "2026-09-30")
    assert second.flagged_missing == 1
    rows = report_store.exam_rows(db, reader="reader-one")
    assert sorted(rows["WorkUnits"]) == [4.5, 4.5, 6]
    assert len(report_store.exam_rows(db, reader="reader-one", release_id=first.batch_id)) == 3
    assert report_store.metadata(db).first_report == date(2026, 6, 1)
    replay = load(db, later, "2026-07-01", "2026-09-30")
    assert replay.status == "replayed" and replay.batch_id == second.batch_id
    snapshot.activate(db, first.batch_id, "test-ops")
    assert len(report_store.exam_rows(db, reader="reader-one")) == 3
    replay = load(db, later, "2026-07-01", "2026-09-30")
    assert replay.status == "replayed" and report_store.metadata(db).release_id == first.batch_id
    snapshot.activate(db, second.batch_id, "test-ops")
    assert len(report_store.exam_rows(db, reader="reader-one")) == 3
    assert db.execute("SELECT field_name FROM rd_exam_change").fetchall() == [("WorkUnits",)]
    assert db.execute("SELECT COUNT(*) FROM rd_audit").fetchone()[0] == 2


@pytest.mark.parametrize(("failure", "reason"), [
    ("checksum", "checksum_mismatch"),
    ("incomplete", "row_count_mismatch"),
    ("schema", "schema_version_mismatch"),
    ("header", "header_mismatch"),
    ("duplicate", "duplicate_source_key"),
    ("late_window", "row_outside_manifest_window"),
    ("rotated_key", "key_rotation_required"),
])
def test_rejected_input_leaves_previous_release(db, failure, reason):
    active = load(db, [exam(1, "2026-07-01")])
    rows = [exam(2, "2026-07-01")]
    if failure == "duplicate":
        rows.append(exam(2, "2026-07-02"))
    if failure == "late_window":
        rows = [exam(2, "2026-05-01")]
    data, manifest = make_extract(rows)
    if failure == "checksum":
        manifest = replace(manifest, sha256="a" * 64)
    elif failure == "incomplete":
        manifest = replace(manifest, rows=2)
    elif failure == "schema":
        manifest = replace(manifest, schema_version="unknown")
    elif failure == "header":
        data = data.replace(b"ExamCode", b"UnknownColumn")
        manifest = replace(manifest, sha256=hashlib.sha256(data).hexdigest())
    key = b"z" * 32 if failure == "rotated_key" else KEY
    result = snapshot.promote(db, data, CONTRACT, manifest, key)
    assert (result.status, result.reason) == ("rejected", reason)
    assert report_store.metadata(db).release_id == active.batch_id
    assert len(report_store.exam_rows(db, reader="reader-one")) == 1
    assert snapshot.status(db, 48)[1] is False


def test_failure_rolls_back_staged_rows_and_coverage(db):
    first = load(db, [exam(1, "2026-07-01")])
    db.execute("""CREATE TRIGGER block_release BEFORE INSERT ON rd_release_exam
        BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END;""")
    with pytest.raises(sqlite3.IntegrityError):
        load(db, [exam(2, "2026-07-02")])
    assert report_store.metadata(db).release_id == first.batch_id
    assert db.execute("SELECT COUNT(*) FROM rd_exam").fetchone()[0] == 1


def test_member_isolation_redaction_and_reconciliation(db):
    load(db, [exam(1, "2026-07-01", reader="Reader-é"), exam(2, "2026-07-01", reader="reader-e", secs="0"),
              exam(3, "2026-07-02", reader="Reader-é", secs="")])
    one = report_store.exam_rows(db, reader="Reader-é")
    two = report_store.exam_rows(db, reader="reader-e")
    assert len(one) == 2 and len(two) == 1
    assert report_store.exam_rows(db, reader="unmapped").empty
    assert report_store.exam_rows(db, reader="READER-É").empty
    with pytest.raises(PermissionError):
        report_store.exam_rows(db)
    all_rows = report_store.exam_rows(db, administrator=True)
    assert all_rows["AccessionNumber"].isna().all()
    payloads = [r[0] for r in db.execute("SELECT payload FROM rd_exam")]
    assert not any("SYNTH" in x or "AccessionNumber" in json.loads(x) for x in payloads)
    summary = report_store.reconciliation(all_rows).set_index("Radiologist")
    assert summary.loc["Reader-é", "WU"] == 9
    assert summary.loc["Reader-é", "wRVU"] == pytest.approx(4.4)
    assert summary.loc["Reader-é", "RecordedReadHours"] == pytest.approx(13 / 60)
    assert summary.loc["reader-e", "RecordedReadHours"] == 0


def test_group_aggregate_disclosure_and_real_midnight(db):
    rows = [exam(n, "2026-06-01", reader=f"reader{n % 5}") for n in range(12)]
    rows.append({**exam(99, "2026-06-01"), "Modality": "MR", "StudyDateTime": ""})
    assert load(db, rows).status == "promoted"
    group = report_store.group_months(db, min_cell=1, min_readers=1)
    assert group["Modality"].tolist() == ["CT"]
    assert group["Exams"].tolist() == [12]
    base = localdb.with_basis(report_store.exam_rows(db, administrator=True), "ReportDate")
    cfg = {"min_cell": 10, "min_readers": 5}
    arrivals = tiles.arrival(base, cfg).frames["Exams by weekday and hour"]
    assert arrivals[["Hour", "Exams"]].values.tolist() == [[0, 12]]
    tat = tiles.turnaround(base, cfg).frames["By modality"]
    assert tat[["Exams", "Median (hours)"]].values.tolist() == [[12, 3.0]]


def test_dst_precision_preserves_elapsed_time(db):
    rows = [exam(n, "2026-11-01", reader=f"r{n % 5}", study="2026-11-01T01:15:00-07:00",
                 observation="2026-11-01T01:30:00-08:00") for n in range(12)]
    assert load(db, rows, "2026-10-01", "2026-12-31").status == "promoted"
    base = localdb.with_basis(report_store.exam_rows(db, administrator=True), "ReportDate")
    tat = tiles.turnaround(base, {"min_cell": 10, "min_readers": 5}).frames["By modality"]
    assert tat["Median (hours)"].iloc[0] == 1.2  # Display rounds 75 minutes to one decimal hour.
    rows[0]["StudyDateTime"] = "2026-11-01 01:15"
    outcome = load(db, rows, "2026-10-01", "2026-12-31")
    assert outcome.status == "promoted"
    base = report_store.exam_rows(db, administrator=True)
    assert (base["StudyDateTime"] == "2026-11-01").sum() == 1
    assert base["StudyInstantUTC"].isna().sum() == 1


def test_production_cannot_enable_dev_signin(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"environment": "demo", "auth_mode": "dev"}))
    monkeypatch.setenv("RAD_DATA_ENV", "production")
    with pytest.raises(ValueError, match="OIDC"):
        access.load_config(cfg)
    cfg.write_text(json.dumps({"environment": "production", "auth_mode": "unknown"}))
    with pytest.raises(ValueError, match="OIDC"):
        access.load_config(cfg)


def test_oidc_subject_expiry_and_revocation(monkeypatch):
    monkeypatch.setattr(access.time, "time", lambda: 200)
    cfg = {"oidc_issuer": "https://idp.example", "users": {"member-sub": {"role": "member", "reader": "r1"}}}
    claims = {"iss": cfg["oidc_issuer"], "sub": "member-sub", "exp": 240, "email": "admin@example.test"}
    assert access.production_identity(cfg, claims) == access.User("member-sub", "member", "r1")
    assert access.production_identity(cfg, {**claims, "exp": 200}) is None
    assert access.production_identity(cfg, {**claims, "iss": "https://other.example"}) is None
    assert access.production_identity(cfg, {**claims, "sub": "Member-sub"}).role == "none"
    cfg["users"].clear()
    assert access.production_identity(cfg, claims).role == "none"


def test_production_adapter_denies_member_admin_queries(monkeypatch, db):
    from contextlib import nullcontext
    load(db, [exam(1, "2026-07-01", reader="a"), exam(2, "2026-07-02", reader="b")])
    monkeypatch.setattr(access, "reporting_db", lambda: nullcontext(db))
    cfg = {"environment": "production"}
    for name in ("a", "b", "a"):
        person = access.User(name, "member", name)
        assert access.own_rows(person, cfg)["Radiologist"].tolist() == [name]
        assert "AssignedTo" not in access.own_rows(person, cfg)
        with pytest.raises(PermissionError):
            access.all_rows(person, cfg)
    assert access.own_rows(access.User("unknown", "none", "a"), cfg).empty
    with pytest.raises(PermissionError):
        access.group_rows(cfg)


def test_explicit_reference_wu_does_not_select_billing_value():
    reference = examcalc.read_reference(io.StringIO("exam,wrvu,WU,ppc\nct head,2.2,5,8"), ".csv", wu_header="WU")
    matched = examcalc.Reference(reference).match(["ct head"])
    assert matched["wrvu"].tolist() == [5]
    assert matched["ppc"].tolist() == [8]


def test_streamlit_production_identity_and_admin_read_time(tmp_path, monkeypatch, db):
    from contextlib import nullcontext
    from pathlib import Path
    import time
    from types import SimpleNamespace

    import streamlit as st
    from streamlit.testing.v1 import AppTest

    load(db, [exam(1, "2026-07-01", reader="reader-one", wu="", secs="7500"),
              exam(2, "2026-07-02", reader="reader-two", secs="0")])
    cfg = tmp_path / "rad_data.json"
    cfg.write_text(json.dumps({
        "environment": "production", "auth_mode": "oidc", "oidc_issuer": "https://idp.example",
        "users": {"member-sub": {"role": "member", "reader": "reader-one"}, "admin-sub": {"role": "admin"}},
    }))
    monkeypatch.setenv("RAD_DATA_ENV", "production")
    monkeypatch.setenv("RAD_DATA_CONFIG", str(cfg))
    monkeypatch.setenv("RAD_DATA_REPORT_DSN", "synthetic")
    claims = {"iss": "https://idp.example", "sub": "member-sub", "exp": time.time() + 300}
    monkeypatch.setattr(st, "user", SimpleNamespace(is_logged_in=True, to_dict=lambda: claims))
    monkeypatch.setattr(access, "reporting_db", lambda: nullcontext(db))
    test = AppTest.from_file(str(Path(access.__file__).with_name("app.py")))
    test.query_params["as"] = "admin-sub"
    test.run()
    assert not test.exception
    assert any("Signed in (member)" in item.value for item in test.sidebar.caption)
    assert any("Latest snapshot" in item.value for item in test.sidebar.caption)
    assert not any(widget.label == "Sign in as" for widget in test.sidebar.selectbox)
    claims["exp"] = time.time() - 1
    test.run()
    assert any("expired" in item.value for item in test.warning)
    assert not any("Latest snapshot" in item.value for item in test.sidebar.caption)
    claims.update(sub="admin-sub", exp=time.time() + 300)
    test.run()
    test._page_hash = next(key for key, info in test._registered_pages.items() if info["url_pathname"] == "admin")
    test.run()
    assert not test.exception
    readers = test.dataframe[0].value.set_index("Radiologist")
    assert readers.loc["reader-one", "Hours"] == 2.08
    assert readers.loc["reader-two", "Hours"] == 0
    assert set(readers.columns) == {"Exams", "WU", "RVU", "Days", "Hours", "Weekend exam %"}
    test.radio[0].set_value("Data quality").run()
    quality = test.dataframe[0].value.set_index("Check")
    assert quality.loc["Recorded read time over two hours", "Rows"] == 1


def test_sql_server_reporting_roles_and_promotion():
    """Use only the isolated SQL Server instance started by the CI job."""
    from contextlib import closing, contextmanager
    import os
    from pathlib import Path
    import time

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
        master.execute("CREATE DATABASE RadDataTest")
    test_dsn = dsn + "DATABASE=RadDataTest;"
    with closing(pyodbc.connect(test_dsn, autocommit=True)) as admin:
        migration = Path(__file__).parents[1] / "deploy" / "reporting.sql"
        admin.execute(migration.read_text())
        admin.execute("""CREATE USER test_importer WITHOUT LOGIN;
            ALTER ROLE rad_data_import ADD MEMBER test_importer;
            CREATE USER test_reporter WITHOUT LOGIN;
            ALTER ROLE rad_data_reporting ADD MEMBER test_reporter;
            CREATE USER test_reviewer WITHOUT LOGIN;
            ALTER ROLE rad_data_quarantine_review ADD MEMBER test_reviewer;""")

    @contextmanager
    def as_test_user(principal):
        # ODBC can reuse physical sessions. REVERT every EXECUTE AS, including
        # reviewer and rollback/activation paths, before returning to the pool.
        assert principal in {"test_importer", "test_reviewer", "test_reporter"}
        with closing(pyodbc.connect(test_dsn)) as conn:
            assert conn.execute("SELECT USER_NAME()").fetchone()[0] == "dbo"
            conn.execute(f"EXECUTE AS USER = '{principal}'")
            try:
                assert conn.execute("SELECT USER_NAME()").fetchone()[0] == principal
                yield conn
            finally:
                conn.rollback()
                conn.execute("REVERT")
                assert conn.execute("SELECT USER_NAME()").fetchone()[0] == "dbo"
                conn.commit()

    with as_test_user("test_importer") as importer:
        first = load(importer, [exam(n, "2026-07-01", reader=f"r{n % 5}") for n in range(12)])
        assert first.status == "promoted"
        stored = importer.execute("SELECT cpt, job_time_secs, job_time_mins, wrvu, wu FROM rd_exam").fetchone()
        assert tuple(stored) == ("70450", 300, 8, 2.2, 4.5)
        assert all(type(value) is int for value in stored[1:3])
        assert all(type(value) is float for value in stored[3:])
        second = load(importer, [exam(1, "2026-07-01", reader="r1", wu="6")])
        assert second.flagged_missing == 11
        assert report_store.exam_rows(importer, administrator=True)["WorkUnits"].tolist() == [6]
        assert [row[0] for row in importer.execute("SELECT field_name FROM rd_exam_change")] == ["WorkUnits"]

    with as_test_user("test_reviewer") as reviewer:
        case = snapshot.quarantine_queue(reviewer)[0]
        revised = snapshot.resolve_quarantine(reviewer, case["release_id"], case["case_id"],
                                              "restore", "ci-owner", "Producer confirmed exam")
        assert len(snapshot.quarantine_queue(reviewer)) == 10
        assert reviewer.execute("SELECT action FROM rd_quarantine_decision").fetchone()[0] == "restore"

    with as_test_user("test_reporter") as reader:
        assert report_store.metadata(reader).release_id == revised
        assert len(report_store.exam_rows(reader, administrator=True)) == 2
        with pytest.raises(pyodbc.Error):
            reader.execute("SELECT reason FROM rd_quarantine_decision")
        reader.rollback()

    with as_test_user("test_importer") as importer:
        snapshot.activate(importer, first.batch_id, "ci")

    with as_test_user("test_reporter") as reader:
        assert report_store.metadata(reader).release_id == first.batch_id
        assert report_store.group_months(reader, 10, 5)["Exams"].tolist() == [12]
        assert report_store.exam_rows(reader, reader="r1")["WorkUnits"].tolist() == [4.5] * 3
        report_store.audit(reader, "ci-member", "member", "sign-in")
        for sql in ("UPDATE rd_state SET active_batch = NULL", "SELECT event_id FROM rd_audit"):
            with pytest.raises(pyodbc.Error) as denied:
                reader.execute(sql)
            assert denied.value.args[0] == "42000"
            assert "(229)" in str(denied.value)
            reader.rollback()


def test_reappearing_exam_stays_quarantined_and_gap_alerts(db):
    load(db, [exam(1, "2026-07-01"), exam(2, "2026-07-01")])
    load(db, [exam(2, "2026-07-02")], "2026-07-01", "2026-09-30")
    third = load(db, [exam(1, "2026-07-01"), exam(2, "2026-07-02")], "2026-07-01", "2026-09-30")
    assert third.flagged_missing == 1
    assert len(report_store.exam_rows(db, administrator=True)) == 1
    gap = load(db, [exam(3, "2027-01-01")], "2027-01-01", "2027-03-31")
    assert gap.reason == "source_window_gap"
    assert snapshot.status(db, 48)[1] is False


def test_same_accession_can_have_distinct_exam_codes(db):
    first = exam(1, "2026-07-01")
    assert load(db, [first, {**first, "ExamCode": "different-code"}]).status == "promoted"
    assert len(report_store.exam_rows(db, administrator=True)) == 2


def test_report_date_requires_date_only(db):
    result = load(db, [exam(1, "2026-07-01 08:00:00")])
    assert result.reason == "report_date_must_be_date_only"


def test_status_alerts_on_stale_but_keeps_validated_release(db):
    batch = load(db, [exam(1, "2026-07-01")])
    assert snapshot.status(db, 48)[1] is True
    db.execute("UPDATE rd_batch SET completed_at = ? WHERE batch_id = ?",
               ("2000-01-01T00:00:00+00:00", batch.batch_id))
    state, healthy = snapshot.status(db, 48)
    assert not healthy
    assert state["active"]["release_id"] == batch.batch_id
    assert len(report_store.exam_rows(db, administrator=True)) == 1


def test_read_hours_are_independent_of_work_units(db):
    rows = [exam(1, "2026-07-01", wu="", secs="600"),
            exam(2, "2026-07-01", wu="50", secs="0"),
            exam(3, "2026-07-01", wu="10", secs="7500"),
            exam(4, "2026-07-01", wu="2", secs="")]
    assert load(db, rows).status == "promoted"
    frame = report_store.exam_rows(db, administrator=True)
    assert len(frame) == 4
    assert sorted(frame["JobMins"]) == [0, 8, 10, 125]
    totals = report_store.reconciliation(frame).iloc[0]
    assert totals["Exams"] == 4
    assert totals["WU"] == 62
    assert totals["wRVU"] == pytest.approx(8.8)
    assert totals["RecordedReadHours"] == pytest.approx(143 / 60)


def test_fluency_types_and_masked_sample_timestamp_formats(db):
    row = exam(1, "7/2/2026", secs="0", study="7/2/26 1:15",
               observation="2026-07-02 03:30:00.25 -07:00")
    row.update(ScheduledDateTime="2026-07-02 00:30:00.50 -07:00", ReportYearMonth="2026-07")
    assert load(db, [row]).status == "promoted"
    cpt, seconds, minutes, wrvu, wu, payload = db.execute(
        "SELECT cpt, job_time_secs, job_time_mins, wrvu, wu, payload FROM rd_exam"
    ).fetchone()
    assert (cpt, seconds, minutes, wrvu, wu) == ("70450", 0, 8, 2.2, 4.5)
    assert all(type(value) is int for value in (seconds, minutes))
    fields = json.loads(payload)
    assert fields["ObservationDateTimeSource"].endswith(" -07:00")
    assert fields["ObservationInstantUTC"] == "2026-07-02T10:30:00.250000+00:00"
    assert fields["ReportYearMonth"] == "2026-07"
    assert report_store.exam_rows(db, administrator=True)["JobMins"].tolist() == [0]


@pytest.mark.parametrize(("column", "value", "reason"), [
    ("CPT", "70450.5", "invalid_cpt"),
    ("JobTimeSecs", "4.5", "invalid_integer"),
    ("JobTimeMins", "-1", "negative_read_time"),
    ("WorkRVU", "Infinity", "invalid_number"),
    ("WorkUnits", "NaN.0", "invalid_number"),
    ("ScheduledDateTime", "9999-99-99 99:99:99.99 -99:99", "invalid_timestamp"),
])
def test_fluency_validation_rejects_out_of_type_values(db, column, value, reason):
    row = exam(1, "2026-07-01")
    row[column] = value
    assert load(db, [row]).reason == reason
    assert report_store.metadata(db) is None


def test_quarantine_review_preserves_history_and_survives_import(db, monkeypatch):
    monkeypatch.setattr(report_store, "utc_now", lambda: "2026-11-27T20:00:00+00:00")
    load(db, [exam(i, "2026-08-01") for i in (1, 2, 3)])
    load(db, [exam(3, "2026-08-01", wu="5")], "2026-07-01", "2026-09-30")
    assert len(snapshot.quarantine_queue(db)) == 2
    assert all(case["review_due"] == "2026-12-04" for case in snapshot.quarantine_queue(db))
    latest = load(db, [exam(1, "2026-08-01", wu="8"), exam(3, "2026-08-01", wu="5")],
                  "2026-07-01", "2026-09-30")
    keys = dict(db.execute("SELECT wu, exam_key FROM rd_exam WHERE version_id = ?", (latest.batch_id,)))
    restore = next(c for c in snapshot.quarantine_queue(db) if c["case_id"] == keys[8])
    original = report_store.metadata(db)
    assert report_store.exam_rows(db, administrator=True)["WorkUnits"].tolist() == [5]
    revised = snapshot.resolve_quarantine(db, restore["release_id"], restore["case_id"],
                                          "restore", "owner", "Producer confirmed exam")
    assert report_store.metadata(db).refreshed_at == original.refreshed_at
    assert sorted(report_store.exam_rows(db, administrator=True)["WorkUnits"]) == [5, 8]
    assert report_store.exam_rows(db, administrator=True, release_id=original.release_id)["WorkUnits"].tolist() == [5]
    with pytest.raises(snapshot.Rejected, match="stale_quarantine_release"):
        snapshot.resolve_quarantine(db, original.release_id, restore["case_id"], "retire", "owner", "Stale")
    pending, = snapshot.quarantine_queue(db)
    assert pending["release_id"] == revised
    with pytest.raises(snapshot.Rejected, match="invalid_quarantine_decision"):
        snapshot.resolve_quarantine(db, revised, pending["case_id"], "retire", "owner", " ")
    retired = snapshot.resolve_quarantine(db, revised, pending["case_id"], "retire", "owner", "Producer confirmed void")
    assert snapshot.quarantine_queue(db) == []
    assert snapshot.status(db, 48)[0]["pending_quarantines"] == 0
    assert db.execute("SELECT action, actor, reason FROM rd_quarantine_decision ORDER BY action").fetchall() == [
        ("restore", "owner", "Producer confirmed exam"), ("retire", "owner", "Producer confirmed void"),
    ]
    following = load(db, [exam(1, "2026-08-01", wu="9"), exam(2, "2026-08-01", wu="50"),
                          exam(3, "2026-08-01", wu="5")], "2026-08-01", "2026-10-31")
    assert following.flagged_missing == 0
    assert sorted(report_store.exam_rows(db, administrator=True)["WorkUnits"]) == [5, 9]
    snapshot.activate(db, retired, "owner")
    assert sorted(report_store.exam_rows(db, administrator=True)["WorkUnits"]) == [5, 8]


def test_cpt_codes_preserve_text_in_storage_and_reporting(db):
    codes = ["00120", "CTABR", "0123T", None]
    rows = [dict(exam(i, "2026-07-01"), CPT=code) for i, code in enumerate(codes, 1)]
    assert load(db, rows).status == "promoted"
    stored = db.execute("SELECT cpt, payload FROM rd_exam").fetchall()
    assert {cpt for cpt, _ in stored} == set(codes)
    assert all(json.loads(payload)["CPT"] == cpt for cpt, payload in stored)
    frame = report_store.exam_rows(db, administrator=True)
    assert set(frame["CPT"].dropna()) == set(codes[:-1])
    assert frame["CPT"].isna().sum() == 1


def test_legacy_integer_cpt_does_not_create_a_false_field_change(db):
    row = exam(1, "2026-07-01")
    assert load(db, [row]).status == "promoted"
    payload, = db.execute("SELECT payload FROM rd_exam").fetchone()
    old = json.loads(payload)
    old["CPT"] = int(old["CPT"])
    db.execute("UPDATE rd_exam SET payload = ?", (json.dumps(old),))
    assert load(db, [dict(row, WorkUnits="5")]).status == "promoted"
    assert db.execute("SELECT field_name FROM rd_exam_change").fetchall() == [("WorkUnits",)]
