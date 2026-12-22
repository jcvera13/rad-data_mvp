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
