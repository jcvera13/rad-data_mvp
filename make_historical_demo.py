"""Generate a local, fabricated Historical Completed release (no real data)."""
import json
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import pandas as pd
import pilot_export as p

OUT = Path(__file__).resolve().parent / "demo" / "generated"
PAC = ZoneInfo("America/Los_Angeles")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "shipmg_historical_synthetic.db"
    csv_path = OUT / "shipmg_historical_synthetic.csv"
    if path.exists() or csv_path.exists():
        raise SystemExit("Synthetic export already exists; use a fresh output directory.")
    rows = []
    for i in range(150):
        reader = f"synth_reader_{i % 5 + 1}"
        signed = datetime(2026, 11, 1, 8, tzinfo=timezone.utc) + timedelta(hours=i * 5)
        local = signed.astimezone(PAC)
        checkout = (signed - timedelta(minutes=30 + i % 100)).astimezone(PAC)
        addendum = i % 12 == 0
        latest = signed + timedelta(days=3 if addendum else 0)
        known_hour = i % 13 != 0
        known_count = i % 9 != 0
        rows.append(dict(
            AccessionNumber=f"SYNTH_H_{i:04d}", Radiologist=reader, RadiologistGroup="SHIPMG",
            Modality="CT" if i % 2 else "MR", Facility="SYNTH_SITE", ExamCode="SYNTH_EXAM",
            ExamDescription="synthetic exam", CPT="12345", WorkUnits=2 if i % 17 else None, WorkRVU=1.5 if i % 11 else None,
            ReportDate=local.date().isoformat(), ReportYearMonth=local.strftime("%Y-%m"),
            OriginalReportDate=local.date().isoformat(), OriginalFinalVerified="Yes",
            OriginalSigningRadiologist=reader, OriginalSignedDateTime=local.isoformat() if known_hour else None,
            ReportState="Addendum" if addendum else "Final", LatestReportStatus="Addendum" if addendum else "Final",
            FinalizedAtUTC=latest.isoformat(), FinalizedAtPacific=latest.astimezone(PAC).isoformat(),
            LatestFinalizedDateTime=latest.astimezone(PAC).isoformat(),
            StudyDateTime=checkout.date().isoformat() if i % 7 else None,
            StudyDateMatchStatus="Agrees" if i % 7 else "Royal checkout only",
            StudyDateSource="RadFetch / compatible source + Royal checkout" if i % 7 else "Royal checkout calendar date proxy",
            ImagingCompletedDateTime=checkout.isoformat(),
            InferredAddendumCount=(2 if addendum else 0) if known_count else None,
            AssignedReadOccurrenceCount=(3 if addendum else 1) if known_count else None,
            AddendumEvidenceStatus="Latest successful Assigned-Read snapshot" if known_count else None,
            HasAddendum="Yes" if addendum else "Unknown",
            AssignedRadiologist=f"synth_reader_{(i+1) % 5 + 1}" if i % 6 == 0 else reader,
            SigningRadiologist=reader, AssignmentMatchStatus="SYNTH_COMPARABLE" if i % 8 else "SYNTH_UNKNOWN",
            JobTimeSecs=180 if i % 5 else None, SourceCoverage="SYNTH_SOURCE", WorkRVURelease="SYNTH_RELEASE",
            ExportBasis="Historical completed — corroborated original, not Royal version verification"))
    frame = pd.DataFrame(rows)
    with sqlite3.connect(path) as conn:
        frame.to_sql(p.TABLE, conn, index=False)
    frame.to_csv(csv_path, index=False, encoding="utf-8-sig")
    config = {
        "environment":"demo", "demo":True, "auth_mode":"dev", "database":path.name,
        "audit_log":"historical_audit.csv",
        "users":{"synthetic_admin":{"role":"admin","reader":None},
                 "synthetic_member":{"role":"member","reader":"synth_reader_1"}},
        "pilot_export":{"reporting_basis":"historical_completed", "allow_synthetic_csv_upload":True,
                        "confirmed_single_issuer_historical_completed":True,
                        "confirmed_shipmg_scope":True, "confirmed_radiologist_is_signer":True,
                        "confirmed_report_date_is_original":True, "confirmed_precomputed_turnaround":False,
                        "comparable_assignment_statuses":["SYNTH_COMPARABLE"]}}
    (OUT / "historical_config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    config["database"] = csv_path.name
    (OUT / "historical_csv_config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    print("Generated 150 synthetic historical completed exams in SQLite and CSV, with local configs.")


if __name__ == "__main__":
    main()
