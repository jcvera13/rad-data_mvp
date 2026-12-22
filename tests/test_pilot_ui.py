"""Local synthetic pilot UI smoke tests and access projection checks."""
import json
import secrets
from pathlib import Path
import sqlite3
import pytest
from streamlit.testing.v1 import AppTest
import access
import pilot_export as pilot
from test_pilot_export import rows, POLICY

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def config(tmp_path, monkeypatch):
    db = tmp_path / "pilot.db"
    with sqlite3.connect(db) as conn:
        rows().assign(qgenda_staff="SYNTH_STAFF", ReferringPhysicianShortName="SYNTH_REFERRER").to_sql(pilot.TABLE, conn, index=False)
    cfg = {"environment": "demo", "auth_mode": "dev", "database": db.name, "audit_log": "audit.csv",
           "pilot_export": POLICY, "min_readers": 1, "min_cell": 1,
           "users": {"member": {"role": "member", "reader": "synth_a"},
                     "admin": {"role": "admin", "reader": None}}}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setenv("RAD_DATA_CONFIG", str(path))
    monkeypatch.setenv("RAD_DATA_ENV", "demo")
    monkeypatch.setenv("RAD_DATA_HASH_KEY", secrets.token_hex(32))
    return access.load_config()


def test_projection(config):
    own = access.own_rows(access.User("member", "member", "synth_a"), config)
    assert "AssignedTo" not in own and "qgenda_staff" not in own
    assert not set(pilot.ADMIN_ONLY).intersection(own)
    assert not own["AccessionNumber"].str.startswith("SYNTH").any()
    assert access.own_rows(access.User("unknown", "none", "synth_a"), config).empty
    with pytest.raises(PermissionError):
        access.all_rows(access.User("member", "member", "synth_a"), config)


def test_ui(config):
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=15)
    app.query_params["as"] = "admin"
    app.run()
    assert not app.exception
    pages = {item["url_pathname"]: key for key, item in app._registered_pages.items()}
    app._page_hash = pages["admin"]
    app.run()
    assert not app.exception
    app.radio(key="pilot_admin_view").set_value("Assignment vs read").run()
    assert not app.exception
    assert any("Different signing reader" in metric.label for metric in app.metric)
    app.radio(key="pilot_admin_view").set_value("Data readiness").run()
    assert not app.exception


def test_member_ui(config):
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=15)
    app.query_params["as"] = "member"
    app.run()
    assert not app.exception
    pages = {item["url_pathname"]: key for key, item in app._registered_pages.items()}
    assert "admin" not in pages
    app._page_hash = pages["my-data"]
    app.run()
    assert not app.exception
    assert any(m.label == "Exam rows" and m.value == "3" for m in app.metric)
    assert all(m.label != "Read time (hrs)" for m in app.metric)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("fmt", ["db", "csv"])
def test_historical_ui_all_views(tmp_path, monkeypatch, partial, fmt):
    from test_historical_pilot import historical, POLICY as HIST_POLICY
    raw = historical()
    if partial:
        raw = raw.loc[:, ["AccessionNumber", "Radiologist", "ReportDate", "WorkUnits"]]
    db = tmp_path / f"historical.{fmt}"
    if fmt == "csv":
        raw.to_csv(db, index=False)
    else:
        with sqlite3.connect(db) as conn:
            raw.to_sql(pilot.TABLE, conn, index=False)
    cfg = {"environment": "demo", "auth_mode": "dev", "database": db.name, "audit_log": "audit.csv",
           "pilot_export": HIST_POLICY, "min_readers": 1, "min_cell": 1,
           "users": {"member": {"role": "member", "reader": "synth_a"},
                     "admin": {"role": "admin", "reader": None}}}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setenv("RAD_DATA_CONFIG", str(path))
    monkeypatch.setenv("RAD_DATA_ENV", "demo")
    monkeypatch.setenv("RAD_DATA_HASH_KEY", secrets.token_hex(32))
    config = access.load_config()
    member = access.own_rows(access.User("member", "member", "synth_a"), config)
    assert "import_diagnostics" not in member.attrs
    assert not set(pilot.ADMIN_ONLY).intersection(member)
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=15)
    app.query_params["as"] = "admin"
    app.run()
    assert not app.exception
    pages = {item["url_pathname"]: key for key, item in app._registered_pages.items()}
    app._page_hash = pages["admin"]
    app.run()
    assert not app.exception
    for view in ("Productivity", "Assignment vs read", "Signing hours", "Data readiness", "WU vs wRVU",
                 "Acquisition vs reporting", "Turnaround", "Addendum audit"):
        app.radio(key="pilot_admin_view").set_value(view).run()
        assert not app.exception, view
    app.radio(key="pilot_admin_view").set_value("Productivity").run()
    assert any(m.label == "Exam rows" and m.value == "2" for m in app.metric)


def test_synthetic_upload_preview_and_session_isolation(tmp_path, monkeypatch):
    from test_historical_pilot import historical, POLICY as HIST_POLICY
    raw = historical()
    source = tmp_path / "source.csv"
    raw.to_csv(source, index=False)
    cfg = {"environment": "demo", "demo": True, "auth_mode": "dev", "database": source.name,
           "pilot_export": dict(HIST_POLICY, allow_synthetic_csv_upload=True), "min_readers": 1, "min_cell": 1,
           "users": {"admin": {"role": "admin", "reader": None},
                     "member": {"role": "member", "reader": "synth_a"}}}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setenv("RAD_DATA_CONFIG", str(path))
    monkeypatch.setenv("RAD_DATA_ENV", "demo")
    monkeypatch.setenv("RAD_DATA_HASH_KEY", secrets.token_hex(32))
    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=15)
    app.query_params["as"] = "admin"
    app.run()
    assert not app.exception
    def click(label):
        next(b for b in app.button if b.label == label).click().run()
        assert not app.exception
    app.file_uploader[0].set_value(("fixture.csv", raw.iloc[:1].to_csv(index=False).encode(), "text/csv")).run()
    click("Validate CSV")
    assert "uploaded_rows" not in app.session_state["_pilot_state"]
    click("Use validated CSV")
    assert len(app.session_state["_pilot_state"]["uploaded_rows"]) == 1
    app.file_uploader[0].set_value(("bad.csv", b"bad", "text/csv")).run()
    click("Validate CSV")
    assert len(app.session_state["_pilot_state"]["uploaded_rows"]) == 1
    click("Restore configured source")
    assert "uploaded_rows" not in app.session_state["_pilot_state"]
    app.file_uploader[0].set_value(("fixture.csv", raw.iloc[:1].to_csv(index=False).encode(), "text/csv")).run()
    click("Validate CSV")
    click("Use validated CSV")
    app.selectbox(key="dev_user").set_value("member").run()
    assert not app.exception
    assert not app.file_uploader
    assert "uploaded_rows" not in app.session_state["_pilot_state"]
    assert len(app.session_state["_pilot_state"]["rows"]) == 2


def test_optional_site_coverage_admin_view_and_failures(config, monkeypatch):
    from test_site_coverage import schedule, write
    config_path = Path(__import__("os").environ["RAD_DATA_CONFIG"])
    config_json = json.loads(config_path.read_text())
    config_json["site_coverage_csv"] = "site_coverage_plan.csv"
    config_path.write_text(json.dumps(config_json))
    source = config_path.parent / config_json["site_coverage_csv"]
    write(source, schedule())
    cfg = access.load_config()
    admin = access.User("admin", "admin", None)
    member = access.User("member", "member", "synth_a")
    baseline = access.all_rows(admin, cfg)
    snapshot, warning = access.coverage_snapshot(admin, cfg)
    assert warning is None and len(snapshot.rows) == 6
    for unauthorized in (member, access.User("unmapped", "none", None)):
        with pytest.raises(PermissionError):
            access.coverage_snapshot(unauthorized, cfg)
    with pytest.raises(PermissionError):
        access.coverage_snapshot(admin, dict(cfg, environment="production"))

    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=15)
    app.query_params["as"] = "admin"
    app.run()
    app._page_hash = next(key for key, item in app._registered_pages.items() if item["url_pathname"] == "admin")
    app.run()
    app.radio(key="pilot_admin_view").set_value("Site coverage").run()
    assert not app.exception
    assert any("KM / NC scheduled group coverage" in h.value for h in app.subheader)
    assert any("Observed site-days" in df.value for df in app.dataframe)

    source.write_text("malformed", encoding="utf-8")
    snapshot, warning = access.coverage_snapshot(admin, cfg)
    assert snapshot is None and warning
    app.run()
    assert not app.exception
    assert any("productivity and export eligibility are unchanged" in item.value for item in app.info)
    app.radio(key="pilot_admin_view").set_value("Productivity").run()
    assert not app.exception
    assert any(m.label == "Exam rows" and m.value == str(len(baseline)) for m in app.metric)
    assert access.all_rows(admin, cfg).equals(baseline)
    app.selectbox(key="dev_user").set_value("member").run()
    assert not app.exception
    assert not any(item["url_pathname"] == "admin" for item in app._registered_pages.values())
