"""Synthetic regression tests: historical completed exports and optional capabilities."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

import pandas as pd
import pilot_export as p
import localdb as ldb

POLICY = {
    "reporting_basis": "historical_completed",
    "confirmed_single_issuer_historical_completed": True,
    "confirmed_radiologist_is_signer": True,
    "confirmed_shipmg_scope": True,
    "confirmed_report_date_is_original": True,
    "comparable_assignment_statuses": ["SYNTH_MATCH"],
}


def historical():
    row = dict(AccessionNumber="SYNTH_01", Radiologist="SYNTH_A", Modality="CT",
               Facility="SYNTH_SITE", CPT="01234", ExamCode="SYNTH_CODE", ExamDescription="synthetic exam",
               ReportDate="2026-11-30", ReportYearMonth="2026-11",
               OriginalReportDate="2026-11-30", OriginalFinalVerified="Yes",
               OriginalSigningRadiologist="SYNTH_A", OriginalSignedDateTime="2026-11-30T23:30:00-08:00",
               LatestReportStatus="Addendum", ReportState="Addendum",
               FinalizedAtUTC="2026-12-02T08:00:00Z", FinalizedAtPacific="2026-12-02T00:00:00-08:00",
               LatestFinalizedDateTime="2026-12-02T00:00:00-08:00", RadiologistGroup="SHIPMG",
               AssignedRadiologist="SYNTH_B", SigningRadiologist="SYNTH_A",
               AssignmentMatchStatus="SYNTH_MATCH", ExportBasis="Historical completed — corroborated original, not Royal version verification",
               StudyDateTime="2026-11-30", StudyDateMatchStatus="Agrees",
               StudyDateSource="RadFetch / compatible source + Royal checkout",
               ImagingCompletedDateTime="2026-11-30T22:00:00-08:00",
               ReportTurnaroundMins=90, ReportTurnaroundHrs=1.5, TurnaroundDays=0,
               AssignedReadOccurrenceCount=3, InferredAddendumCount=2,
               AddendumEvidenceStatus="Latest successful Assigned-Read snapshot",
               HasAddendum="Yes", WorkUnits=4, WorkRVU=2, JobTimeSecs=120)
    other = dict(row, AccessionNumber="SYNTH_02", OriginalReportDate="2026-12-01", ReportDate="2026-12-01",
                 OriginalSignedDateTime=None, LatestReportStatus="Final", ReportState="Final",
                 StudyDateTime=None, ImagingCompletedDateTime="2026-11-30T21:00:00-08:00",
                 StudyDateMatchStatus="Royal checkout only", StudyDateSource="Royal checkout calendar date proxy",
                 ReportTurnaroundMins=None, ReportTurnaroundHrs=None, TurnaroundDays=1,
                 InferredAddendumCount=None, AssignedReadOccurrenceCount=None, AddendumEvidenceStatus=None,
                 HasAddendum=None, WorkUnits=None, WorkRVU=None, JobTimeSecs=None)
    return pd.DataFrame([row, other])


class HistoricalPilotTests(unittest.TestCase):
    def test_historical_attribution_and_date_only(self):
        d = p.normalize(historical(), POLICY)
        self.assertEqual(d["ReportYearMonth"].tolist(), ["2026-11", "2026-12"])
        self.assertEqual(d["FinalizedAtPacific"].dt.day.tolist(), [2, 2])
        self.assertEqual(d["SigningPacific"].notna().tolist(), [True, False])
        self.assertEqual(p.signing_hours(d)["Exams"].sum(), 1)
        self.assertEqual(len(d), 2)
        self.assertEqual(d["WorkUnits"].sum(), 4)
        self.assertEqual(d["InferredAddendumCount"].iloc[0], 2)
        self.assertTrue(pd.isna(d["InferredAddendumCount"].iloc[1]))
        self.assertEqual(d["AssignedTo"].tolist(), ["synth_b", "synth_b"])
        self.assertEqual(d["TurnaroundDays"].tolist(), [0, 1])
        self.assertAlmostEqual(d["ReportTurnaroundMins"].iloc[0], 90)
        self.assertTrue(pd.isna(d["ReportTurnaroundMins"].iloc[1]))
        self.assertEqual(d["JobMins"].iloc[0], 2)
        self.assertTrue(d["Obs"].isna().all())

    def test_legacy_minimal_projection(self):
        # A trusted historical legacy export may omit all extended fields.
        raw = historical().loc[:, ["AccessionNumber", "Radiologist", "ReportDate", "WorkUnits"]]
        d = p.normalize(raw, POLICY)
        self.assertEqual(len(d), 2)
        self.assertEqual(d["OriginalFinalVerified"].tolist(), ["Unknown", "Unknown"])
        self.assertTrue(d["SigningPacific"].isna().all())
        self.assertTrue(d["AssignedTo"].isna().all())
        self.assertTrue(d["InferredAddendumCount"].isna().all())
        self.assertTrue(d["ReportTurnaroundMins"].isna().all())
        self.assertEqual(d["HasAddendum"].tolist(), ["Unknown", "Unknown"])
        caps = p.capabilities(d).set_index("Capability")
        self.assertEqual(caps.loc["WU", "Status"], "Partial")
        self.assertEqual(caps.loc["Checkout-to-signing proxy", "Status"], "Unavailable")
        diag = p.field_diagnostics(d).set_index("Field")
        self.assertEqual(diag.loc["OriginalSignedDateTime", "Column"], "Absent")
        self.assertEqual(p.addendum_audit(d)[0]["Exams"].sum(), 2)
        self.assertTrue(p.intervals(d).empty)

    def test_each_enrichment_field_individually_optional(self):
        base = historical()
        for field in base.columns:
            if field in p.CORE:
                continue
            with self.subTest(field=field):
                d = p.normalize(base.drop(columns=field), POLICY)
                self.assertEqual(len(d), 2)
                self.assertEqual(d["ReportDay"].notna().sum(), 2)

    def test_missing_verification_does_not_claim_original_hour(self):
        d = p.normalize(historical().drop(columns="OriginalFinalVerified"), POLICY)
        self.assertEqual(len(d), 2)
        self.assertTrue(d["SigningPacific"].isna().all())
        self.assertTrue(d["OriginalFinalVerified"].eq("Unknown").all())

    def test_matching_legacy_policy(self):
        raw = historical().loc[:, ["AccessionNumber", "Radiologist", "ReportDate", "WorkUnits"]]
        policy = {**POLICY, "reporting_basis":"legacy_completed", "confirmed_single_issuer_legacy_completed":True}
        self.assertEqual(len(p.normalize(raw, policy)), 2)
        with self.assertRaises(ValueError):
            p.normalize(raw, {**policy, "confirmed_shipmg_scope": False})

    def test_legacy_study_semantics_require_confirmation(self):
        raw = historical().loc[:, ["AccessionNumber", "Radiologist", "ReportDate", "WorkUnits", "StudyDateTime"]]
        policy = {**POLICY, "reporting_basis":"legacy_completed", "confirmed_single_issuer_legacy_completed":True}
        self.assertTrue(p.normalize(raw, policy)["StudyDay"].isna().all())
        self.assertEqual(p.normalize(raw, {**policy, "confirmed_study_date_is_acquisition":True})["StudyDay"].notna().sum(), 1)

    def test_bad_optional_values_do_not_block_productivity(self):
        raw = historical()
        raw.loc[0, "OriginalSignedDateTime"] = "2026-12-01T00:10:00-08:00"
        raw.loc[0, "LatestFinalizedDateTime"] = "bad"
        raw.loc[0, "StudyDateMatchStatus"] = "Conflict"
        raw["InferredAddendumCount"] = raw["InferredAddendumCount"].astype(object)
        raw.loc[0, "InferredAddendumCount"] = "bad"
        raw["WorkRVU"] = raw["WorkRVU"].astype(object)
        raw.loc[0, "WorkRVU"] = "-5"
        d = p.normalize(raw, POLICY)
        self.assertEqual(len(d), 2)
        self.assertTrue(d["SigningPacific"].isna().all())
        self.assertTrue(pd.isna(d["StudyDay"].iloc[0]))
        self.assertTrue(pd.isna(d["InferredAddendumCount"].iloc[0]))
        self.assertTrue(pd.isna(d["WorkRVU"].iloc[0]))
        self.assertEqual(d["WorkUnits"].sum(), 4)
        self.assertEqual(p.field_diagnostics(d).set_index("Field").loc["InferredAddendumCount","Invalid/conflicting"], 1)

    def test_explicit_core_contradiction_withheld(self):
        raw = historical()
        raw.loc[0, "OriginalFinalVerified"] = "No"
        d = p.normalize(raw, POLICY)
        self.assertEqual(len(d), 1)
        self.assertEqual(d.attrs["import_diagnostics"]["excluded_rows"], 1)
        self.assertEqual(p.import_issues(d).set_index("Issue").loc["Original final explicitly unverified","Rows"], 1)

    def test_conflicting_aliases_disable_assignment_only(self):
        raw = historical()
        raw["assigned_radiologist"] = "SYNTH_C"
        d = p.normalize(raw, POLICY)
        self.assertEqual(len(d), 2)
        self.assertTrue(d["AssignedTo"].isna().all())
        self.assertEqual(p.field_diagnostics(d).set_index("Field").loc["assigned_radiologist","Invalid/conflicting"], 2)

    def test_addendum_evidence_conflict_and_zero(self):
        raw = historical()
        raw.loc[0, "InferredAddendumCount"] = 0
        d = p.normalize(raw, POLICY)
        self.assertTrue(pd.isna(d["InferredAddendumCount"].iloc[0]))
        self.assertEqual(d["HasAddendum"].iloc[0], "Yes")
        raw.loc[0, "AssignedReadOccurrenceCount"] = 1
        d = p.normalize(raw, POLICY)
        self.assertEqual(d["InferredAddendumCount"].iloc[0], 0)
        self.assertEqual(d["HasAddendum"].iloc[0], "Yes")

    def test_independent_date_range_and_tat(self):
        d = p.normalize(historical(), POLICY)
        trend = p.throughput(d, "2026-11-30", "2026-11-30")
        self.assertEqual(trend.iloc[0].to_dict(), {"Imaging completed":2, "Original reports finalized":1})
        metrics = p.intervals(d)
        self.assertEqual(metrics.set_index("Metric").loc["Checkout-to-signing proxy (min)","Eligible"], 1)
        self.assertEqual(metrics.set_index("Metric").loc["Calendar-day turnaround (days)","Eligible"], 2)

    def test_precomputed_tat_explicit_and_conflict(self):
        raw = historical()
        raw.loc[0, "OriginalSignedDateTime"] = None
        no = p.normalize(raw, POLICY)
        yes = p.normalize(raw, {**POLICY, "confirmed_precomputed_turnaround":True})
        self.assertTrue(pd.isna(no["ReportTurnaroundMins"].iloc[0]))
        self.assertEqual(yes["ReportTurnaroundMins"].iloc[0], 90)
        raw.loc[0, "ReportTurnaroundHrs"] = 2
        conflict = p.normalize(raw, {**POLICY, "confirmed_precomputed_turnaround":True})
        self.assertTrue(pd.isna(conflict["ReportTurnaroundMins"].iloc[0]))

    def test_latest_pilot_date_fallback_requires_confirmation(self):
        raw = historical().loc[:, ["AccessionNumber", "Radiologist", "ReportDate", "WorkUnits"]]
        pol = {**POLICY, "reporting_basis":"latest_final_status", "confirmed_single_issuer_latest_final":True,
               "final_states":["Final"]}
        d = p.normalize(raw, pol)
        self.assertEqual(len(d), 2)
        self.assertTrue(d["SigningPacific"].isna().all())
        with self.assertRaises(ValueError):
            p.normalize(raw, {**pol, "confirmed_report_date_is_original":False})

    def test_sqlite_optional_projection_and_fixed_allowlist(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "synthetic # db.sqlite"
            raw = historical().drop(columns=["OriginalSignedDateTime", "StudyDateMatchStatus"])
            raw["qgenda_staff"] = "SYNTH_STAFF"
            raw["ReferringPhysicianNPI"] = "SYNTH_REFERRER"
            with sqlite3.connect(path) as conn:
                raw.to_sql('legacy export', conn, index=False)
            d = p.load(str(path), POLICY)
            self.assertEqual(len(d), 2)
            self.assertFalse({"qgenda_staff", "ReferringPhysicianNPI", "OriginalSigningRadiologist"} & set(d.columns))
            self.assertTrue(d["SigningPacific"].isna().all())

    def test_checkout_only_without_optional_status(self):
        raw = historical().drop(columns=["StudyDateTime", "StudyDateMatchStatus", "StudyDateSource"])
        d = p.normalize(raw, POLICY)
        self.assertEqual(d["StudyDateTime"].tolist(), ["2026-11-30", "2026-11-30"])
        self.assertTrue(d["StudySource"].str.contains("proxy").all())
        self.assertEqual(d["ReportTurnaroundMins"].iloc[0], 90)

    def test_dst_elapsed_uses_instant_not_wall_clock(self):
        raw = historical().iloc[:1].copy()
        raw["ReportDate"] = raw["OriginalReportDate"] = raw["StudyDateTime"] = "2026-11-01"
        raw["OriginalSignedDateTime"] = "2026-11-01T01:30:00-08:00"
        raw["ImagingCompletedDateTime"] = "2026-11-01T01:30:00-07:00"
        raw["ReportTurnaroundMins"] = raw["ReportTurnaroundHrs"] = None
        d = p.normalize(raw, POLICY)
        self.assertEqual(d["ReportTurnaroundMins"].iloc[0], 60)


if __name__ == "__main__":
    unittest.main()
