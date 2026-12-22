"""Synthetic-only coverage contract and isolation tests."""
import csv
from datetime import date, timedelta
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pandas as pd
import pandas.testing as pdt

import localdb
import pilot_export
import site_coverage as c
from test_historical_pilot import historical, POLICY


def entry(day, site, group, evidence, candidates=None):
    d = date.fromisoformat(day)
    return dict(zip(c.FIELDS, (day, (d-timedelta(days=d.weekday())).isoformat(), site, group,
        evidence, c.SCOPE[site], group if candidates is None else candidates,
        "America/Los_Angeles" if group else "", "date", c.VERSION,
        hashlib.sha256(b"synthetic-label").hexdigest())))


def schedule():
    return [
        entry("2026-11-30", "NC", "PRMG", "Direct group assignment"),
        entry("2026-11-30", "KM", "RMG", "Direct group assignment"),
        entry("2026-12-01", "NC", "RMG", "Inferred alternating coverage"),
        entry("2026-12-01", "KM", "", "Conflicting groups", "PRMG|RMG"),
        entry("2026-12-02", "NC", "RMG", "Roster-linked assignment"),
        entry("2026-12-03", "NC", "", "Unresolved", "RMG"),
    ]


def write(path, rows, fields=c.FIELDS):
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


class CoverageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "site_coverage_plan.csv"

    def load(self, rows):
        write(self.path, rows)
        return c.load(self.path)

    def test_contract_duplicate_and_summary(self):
        rows = schedule()
        snapshot = self.load(rows + [rows[0]])
        self.assertEqual(len(snapshot.rows), 6)
        self.assertEqual(snapshot.duplicate_rows, 1)
        selected = c.selected_plan(snapshot, date(2026,11,30), date(2026,12,1))
        self.assertEqual(c.plan_summary(selected)["Observed site-days"].sum(), 4)
        self.assertIn("SHIPMG", c.plan_days(selected)["Planned group"].tolist())
        self.assertNotIn("RMG", c.plan_days(selected)["Planned group"].tolist())
        self.assertTrue(c.selected_plan(snapshot, date(2026,12,5), date(2026,12,6)).empty)

    def test_missing_empty_invalid_and_no_sensitive_columns(self):
        with self.assertRaises(c.CoverageError):
            c.load(self.path)
        self.assertEqual(len(self.load([]).rows), 0)
        row = dict(schedule()[0], UnexpectedStaffField="SYNTHETIC")
        write(self.path, [row], (*c.FIELDS, "UnexpectedStaffField"))
        with self.assertRaisesRegex(c.CoverageError, "approved group-only schema"):
            c.load(self.path)
        self.path.write_text("not,a,snapshot", encoding="utf-8")
        with self.assertRaises(c.CoverageError):
            c.load(self.path)

    def test_invalid_contract_and_conflicting_keys(self):
        base = schedule()[0]
        variants = [
            dict(base, CoverageDate="2026-02-30"),
            dict(base, MappingVersion="unknown"),
            dict(base, CoverageWeekStart="2026-11-29"),
            dict(base, CoverageModalityScope="ALL"),
            dict(base, CalendarZone="UTC"),
            dict(base, SourceLabelSHA256="bad"),
            dict(base, PlannedCoverageGroup="OTHER"),
            dict(base, CoverageCandidates="RMG"),
            dict(base, CoverageEvidenceStatus="Unresolved"),
            entry("2026-12-05", "NC", "RMG", "Inferred alternating coverage"),
            entry("2026-12-01", "KM", "RMG", "Inferred alternating coverage"),
        ]
        for variant in variants:
            with self.subTest():
                with self.assertRaises(c.CoverageError):
                    self.load([variant])
        with self.assertRaisesRegex(c.CoverageError, "contradictory site-date"):
            self.load([base, entry("2026-11-30","NC","RMG","Direct group assignment")])

    def test_original_date_comparison_and_productivity_invariants(self):
        raw = historical()
        raw["Facility"] = ["National City", "NC"]
        raw["Modality"] = ["CT", "XR"]
        cohort = pilot_export.normalize(raw, POLICY)
        before = cohort.copy(deep=True)
        totals = pilot_export.monthly(cohort).copy()
        plan = c.selected_plan(self.load(schedule()), date(2026,11,30), date(2026,12,3))
        result = c.exam_summary(cohort, plan)
        self.assertEqual(result["Exam rows"].sum(), 2)
        by = result.set_index("Coverage comparison")
        self.assertEqual(by.loc["Different group (date/modality)","Recorded WU"], 4)
        self.assertEqual(by.loc["Inferred plan — review","Rows with WU"], 0)
        self.assertTrue(pd.isna(by.loc["Inferred plan — review","Recorded WU"]))
        self.assertNotIn("Radiologist", result)
        self.assertNotIn("AccessionNumber", result)
        pdt.assert_frame_equal(cohort, before)
        pdt.assert_frame_equal(pilot_export.monthly(cohort), totals)
        empty_plan = self.load([]).frame()
        without = c.exam_summary(cohort, empty_plan)
        self.assertEqual(without["Exam rows"].sum(), 2)
        self.assertEqual(without["Recorded WU"].sum(), 4)
        self.assertEqual(set(without["Coverage comparison"]), {"Not comparable"})

    def test_scope_and_unknown_dates(self):
        base = pilot_export.normalize(historical(), POLICY).iloc[[0]].copy()
        reports = pd.concat([base] * 6, ignore_index=True)
        reports.attrs.update(base.attrs)
        reports["Facility"] = ["KRNY", "NC", "NC", "NC", "", "other"]
        reports["Modality"] = ["CT", "MR", pd.NA, "DX", "CT", "CT"]
        reports.loc[3, "ReportDay"] = pd.NaT
        result = c.exam_summary(reports, self.load(schedule()).frame())
        self.assertEqual(result["Exam rows"].sum(), 6)
        self.assertEqual(set(result["Coverage comparison"]),
                         {"Modality scope unknown", "Outside documented modality scope", "Modality unavailable",
                          "Not comparable", "Site outside mapping or unavailable"})

    def test_latest_requires_explicit_compatible_final(self):
        cohort = pilot_export.normalize(historical(), POLICY)
        cohort["Facility"] = "NC"
        cohort["Modality"] = "CT"
        cohort.attrs["reporting_basis"] = "latest_final_status"
        # A later addendum and a missing explicit Final state cannot be substituted.
        cohort.loc[1, "LatestReportStatus"] = pd.NA
        plan = self.load(schedule()).frame()
        result = c.exam_summary(cohort, plan)
        self.assertEqual(result["Exam rows"].sum(), 2)
        self.assertEqual(set(result["Evidence"]), {"Reporting date unresolved"})
        cohort.loc[1, "LatestReportStatus"] = "Final"
        cohort.loc[1, "FinalizedAtPacific"] = pd.Timestamp("2026-12-01 18:00")
        result = c.exam_summary(cohort, plan)
        self.assertIn("Inferred plan — review", result["Coverage comparison"].tolist())

    def test_filtered_date_basis_retains_snapshot_independence(self):
        cohort = pilot_export.normalize(historical(), POLICY)
        cohort["Facility"] = "NC"
        d = localdb.with_basis(cohort, "ReportDate")
        selected = d[d["Day"].eq(pd.Timestamp("2026-11-30"))]
        self.assertEqual(c.exam_summary(selected, self.load(schedule()).frame())["Exam rows"].sum(), 1)


if __name__ == "__main__":
    unittest.main()
