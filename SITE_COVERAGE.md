# Site coverage pilot — km-nc-v1

The optional KM/NC group plan is generated upstream by the rad-export-workspace
**Download coverage plan CSV** action. Rad-Data reads that output without
recomputing the rotation or importing individual staff schedules. This is a
local pilot, not a production integration or a new system of record.

## Run locally

1. Generate the group-only site coverage CSV from a validated QGenda
   reconciliation scan in the approved local environment. It contains site/date
   records, not exam accessions, reader IDs, or schedule names.
2. Put the CSV under the local ignored folder `pilot-data/` (or an approved
   external directory). Do not commit or upload real schedule data.
3. In the private historical/pilot config add (paths are relative to the
   config file, or absolute):

   ```json
   "site_coverage_csv": "pilot-data/site_coverage_plan.csv"
   ```

   This is an optional top-level property; omit or set it to null to disable.
   Do not change existing confirmed cohort policy or staging configuration.
4. Start the existing local application with its configured pilot exam source.
   Sign in as a local pilot administrator and open **Admin → Site coverage**.
   The existing Admin report-date range limits both the displayed site-days and
   exam comparison. Dates outside the exam range are not available in this view.
   Schedule evidence reloads when the view reruns; the CSV is never written by
   Rad-Data. A failed refresh withholds coverage rather than displaying stale
   results as current.

## Contract and interpretation

The loader accepts exactly the group-only `km-nc-v1` columns:
`CoverageDate`, `CoverageWeekStart`, `CoverageSite`,
`PlannedCoverageGroup`, `CoverageEvidenceStatus`, `CoverageModalityScope`,
`CoverageCandidates`, `CalendarZone`, `CoveragePrecision`,
`MappingVersion`, `SourceLabelSHA256`.

- One observation per site/Pacific calendar date. Exact duplicate records
  collapse; incompatible site/date records, unexpected columns, malformed
  data, unsupported versions and invalid calendar/scope/evidence combinations
  invalidate the optional snapshot. A header-only snapshot is valid but empty.
  Missing days are unknown, not zero or no planned work.
- Site aliases: KM, KRNY, Kearny Mesa; NC, National City. Normalized exact
  aliases only, no fuzzy matching. KM scope remains unknown; NC scope is CT
  and radiography (XR, CR, DX and equivalent explicit X-ray labels).
- RMG is shown as SHIPMG. PRMG is retained as a planned group, not attributed
  as a signing group. The exam import already restricts the cohort to SHIPMG,
  using explicit row evidence or operator-confirmed export scope. Rad-Data
  cannot independently validate the roster history from this aggregate file.
- Original report-day comparison uses the normalized historical/legacy
  completed cohort's verified or explicitly confirmed original date. In
  latest-final mode it requires an explicit Final and compatible latest
  Pacific finalization date. An unverified addendum date is never substituted.
- Direct or roster-linked NC observations with an eligible modality can be
  described as same/different group (date/modality). Inferred NC is review-only.
  KM and out-of-scope modalities are not comparable. The comparison is not
  verified shift overlap, attendance, formal assignment or coverage variance.
- The view provides observed site-day counts and group-only exam aggregates by
  site, modality classification, evidence and comparison status. Recorded WU
  and number of valued rows remain separate; missing WU is unknown. No exam IDs
  or reader names are included in the new aggregate output.
- The source label hash identifies provenance labels, not CSV contents. The
  snapshot cannot establish completeness or whether an upstream optional input
  was withheld. Review upstream warnings before interpreting any comparison.

## Safety boundaries

No database schema change, persistent coverage table, release promotion, live
vendor calls, writeback, production access, or authentication change. The access
layer allows this read only for existing local pilot administrators. The
member/home views and core exam import, historical staging, baseline
productivity and export policy do not use coverage. An absent, unreadable or
invalid optional file cannot block the core exam dataset.

## Verification

Synthetic test module: `tests/test_site_coverage.py` verifies the contract,
duplicate collapse, missing/invalid sources, provenance and modality/date
constraints, no identifier output, preservation of exam rows and WU, and
historical versus latest-final semantics. The Admin UI/access regression in
`tests/test_pilot_ui.py` exercises admin-only visibility, valid and failed
refresh, and unchanged productivity when Streamlit test dependencies are
available. Use the existing locked project environment:

```sh
uv sync --locked
uv run pytest -q tests/test_site_coverage.py tests/test_pilot_ui.py tests/test_historical_pilot.py tests/test_pilot_export.py
```

No live data was used. A production architecture and independent scope and
coverage validation require separate approval.
