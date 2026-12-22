import csv
import html
import json
import sqlite3
from contextlib import closing

import pytest
import requests
from openpyxl import Workbook

import localdb
import radfetch
import radfetch_release as release

DAY = "2026-11-19"
NEXT = "2026-11-20"
COMPLETE_URL = "https://example.invalid/completed?token=secret"
CYCLE_ROWS = [
    ("0010", "Reader", "CT", "12345 ABC", "Example exam", DAY, 60, 1),
    ("0020", "Reader", "CT", "INTERNAL CODE", "Another exam", DAY, 121, 2),
    ("0030", "Reader", "CT", "56789", "Unlisted", NEXT, 30, 0.5),
    ("0040", "Reader", "CT", "98765", "Conflicting lookup", NEXT, 30, 0.5),
    ("0050", "Reader", "CT", "99999 SFX", "Another exam", NEXT, 60, 1),
]


def json_read(path):
    return json.loads(path.read_text())


def csv_write(path, headers, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(headers)
        writer.writerows(rows)


@pytest.fixture
def source(tmp_path):
    cycle = tmp_path / "cycle.db"
    with closing(sqlite3.connect(cycle)) as con, con:
        con.execute(f"CREATE TABLE radcycle (id, {', '.join(release.CYCLE)})")
        con.executemany("INSERT INTO radcycle VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ((i, *row) for i, row in enumerate(CYCLE_ROWS)))
    path = tmp_path / "workunits.xlsx"
    book = Workbook()
    book.active.title = "Sheet1"
    for row in (("exam", "modality", "wu"), ("example exam", "CT", 2),
                ("Another   Exam", "ct", 5), ("Conflicting lookup", "CT", 3), ("Conflicting lookup", "CT", 4)):
        book.active.append(row)
    book.save(path)
    refs = tmp_path / "reference.csv"
    csv_write(refs, ("ExamCode", "CPT", "WorkRVU", "WorkUnits"), [
        ("  INTERNAL CODE  ", "88888", "1.1", "5"),
        ("12345 ABC", "12345", "2", "3"),
        ("98765", "98765", "2", "3"),
        ("98765", "98765", "3", "3"),
    ])
    settings = tmp_path / "radfetch.local.json"
    settings.write_text(json.dumps({
        "root": "work", "rad_cycle": cycle.name, "workunit_lookup": path.name, "exam_reference": refs.name,
        "pages": {},
    }))
    return settings, tmp_path / "work"


def settings_update(path, **updates):
    cfg = json_read(path)
    cfg.update(updates)
    path.write_text(json.dumps(cfg))


def invoke(settings, cmd, *flags):
    return radfetch.main(["-c", str(settings), cmd, *flags])


def make_seed(settings):
    seed = settings.parent / "radfetch_group.db"
    cfg = {"output_directory": str(seed.parent), "phi": release.PHI}
    con, _ = radfetch.open_db(cfg, "group")
    settings_update(settings, seed_cache=seed.name)
    return seed, con


def manifest(con, page, day, status="ok"):
    radfetch.save_manifest(con, page, day, status, day)


def detail(con, page, row_key, accession, code, *fields, day=DAY):
    _, table, names = release.PAGES[page]
    columns = ("page", "page_date", "row_key", "fetched_at", *names)
    con.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                (page, day, row_key, day, accession, code, *fields))


def report_for(folder):
    (path,) = folder.glob("report-*.json")
    assert path.name == f"report-{folder.name}.json"
    return json_read(path)


def test_check_validation_and_gaps(source, capsys, monkeypatch):
    settings, root = source
    seed, con = make_seed(settings)
    with closing(con):
        manifest(con, "completed", DAY, "empty")
        manifest(con, "assigned_read", DAY, "partial")
        manifest(con, "rotations", DAY, "mismatch")
        manifest(con, "read_validation", DAY, "error")
    before = seed.read_bytes()
    monkeypatch.setattr(radfetch, "make_session", lambda cfg: pytest.fail("check made a network request"))
    assert invoke(settings, "check") == 0
    output = capsys.readouterr().out
    for text in (f"{DAY} through {NEXT}", "verified empty=1", f"missing: {NEXT}", f"partial: {DAY}",
                 f"mismatch: {DAY}", f"error: {DAY}", "historical backfill needs: url, date_param"):
        assert text in output
    assert not root.exists()
    assert seed.read_bytes() == before

    for settings_changes, expected in (
        ({"pages": {"completed": {"wrong_key": True}}}, "wrong_key"),
        ({"pages": {"completed": {"verify_column": "NotAColumn"}}}, "NotAColumn"),
        ({"typo": 5}, "unknown key"),
    ):
        original = settings.read_text()
        settings_update(settings, **settings_changes)
        assert invoke(settings, "check") == 1
        assert expected in capsys.readouterr().err
        settings.write_text(original)

    csv_write(root / "inbox/cycle/a_valid.csv", release.CYCLE, [])
    csv_write(root / "inbox/cycle/b_bad.csv", ("AccessionNumber",), [])
    assert invoke(settings, "check") == 1
    assert "b_bad.csv: missing column(s)" in capsys.readouterr().err
    settings_update(settings, rad_cycle="missing.db")
    assert invoke(settings, "check") == 1
    assert "missing.db" in capsys.readouterr().err


def test_check_requires_sqlite_and_workbook_columns(source, capsys):
    settings, root = source
    workbook = settings.parent / "workunits.xlsx"
    book = Workbook()
    book.active.title = "Sheet1"
    book.active.append(("exam", "modality", "WorkRVU"))
    book.save(workbook)
    assert invoke(settings, "check") == 1
    assert "sheet Sheet1: missing column(s) wu" in capsys.readouterr().err
    with closing(sqlite3.connect(settings.parent / "cycle.db")) as con, con:
        con.execute("ALTER TABLE radcycle RENAME COLUMN ExamCode TO WrongCode")
    assert invoke(settings, "check") == 1
    assert "table radcycle: missing column(s) ExamCode" in capsys.readouterr().err
    assert not root.exists()


def test_release_join_quality_and_local_loader(source):
    settings, root = source
    seed, con = make_seed(settings)
    with closing(con):
        detail(con, "completed", "a", "0010", "12345 ABC", DAY + " 07:13:25.123-08:00", DAY, 0)
        detail(con, "completed", "a-duplicate", "0010", "12345 ABC", DAY + " 07:13:25.123-08:00", DAY, 0)
        detail(con, "completed", "a-other-code", "0010", "12345 OTHER", DAY, DAY, 4)
        detail(con, "completed", "b", "0020", "SOME OTHER CODE", DAY, DAY, None)
        detail(con, "completed", "d-first", "0040", "98765", DAY, DAY, 2)
        detail(con, "completed", "d-second", "0040", "98765", DAY + " 07:00:00", DAY, 3)
        detail(con, "assigned_read", "a", "0010", "12345 ABC", "FAC1")
        detail(con, "rotations", "a", "0010", "12345 ABC", "FAC2")
        detail(con, "rotations", "b", "0020", "INTERNAL CODE", "FAC3")
        detail(con, "read_validation", "b", "0020", "INTERNAL CODE", "FAC3")
        detail(con, "completed", "c-partial", "0030", "56789", NEXT, NEXT, 444, day="2026-11-18")
        manifest(con, "completed", "2026-11-18", "partial")
        manifest(con, "completed", DAY)
        manifest(con, "completed", NEXT, "empty")
        for page in ("assigned_read", "rotations", "read_validation"):
            manifest(con, page, DAY)
    before = seed.read_bytes()
    csv_write(root / "inbox/cycle/additional.csv", release.CYCLE, [
        CYCLE_ROWS[0],
        ("0010", "Second reader", "CT", "12345 OTHER", "Different exam", DAY, 25, 0.4),
    ])
    assert invoke(settings, "run") == 0
    assert seed.read_bytes() == before
    (folder,) = (root / "releases").iterdir()
    db = folder / "rad_data.db"
    with closing(sqlite3.connect(db)) as con:
        assert tuple(row[1] for row in con.execute("PRAGMA table_info(exams)")) == release.COLUMNS
        records = con.execute("SELECT * FROM exams ORDER BY rowid").fetchall()
    assert len(records) == 6
    first, second, third, fourth, fifth, sixth = records
    assert (first[2], first[6], first[7], first[-1]) == ("FAC1", "0010", DAY + " 07:13:25.123-08:00", 0)
    assert (second[0], second[2], second[5], second[7], second[9], *second[-2:]) == (
        "88888", "FAC3", "Reader", DAY, "2026-11", 1.1, 5)
    assert third[7] is None and third[-1] is None
    assert fourth[7] is None and fourth[-2:] == (None, None)
    assert fifth[-1] == 5 and sixth[3] == "12345 OTHER" and sixth[-1] == 4
    quality = report_for(folder)["quality"]
    assert quality["duplicates_removed"] == 1
    assert quality["repeated_accessions"] == 1
    assert quality["matches_by_page"]["completed"] == {
        "exact_code": 2, "accession_only": 0, "code_disagreement": 1, "ambiguous": 1, "unmatched": 2,
    }
    assert quality["issues_by_exam_code"]["work_units_csv_disagreement"] == {"12345 ABC": 1}
    assert quality["issues_by_exam_code"]["facility_conflict"] == {"12345 ABC": 1, "12345 OTHER": 1}
    assert quality["empty_by_column"]["facility"] == 3
    assert quality["source_rows"] == quality["output_rows"] + quality["duplicates_removed"]
    assert "0010" not in json.dumps(quality)
    loaded = localdb.load(str(db))
    assert loaded.loc[0, "AccessionNumber"] == "0010"
    assert loaded.loc[0, "JobMins"] == 1
    assert loaded.loc[0, "WorkUnits"] == 0
    assert loaded.loc[0, "StudySource"] == "ObservationDateTime"
    assert loaded.loc[0, "Obs"].microsecond == 123000
    assert localdb.load(str(db), fallback=False)["StudyRaw"].isna().all()


def php_table(schema, **values):
    cells = "".join(f"<th>{html.escape(name)}</th>" for name in schema.headers)
    row = "".join(f"<td>{html.escape(str(values.get(name, '')))}</td>" for name in schema.headers)
    detail = f"<tr>{row}</tr>" if values else ""
    return f"<table><tr>{cells}</tr>{detail}</table>"


def php_completed(day, **values):
    summary = php_table(radfetch.SCHEMAS["completed_summary"])
    detail = php_table(radfetch.SCHEMAS["completed_detail"], **({"ReportDate": day, **values} if values else {}))
    return summary + detail


class MockPHP:
    def __init__(self, responses, calls):
        self.responses = responses
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, data, timeout):
        day = radfetch.parse_day(data["selected_date"]).isoformat()
        self.calls.append((url, day))
        status, text = self.responses[day]
        response = requests.Response()
        response.status_code = status
        response._content = text.encode()
        response.url = url
        return response


def test_run_backfills_and_resumes(source, monkeypatch):
    settings, root = source
    settings_update(settings, pages={"completed": {"url": COMPLETE_URL, "date_param": "selected_date"}},
                    domain="private-domain", throttle_seconds=0)
    calls, responses = [], {
        DAY: (200, php_completed(DAY, Accession="0010", ExamCode="12345 ABC", ExamValue=0,
                                ObservationDateTime=f"{DAY} 08:20:50.123456 -08:00")),
        NEXT: (503, ""),
    }
    monkeypatch.setattr(radfetch, "make_session", lambda cfg: MockPHP(responses, calls))
    monkeypatch.setattr(radfetch.time, "sleep", lambda _: None)
    assert invoke(settings, "run", "--confirm-group") == 2
    assert not (root / "releases").exists()
    (failure,) = (root / "state" / "failures").glob("*.json")
    failure_data = json_read(failure)
    assert failure_data["coverage_after"]["completed"]["error"] == [NEXT]

    responses[NEXT] = (200, php_completed(NEXT))
    calls.clear()
    assert invoke(settings, "run", "--confirm-group") == 0
    assert calls == [(COMPLETE_URL, NEXT)]
    (folder,) = (root / "releases").iterdir()
    data = report_for(folder)
    assert data["fetch"]["outcomes"] == {"empty": 1}
    assert data["coverage_after"]["completed"]["empty"] == 1
    assert data["quality"]["enrichment_counts"]["exam_value_from_pacs"] == 1
    with closing(sqlite3.connect(folder / "rad_data.db")) as con:
        assert con.execute("SELECT observationdatetime FROM exams WHERE accessionnumber='0010'").fetchone() == (
            DAY + " 08:20:50.123456-08:00",)
    snapshot = (folder / "config.json").read_text()
    assert "secret" not in snapshot and "private-domain" not in snapshot
    assert "secret" not in json.dumps(data) and "private-domain" not in json.dumps(data)

    monkeypatch.setattr(radfetch, "make_session", lambda cfg: pytest.fail("covered days were fetched"))
    assert invoke(settings, "run") == 0
    releases = sorted((root / "releases").iterdir())
    assert len(releases) == 2
    assert len(localdb.load(str(releases[0] / "rad_data.db"))) == len(CYCLE_ROWS)


def test_release_incomplete_and_interrupted_publish(source, monkeypatch):
    settings, root = source
    assert invoke(settings, "run") == 2
    assert invoke(settings, "run", "--allow-incomplete") == 0
    (finished,) = (root / "releases").iterdir()
    assert report_for(finished)["status"] == "incomplete"

    def fail(*args):
        raise OSError("synthetic failure during staging")

    monkeypatch.setattr(release, "write_json", fail)
    assert invoke(settings, "run", "--allow-incomplete") == 1
    assert list((root / "releases").iterdir()) == [finished]
    assert len(localdb.load(str(finished / "rad_data.db"))) == len(CYCLE_ROWS)


@pytest.mark.parametrize("detail_html", ["", '<table><tr><th>not a detail table</th></tr></table>', "malformed"])
def test_incomplete_table_is_not_a_verified_empty_day(source, monkeypatch, detail_html):
    settings, root = source
    settings_update(settings, pages={"completed": {"url": COMPLETE_URL, "date_param": "selected_date"}})
    if detail_html == "malformed":
        detail_html = php_table(radfetch.SCHEMAS["completed_detail"]).replace(
            "</table>", "<tr><td>truncated row</td></tr></table>")
    responses = {DAY: (200, php_table(radfetch.SCHEMAS["completed_summary"]) + detail_html)}
    monkeypatch.setattr(radfetch, "make_session", lambda cfg: MockPHP(responses, []))
    assert invoke(settings, "run", "--confirm-group", "--from", DAY, "--to", DAY) == 2
    (failure,) = (root / "state" / "failures").glob("*.json")
    assert json_read(failure)["coverage_after"]["completed"]["partial"] == [DAY]


def test_authentication_rejection_stops_remaining_requests(source, monkeypatch):
    settings, root = source
    settings_update(settings, pages={"completed": {"url": COMPLETE_URL, "date_param": "selected_date"}})
    calls = []
    monkeypatch.setattr(radfetch, "make_session", lambda cfg: MockPHP({DAY: (403, "")}, calls))
    assert invoke(settings, "run", "--confirm-group") == 2
    assert calls == [(COMPLETE_URL, DAY)]
    (failure,) = (root / "state" / "failures").glob("*.json")
    assert json_read(failure)["fetch"]["stop_reason"] == "PHP authentication rejected"


def test_legacy_loader_schema(tmp_path):
    legacy = tmp_path / "legacy.db"
    with closing(sqlite3.connect(legacy)) as con, con:
        con.execute("CREATE TABLE exams (Modality, Radiologist, StudyDateTime, WorkUnits, JobTimeSecs)")
        con.execute("INSERT INTO exams VALUES ('CT', 'Reader', '2026-11-20 10:00:00', 2, 90)")
    row = localdb.load(str(legacy)).iloc[0]
    assert row["WorkUnits"] == 2
    assert row["JobMins"] == 1.5
    assert row["StudySource"] == "StudyDateTime"
