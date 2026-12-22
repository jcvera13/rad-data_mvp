"""Generate a synthetic-only 33-column pilot database and example configuration."""
import json
import sqlite3
from pathlib import Path
import pandas as pd
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import pilot_export as p

OUT = Path(__file__).resolve().parent / "demo" / "generated"
EXTRA = ("ReferringPhysicianFacilityID", "ReferringPhysicianShortName", "ReferringPhysicianNPI",
         "qgenda_staff", "qgenda_period", "qgenda_identity_basis", "qgenda_scheduled_tasks",
         "AssignmentSignedDateTimeRaw", "AssignmentStatusTimeRaw")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    records = []
    for i in range(150):
        n = i % 5 + 1
        reader = f"synth_reader_{n}"
        t = datetime(2026, 11, 1, 7, tzinfo=timezone.utc) + timedelta(hours=i * 4)
        row = dict.fromkeys((*p.FIELDS, *EXTRA))
        row.update(CPT=12345, Modality="CT", Facility="SYNTH_SITE", ExamCode="SYNTH_CT",
                   ExamDescription="synthetic CT", Radiologist=reader, signing_radiologist=reader,
                   assigned_radiologist=f"synth_reader_{n % 5 + 1}" if i % 7 == 0 else reader,
                   AccessionNumber=f"SYNTH_{i:04d}", WorkUnits=2.0,
                   WorkRVU=None if i % 11 == 0 else 1.5, FinalizedAtUTC=t.isoformat(),
                   FinalizedAtPacific=t.astimezone(ZoneInfo("America/Los_Angeles")).isoformat(),
                   ReportDate=t.date().isoformat(), ReportYearMonth=t.strftime("%Y-%m"),
                   RadiologistGroup="SHIPMG", ReportState="SYNTH_FINAL", assignment_match_status="SYNTH_COMPARABLE"
                   if i % 13 else "SYNTH_UNKNOWN", SourceCoverage="SYNTH_SOURCE", CPTStatus="SYNTH_CPT",
                   WorkRVURelease="SYNTH_RELEASE", WorkRVUStatus="SYNTH_MAPPING" if i % 11 else "SYNTH_MISSING")
        records.append(row)
    path = OUT / "shipmg_pilot_synthetic.db"
    if path.exists():
        raise SystemExit("Synthetic database already exists; use a fresh output directory.")
    with sqlite3.connect(path) as db:
        pd.DataFrame(records).to_sql(p.TABLE, db, index=False)
    config = {"environment": "demo", "demo": True, "auth_mode": "dev",
              "database": path.name, "audit_log": "pilot_audit.csv",
              "users": {"synthetic_admin": {"role": "admin", "reader": None},
                        "synthetic_member": {"role": "member", "reader": "synth_reader_1"}},
              "pilot_export": {"confirmed_single_issuer_latest_final": True,
                               "confirmed_radiologist_is_signer": True,
                               "final_states": ["SYNTH_FINAL"],
                               "comparable_assignment_statuses": ["SYNTH_COMPARABLE"]}}
    (OUT / "pilot_config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    print("Generated 150 synthetic rows and local pilot configuration.")


if __name__ == "__main__":
    main()
