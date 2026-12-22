"""CSV and SQLite share a release policy; use synthetic fixtures only."""
import sqlite3

import pandas as pd
import pytest

import access
import pilot_export as p
import pilot_session
from test_historical_pilot import historical, POLICY


@pytest.mark.parametrize("minimal", [False, True])
def test_csv_matches_sqlite(tmp_path, minimal):
    raw = historical().assign(AccessionNumber=["00001", "00002"],
                              ReferringPhysicianShortName="SYNTH_REFERRER")
    raw.loc[0, "ExamDescription"] = 'Synthetic, quoted "exam"\nsecond line'
    if minimal:
        raw = raw[["AccessionNumber", "Radiologist", "ReportDate", "WorkUnits", "CPT"]]
    csv = tmp_path / "test.CSV"
    db = tmp_path / "test.db"
    raw.to_csv(csv, index=False, encoding="utf-8-sig")
    with sqlite3.connect(db) as con:
        raw.to_sql(p.TABLE, con, index=False)
    expected, actual = p.load(str(db), POLICY), p.load(str(csv), POLICY)
    pd.testing.assert_frame_equal(expected, actual, check_dtype=False)
    assert actual.attrs == expected.attrs
    assert actual["AccessionNumber"].tolist() == ["00001", "00002"]
    assert actual["CPT"].tolist() == ["01234", "01234"]
    assert "ReferringPhysicianShortName" not in actual


@pytest.mark.parametrize("payload", [
    b"AccessionNumber,Radiologist,ReportDate,Radiologist\n001,SYNTH,2026-11-01,SYNTH\n",
    b"AccessionNumber,Radiologist,ReportDate,\n001,SYNTH,2026-11-01,\n",
    b"AccessionNumber,Radiologist,ReportDate\n001,SYNTH\n",
    b"AccessionNumber,Radiologist,ReportDate\n001,SYNTH,2026-11-01,extra\n",
    b'AccessionNumber,Radiologist,ReportDate\n001,"SYNTH,2026-11-01\n',
    b"AccessionNumber,Radiologist,ReportDate\n001,SYNTH,2026-11-01\n001,SYNTH,2026-11-01\n",
    b"Radiologist,ReportDate\nSYNTH,2026-11-01\n",
    b"AccessionNumber,Radiologist,ReportDate\n001,\xff,2026-11-01\n",
    b"AccessionNumber,Radiologist,ReportDate\n",
])
def test_rejected_csv(payload):
    with pytest.raises(p.PilotValidationError) as exc:
        p.load_csv_bytes(payload, POLICY)
    assert "SYNTH" not in str(exc.value)


@pytest.fixture
def local_config(tmp_path, monkeypatch):
    path = tmp_path / "source.csv"
    historical().to_csv(path, index=False)
    monkeypatch.setenv("RAD_DATA_HASH_KEY", "synthetic-tests-only")
    return {"database": str(path), "pilot_export": dict(POLICY, allow_synthetic_csv_upload=True),
            "hash_key": "synthetic-tests-only", "environment": "demo", "demo": True, "auth_mode": "dev",
            "fallback": False}


def test_session_refresh_reuses_last_valid_and_recovers(local_config, monkeypatch):
    state = {}
    original = access.read_pilot
    calls = []
    def count(*args):
        calls.append(1)
        return original(*args)
    monkeypatch.setattr(access, "read_pilot", count)
    first, warning = pilot_session.refresh(state, local_config)
    assert warning is None and len(first) == 2
    assert not first["AccessionNumber"].str.startswith("SYNTH").any()
    assert pilot_session.refresh(state, local_config)[0] is first
    assert len(calls) == 1
    path = local_config["database"]
    with open(path, "w") as f:
        f.write("malformed")
    held, warning = pilot_session.refresh(state, local_config)
    assert held is first and warning
    historical().iloc[:1].to_csv(path, index=False)
    new, warning = pilot_session.refresh(state, local_config)
    assert len(new) == 1 and warning is None


def test_upload_access_and_projection(local_config):
    data = historical().to_csv(index=False).encode()
    admin = access.User("admin", "admin", None)
    member = access.User("member", "member", "synth_a")
    unknown = access.User("unknown", "none", None)
    for user in (member, unknown):
        with pytest.raises(PermissionError):
            access.read_synthetic_upload(user, local_config, data)
    for change in ({"demo": False}, {"environment": "production"}, {"auth_mode": "oidc"},
                   {"pilot_export": POLICY}):
        with pytest.raises(PermissionError):
            access.read_synthetic_upload(admin, {**local_config, **change}, data)
    d = access.read_synthetic_upload(admin, local_config, data)
    assert len(d) == 2 and not d["AccessionNumber"].str.startswith("SYNTH").any()
    assert pilot_session.context_key(local_config, admin) != pilot_session.context_key(local_config, member)
    assert pilot_session.context_key(local_config, admin) != pilot_session.context_key({**local_config, "hash_key": "other"}, admin)
