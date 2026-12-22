"""Smoke-test the existing Streamlit pages with a freshly generated demo database."""
import csv
from io import BytesIO, StringIO
import json
from pathlib import Path
import sqlite3

import pytest
import streamlit as st
from openpyxl import load_workbook
from streamlit.testing.v1 import AppTest

from make_demo_db import main as generate_demo


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    directory = tmp_path_factory.mktemp("rad-data-demo")
    generate_demo(out=directory)
    config = json.loads((ROOT / "rad_data.json").read_text())
    config.update(database="rad_data_demo.db", reference="ReferenceData_demo.csv", audit_log="audit.csv")
    (directory / "config.json").write_text(json.dumps(config))
    return directory


@pytest.fixture
def app(demo, monkeypatch):
    monkeypatch.setenv("RAD_DATA_ENV", "demo")
    monkeypatch.setenv("RAD_DATA_CONFIG", str(demo / "config.json"))
    return AppTest.from_file(str(ROOT / "app.py"), default_timeout=15)


def page_hashes(app):
    # AppTest.switch_page only accepts file-backed pages. Use the registry of
    # the locked Streamlit version to select this app's callable pages by URL.
    return {info["url_pathname"]: key for key, info in app._registered_pages.items()}


@pytest.fixture
def downloads(monkeypatch):
    files = {}

    def capture(label, data, file_name, mime, **kwargs):
        files[file_name] = data

    monkeypatch.setattr(st, "download_button", capture)
    return files


def test_member_my_data_shows_only_own_metrics(app, demo, downloads):
    app.query_params["as"] = "demo_rad01(member)"
    app.run()
    assert not app.exception
    pages = page_hashes(app)
    assert "admin" not in pages
    app._page_hash = pages["my-data"]
    app.run()
    assert not app.exception
    assert app.title[0].value == "My data"
    with sqlite3.connect(demo / "rad_data_demo.db") as db:
        count, wu, wrvu = db.execute(
            "SELECT COUNT(*), SUM(WorkUnits), SUM(WorkRVU) FROM exams WHERE Radiologist = ?",
            ("demo_rad01",),
        ).fetchone()
    metrics = {item.label: item.value for item in app.metric}
    assert metrics["Exams"] == f"{count:,}"
    assert metrics["Work units"] == f"{wu:,.1f}"
    assert metrics["Work RVU"] == f"{wrvu:,.1f}"
    assert "Read time (hrs)" in metrics
    assert app.dataframe[0].value["Reads"].is_monotonic_decreasing
    assert not any(widget.key in {"speed_which", "speed_group"} for widget in app.get("segmented_control"))
    with BytesIO(downloads["my_summary.xlsx"]) as payload:
        book = load_workbook(payload, read_only=True)
        labels = [row[0] for row in book["Summary"].values]
        book.close()
    assert labels == ["Item", "Reader", "From", "To", "Exams", "Work units", "Work RVU", "Read time (hrs)"]


def test_admin_readers_view_shows_group_and_records_audit(app, demo, downloads):
    app.query_params["as"] = "demo_admin"
    app.run()
    assert not app.exception
    app._page_hash = page_hashes(app)["admin"]
    app.run()
    assert not app.exception
    assert app.title[0].value == "Admin"
    readers = app.dataframe[0].value
    expected_columns = {"Radiologist", "Exams", "WU", "RVU", "Days", "Hours", "Weekend exam %"}
    assert set(readers.columns) == expected_columns
    exported = csv.DictReader(StringIO(downloads["admin_readers.csv"].decode("utf-8-sig")))
    assert set(exported.fieldnames) == expected_columns
    with sqlite3.connect(demo / "rad_data_demo.db") as db:
        expected = dict(db.execute("SELECT Radiologist, COUNT(*) FROM exams GROUP BY Radiologist"))
    assert readers.set_index("Radiologist")["Exams"].to_dict() == expected
    with (demo / "audit.csv").open(newline="") as audit:
        events = list(csv.DictReader(audit))
    assert any(event["role"] == "admin" and event["action"] == "view" and event["detail"] == "admin:Readers"
               for event in events)
