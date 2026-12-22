# Rad-Data MVP: reconciled SHIPMG pilot (local development)

## Scope
Based on rad-data_demo main, this milestone is a **read-only local/test prototype**. No live data, external integration, SQL schema changes, production release changes or deployment. Existing legacy and production paths remain separate. Never run the development login mode with real data on a shared server. Any actual-data run needs a separately approved environment and release review.

## Windows quick start (Python 3.13)
Install the repository's existing dependencies, preferably from the checked-in lock using uv. In PowerShell:

```powershell
uv sync --locked
uv run python make_pilot_demo.py
$env:RAD_DATA_CONFIG = (Resolve-Path "demo/generated/pilot_config.json").Path
$env:RAD_DATA_HASH_KEY = (uv run python -c "import secrets; print(secrets.token_hex(32))")
uv run streamlit run app.py
```

The generator creates 150 synthetic exam rows; it refuses to overwrite an existing database. Select synthetic_admin or synthetic_member in the demo sign-in. Admin pages include productivity, assignment vs read, signing hours, data readiness and WU vs wRVU. Home group reporting requires minimum readers and exam-cell counts. My data shows only the mapped reader's records and aggregate productivity. New pilot row-level export is intentionally unavailable. No production or operational files are touched.

The original demo is still available: clear RAD_DATA_CONFIG and retain the synthetic rad_data.json configuration before restarting. To run legacy and pilot tests: uv run pytest -q.

## Historical Completed pilot (recommended for retrospective analytics)

Generate the separate synthetic dataset after dependency setup:

```powershell
uv run python make_historical_demo.py
$env:RAD_DATA_CONFIG = (Resolve-Path "demo/generated/historical_config.json").Path
$env:RAD_DATA_HASH_KEY = (uv run python -c "import secrets; print(secrets.token_hex(32))")
uv run streamlit run app.py
```

This fixture includes original dates, later addenda, date-only signing evidence, acquisition dates, checkout proxies and partially populated values. Admin views add acquisition vs reporting, turnaround, addendum audit and consolidated capability/readiness reports. The previous synthetic generator and legacy app remain available. No generated databases or reader rosters are committed.

## CSV quick start and source replacement

The synthetic generator creates both SQLite and CSV with the same rows. Use the CSV configuration instead of the SQLite configuration:

```powershell
$env:RAD_DATA_CONFIG = (Resolve-Path "demo/generated/historical_csv_config.json").Path
uv run streamlit run app.py
```

For an approved isolated local file run, set the existing `database` configuration field to the CSV path (absolute or relative to the config file). No intermediate SQLite conversion is needed. Place private inputs in ignored `pilot-data/`, not Git. The same reporting-basis confirmations apply to both formats. CSV headers must match known export fields/aliases, but unknown extra columns are ignored; duplicate/blank headers, malformed row widths, invalid UTF-8 and duplicate/blank accession identities reject the dataset. UTF-8 CSV values are initially text; leading zeros in CPT and accession are retained before pseudonymization. Missing optional fields remain unknown.

The app caches the last validated, pseudonymized source per browser session and account/configuration, checks file metadata on reruns, and reloads after a change. A failed refresh is visibly acknowledged and uses the last validated source if one exists in the session; otherwise analytics do not start. Use immutable completed exports delivered via atomic replacement. This local workflow is not an append/merge, persistent release store, manifest validation or completeness certification; a structurally valid but incomplete file cannot be identified without independent source coverage. Retain prior exports outside the application for rollback.

The generated synthetic configs enable an optional admin-only **Synthetic CSV import** sidebar: upload a fabricated UTF-8 CSV up to 25 MiB, validate it, review eligible/withheld counts and capability coverage, then explicitly activate it or restore the configured source. Rejected uploads do not change the active data. Activation is session-only, cleared on account/config change, and never changes the original file or other sessions. The private template disables uploads by default; development identity selection is not a production authorization boundary. Never upload actual data into the demo. The production snapshot importer and its stricter contract remain unchanged.

## Persistent historical staging

See [HISTORICAL_STAGING.md](HISTORICAL_STAGING.md) for the isolated versioned release workflow. The local CSV/SQLite session import described above remains available. Production remains separate.

## Adapter contract (pilot_export.py)

The local capability-aware adapter reads UTF-8 CSV (with or without BOM) or an approved SQLite table in read-only mode. The default table is `shipmg_pilot_export(table)`; a single alternative table is recognized automatically, or `pilot_export.table` can identify a specific table. The import projects known fields only, recognizes the old snake-case and updated Extended assignment headers and the historical Legacy policy fields, and never retrieves referral identifiers, QGenda staff, raw assignment evidence or original signer names into analytics output. Raw accession is HMAC-pseudonymized by the access layer. Schema is inspected once per load; absent fields are filled with unknown values, not zeros.

### Explicit reporting basis

Schema detection does not guess business meaning. Select one mode and attest the scope, one-row-per-exam issuer grain, and canonical reader attribution:

| Mode | Required grain confirmation | Date basis |
|---|---|---|
| `latest_final_status` (default, existing pilot config) | `confirmed_single_issuer_latest_final` and approved `final_states` | Offset-validated latest Royal finalization; no verified original-final claim |
| `historical_completed` | `confirmed_single_issuer_historical_completed` | Verified OriginalReportDate, or ReportDate only with explicit confirmation |
| `legacy_completed` (opt-in capability adapter) | `confirmed_single_issuer_legacy_completed` | Confirmed original ReportDate; original verification unknown unless supplied |

All require `confirmed_radiologist_is_signer`. When group evidence is absent, explicitly attest SHIPMG scope with `confirmed_shipmg_scope`. If the group is supplied and non-SHIPMG, the import fails closed. When OriginalReportDate/OriginalFinalVerified is unavailable, set `confirmed_report_date_is_original` only after validating the source calendar-date convention; then dated exam volume and WU/wRVU remain available without claiming original verification. Date strings in this adapter use ISO YYYY-MM-DD; full timestamps require explicit offsets and seconds for hour or elapsed-duration analytics. The original non-pilot legacy workflow and its existing parsing behavior are unchanged. For the opt-in legacy adapter, set `confirmed_study_date_is_acquisition` only when the older StudyDateTime field really means imaging completion; otherwise acquisition and checkout analytics remain unavailable.

An eligible Historical Completed release can contain latest Royal Final and Addendum states. The latest timestamp never overwrites the original report date. Explicit evidence contradictions (unverified original, original signing reader mismatch, conflicting dates or release basis, noncompleted latest state) withhold affected rows, with import-wide aggregate counts in Data readiness. Missing/duplicate accession, missing canonical reader, non-SHIPMG group, or unconfirmed grain are structural safety failures. The existing strict latest-status mode retains its previous fail-closed behavior if latest timestamps cannot establish a date and no confirmed original ReportDate fallback is available.

### Optional capabilities

- Source coverage, CPT, WU, wRVU, facility, modality and assignment evidence are independent. Missing fields remain unknown; numeric invalid values are null. Paired WU/wRVU comparisons use positive wRVU and report the denominator.
- Assignment comparison requires an explicitly configured comparable status, consistent signing identity and known assignee. Conflicting old/new header aliases are withheld from that metric, not from original productivity.
- Original hourly signing requires an offset-qualified OriginalSignedDateTime consistent with the confirmed original date and affirmative OriginalFinalVerified; date-only or unverified records still contribute to daily/monthly productivity when otherwise eligible.
- Acquisition date is not PACS arrival. Prefer compatible StudyDateTime; the documented ImagingCompletedDateTime checkout field may supply the Pacific calendar date proxy when study date is absent and there is no contradiction. No midnight signing or acquisition timestamp is fabricated. Conflicting acquisition/checkout evidence leaves the acquisition metric blank, not the rest of productivity.
- Calendar days are computed from acquisition to original report date. Checkout-to-original-signing elapsed minutes/hours use normalized instants in chronological order. An operator may attest precomputed proxy intervals using `confirmed_precomputed_turnaround`; contradictory values, timestamps or dates remain unavailable. JobTimeSecs/JobTimeMins are separately recorded duration, never inferred from checkout. No validated PACS availability-to-sign TAT is claimed.
- Latest report status and inferred addendum count are separate. Missing counts remain null; inconsistent occurrence/count or explicitly insufficient evidence withholds the inferred count. Latest Addendum confirms observed addendum state even when zero duplicates or an unknown count is recorded. No additional exam, WU/wRVU, date or author is inferred from addenda.
- Data readiness distinguishes absent fields, null/blank fields, invalid/conflicting evidence, withheld rows, and available/partial/unavailable analytics. Counts are for the selected report-date cohort except clearly marked full-input diagnostics. Acquisition vs original-report chart filters both calendar dates independently, but only represents the completed-exam cohort, not true queue/backlog or extract completeness.
- Production release store, authentication, authorization, group minimum-cell rules, and production deployment configuration are unchanged. Global import diagnostics and admin provenance fields do not enter member/group views. New analytics execute only when selected and when eligible evidence exists; no raw row export was added.

Use `rad_data.historical.example.json` as the private local configuration template. All confirmations start false and comparable statuses start empty. Do not copy the synthetic confirmations to actual datasets without reviewing their documented release provenance.

## Before considering actual-data integration
Review status categories (aggregate counts only), sign attribution and issuer scope, verify final-report policy and compare daily totals with an independent reference, document timezone formats, approve privacy controls and deployment environment. Decide on release manifest and stable exam/version key. Confirm actual StudyDateTime/checkout and JobTimeSecs evidence and coverage before interpreting operational metrics. The example pilot config intentionally has false confirmations and empty status lists, so it does not release unvalidated data.

## Tests
Focused adapter and UI tests are in tests/test_pilot_export.py, tests/test_historical_pilot.py and tests/test_pilot_ui.py. They use synthetic fixture values only. The full suite includes existing release and legacy reporting tests.

### Verification performed
In the available Python 3.12 environment with existing project dependencies installed (not the locked Python 3.13 target), `python -m pytest -q` reported **86 passed, 1 skipped, 41 subtests passed**. The suite includes synthetic CSV/SQLite parity, malformed CSV rejection, cached refresh recovery, upload preview and account isolation, and historical Streamlit UI tests. SQL Server integration service was unavailable; no production connection was attempted. `python -m compileall -q .` and `git diff --check` also completed. Windows/locked Python 3.13 and actual-data validation remain outstanding.
