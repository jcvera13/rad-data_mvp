"""Synthetic-only unit tests, runnable with stdlib unittest and the existing pandas dependency."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
import pandas as pd
import pilot_export as p

POLICY = {"confirmed_single_issuer_latest_final": True, "confirmed_radiologist_is_signer": True,
          "final_states": ["SYNTH_FINAL"], "comparable_assignment_statuses": ["SYNTH_COMPARABLE"]}


def rows():
    defaults = {c: None for c in p.FIELDS}
    defaults.update(CPT=12345, Modality="CT", Facility="SYNTH_SITE", ExamCode="SYNTH_CT",
                    ExamDescription="synthetic exam", Radiologist="SYNTH_A", signing_radiologist="SYNTH_A",
                    assigned_radiologist="SYNTH_B", AssignmentSignedDateTimeRaw=None, WorkUnits=2.0, WorkRVU=1.0,
                    FinalizedAtUTC="2026-12-01T07:30:00Z", FinalizedAtPacific="2026-11-30T23:30:00-08:00",
                    ReportDate="2026-12-01", ReportYearMonth="2026-12", RadiologistGroup="SHIPMG",
                    ReportState="SYNTH_FINAL", assignment_match_status="SYNTH_COMPARABLE",
                    SourceCoverage="SYNTH_SOURCE", CPTStatus="SYNTH_CPT", WorkRVURelease="SYNTH_RELEASE",
                    WorkRVUStatus="SYNTH_MAPPING")
    return pd.DataFrame([{**defaults, "AccessionNumber": "SYNTH_01"},
                         {**defaults, "AccessionNumber": "SYNTH_02", "WorkRVU": None,
                          "assignment_match_status": "SYNTH_UNKNOWN", "WorkUnits": None},
                         {**defaults, "AccessionNumber": "SYNTH_03", "signing_radiologist": "SYNTH_C"}])


class PilotTests(unittest.TestCase):
    def test_date_and_unavailable_metrics(self):
        d = p.normalize(rows(), POLICY)
        self.assertEqual(d["ReportYearMonth"].tolist(), ["2026-11"] * 3)
        self.assertTrue(d["Study"].isna().all())
        self.assertTrue(d["JobMins"].isna().all())
        self.assertTrue(d["Obs"].isna().all())
        self.assertEqual(d["FinalizedAtPacific"].dt.hour.tolist(), [23] * 3)

    def test_assignment_evidence_and_summary(self):
        d = p.normalize(rows(), POLICY)
        self.assertEqual(d["AssignmentComparable"].tolist(), [True, False, False])
        self.assertEqual(d["AssignedTo"].dropna().tolist(), ["synth_b"])
        self.assertEqual(p.assignment_matrix(d)["Exams"].sum(), 1)
        flow = p.assignment_flow(d).set_index("Reader")
        self.assertEqual(flow.loc["synth_a", "Net cross-coverage WU"], 2)
        self.assertEqual(flow.loc["synth_b", "Net cross-coverage WU"], -2)
        self.assertEqual(p.readiness(d).set_index("Check").loc["wRVU present", "Rows"], 2)
        self.assertEqual(p.signing_hours(d)["Exams"].sum(), 3)
        self.assertEqual(p.dictionary_comparison(d)["Exams"].sum(), 2)

    def test_fail_closed(self):
        for field, value in [("RadiologistGroup", "OTHER"), ("ReportState", "SYNTH_ADDENDUM"),
                             ("AccessionNumber", "SYNTH_02"), ("FinalizedAtUTC", "2026-12-01"),
                             ("FinalizedAtPacific", "2026-11-30T23:30:00-07:00"),
                             ("FinalizedAtPacific", "2026-11-30T22:30:00-08:00")]:
            with self.subTest(field=field):
                d = rows()
                d.loc[0, field] = value
                with self.assertRaises(ValueError):
                    p.normalize(d, POLICY)
        with self.assertRaises(ValueError):
            p.normalize(rows(), {})

    def test_dst_fall_back(self):
        d = rows()
        d.loc[0, "FinalizedAtUTC"] = "2026-11-01T08:30:00Z"
        d.loc[0, "FinalizedAtPacific"] = "2026-11-01T01:30:00-07:00"
        d.loc[1, "FinalizedAtUTC"] = "2026-11-01T09:30:00Z"
        d.loc[1, "FinalizedAtPacific"] = "2026-11-01T01:30:00-08:00"
        self.assertEqual(p.normalize(d, POLICY)["FinalizedAtPacific"].iloc[:2].dt.hour.tolist(), [1, 1])

    def test_read_only_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "synthetic.db"
            with sqlite3.connect(path) as con:
                rows().assign(qgenda_staff="SYNTH_STAFF", ReferringPhysicianNPI=999).to_sql(p.TABLE, con, index=False)
            d = p.load(str(path), POLICY)
            self.assertFalse({"qgenda_staff", "ReferringPhysicianNPI", "assigned_radiologist",
                              "signing_radiologist", "AssignmentSignedDateTimeRaw"} & set(d))
            self.assertEqual(len(d), 3)


if __name__ == "__main__":
    unittest.main()
