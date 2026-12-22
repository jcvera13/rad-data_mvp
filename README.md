# rad-data (local prototype)

A runnable local version of the web app in the migration plan: a landing page with nine anonymised tiles, a
**My data** pathway (own exams only) and an **Admin** pathway (whole group, real reader IDs, no accession number).
It builds on the existing examaudit pieces: the 16-column exam table, `localdb.py` (date cleaning, fallback, quality checks)
and `examcalc.py` (lookup matching). The demo data is fabricated.

## Try it

```
uv sync --locked
uv run python make_demo_db.py  # fabricated database and lookup in demo/generated/
uv run python checks.py       # existing access-rule and tile checks
uv run python -m pytest -q    # report import, data access and metric tests
uv run streamlit run app.py
```

Pick who you are in the sidebar ("Sign in as"): `demo_rad01` is a member, `demo_rad02` is an admin who is also a reader,
`demo_admin` is an admin with no reader ID, `unmapped.person` gets no data. Shortcut for testing: `?as=demo_rad01%28member%29&tile=gaps&days=90`.

## Local reconciled export analytics

See [PILOT_MVP.md](PILOT_MVP.md) for the historical-completed and backward-compatible local pilot adapters (CSV or SQLite), optional capability rules, session-local validation and synthetic-only quick starts.

## Persistent historical staging (feature branch)

See [HISTORICAL_STAGING.md](HISTORICAL_STAGING.md) for the isolated synthetic persistent staging and rollback workflow. The production contract remains unchanged.

## Report-fed pilot

The first production release consumes scheduled CSV snapshots from the existing warehouse. See the [pilot runbook](deploy/README.md) for the reporting database, CSV contract, OIDC setup, and release gates. The synthetic demo retains the original ten-tile workflow.

## Files

| File | Role |
| --- | --- |
| `app.py` | Pages: Home (tiles), My data, Admin. Admin is only in the menu for admins and refuses anyone else |
| `access.py` | Sign-in, config, and the one place that decides which rows each person gets; accession hashing; audit log |
| `tiles.py` | The tile queries as plain pandas, with the anonymity rules (also testable without Streamlit) |
| `rad_data.json` | Demo configuration. `rad_data.production.example.json` is the production template |
| `localdb.py`, `examcalc.py` | Unchanged from examaudit |
| `make_demo_db.py`, `checks.py` | Fabricated data and the checks |
| `.streamlit/` | Local server settings; `secrets.toml.example` for single sign-on later |

## Rules implemented

- **Member:** only rows where `Radiologist` equals their mapped reader ID. **Admin:** all rows, real IDs (anonymise toggle off by default). **Unmapped login:** no data at all.
- **Accession:** replaced by a keyed one-way hash when the file is read; no page can show it. Set `RAD_DATA_HASH_KEY` for real use.
- **My Data:** View your most-read exam descriptions over the last three months, ending on your newest exam date. Choose 5, 10, 20, or 30 descriptions. The sidebar date range does not affect this list. Reports show WU and recorded read hours separately.
- **Tiles:** group totals only; readers shown as R01...; any view comparing readers needs `min_readers` (5); any cell under `min_cell` (10) exams is hidden or merged into Other.
- **Audit log** (`audit_log.csv`): sign-ins, admin page views, every export; a row-level admin export needs a typed reason.
- **Default range** is 180 days ending at the newest exam in the database (set `default_days`).

## What is not real yet

- **The filter is Python on a local file,** so it shows the rules and page behaviour but is not a security boundary. On a server the same rules go into database views or row-level security.
- **Single sign-on (`auth_mode: "oidc"`) is written but untested;** it needs IT's identity provider and `secrets.toml`.
- **Fluency extract:** the app reads a SQLite table named by `localdb.load`; map the CSV to the 16 columns first (`export_recent.py` from examaudit does this for the 3-month window).
- **Not built:** agentic report, snapshot comparison, the weekend/IsMinor options, and a facility split beyond the Mix tile.
## What the three timestamps mean
- `ScheduledDateTime`: the technologist completed the exam (last image obtained).
- `StudyDateTime`: the exam became available for review on PACS. This is "arrival" for the When exams arrive tile (weekday by hour) and the start of Turnaround.
- `ObservationDateTime`: the radiologist's report was finalized (the sign time). `ReportDate` is its date, and the date basis for ranges and trends.
- When `StudyDateTime` is empty, `localdb.load` borrows `ObservationDateTime`, then `ReportDate`, and records it in `StudySource`. Those rows are left out of Arrival and Turnaround because their time is not the availability time.

## Sign-date basis, Produced vs read, Assignment vs read
- **Sign date:** ranges, trends and My data use `ReportDate` (the sign date). Only the "produced" line in Produced vs read uses the study date.
- **Produced vs read (tile 1):** weekly WU by study date vs sign date, All modalities plus each modality with at least `min_cell` exams read, and a totals table (Produced, Read, Read minus produced). Produced is understated in the newest weeks (late signs not yet in).
- **Turnaround time (tile 7):** from *available for review* (`StudyDateTime`) to *report finalized* (`ObservationDateTime`), by modality, facility and the hour the exam became available (median, 90th percentile, % within 1 day), in hours. If either time of day is missing it falls back to calendar days from the study date to the sign date and says so in the note.
- **Cross-coverage (tile 8):** share of exams read by someone other than the assignee, overall and by modality, facility and week. Group level, no names, exams with no assignee are not counted.
- **Lookup check (tile 9, uses `examcalc.py`):** every exam description is matched to the reference with the examcalc rules. The tile shows exact, wildcard and unmatched counts, exams whose recorded WU differs from the reference value by more than `value_tolerance_pct` (default 5, optional key in `rad_data.json`), the wildcard rows doing the matching, and repeated names in the reference. The demo deliberately records two exams off the lookup (`mr knee w/o contrast`, `us thyroid`).
- **Find an exam (tile 10, interactive):** the work unit lookup as a searchable table. Search by words in the exam name (any order, `-word` leaves a word out), filter by Modality, Body part, Contrast, Log and a WU range, tick "Only exams read in the chosen dates", and see the count, lowest, median and highest WU, a strip chart by modality and a CSV download. "Reads in range" is the group's read count per exam, blank under the minimum cell size. Columns the reference lacks are worked out from the exam name (Modality from the prefix, Body part from keywords, Contrast from w/, w/o, w/wo) and labelled as such. The reference reader accepts the `ExamValue(WU)` header.
- **My data layout:** a Minimalist / Verbose toggle at the top of My data. Verbose is the full page (default). Minimalist shows only the five headline numbers, My work units per week and My modality mix; the choice lasts for the browser session.
- **Admin > Assignment vs read:** named table of exams read, WU read, picked up (read an exam assigned to someone else) and assigned to them but read by others. Uses the `AssignedTo` column (Merge PACS Assignment).
- **AssignedTo privacy:** never sent to members; admins see real IDs; group views map it with the same R01... aliases as Radiologist.

## Build a dated SQLite release from rad_cycle and PACS

Run the workflow on the machine authorized to access the internal PHP reports and hold
group radiology data. Copy `radfetch.example.json` to `radfetch.local.json` and set
`root` to the approved storage location. Configure the source database, the optional
`seed_cache`, and both reference files. Paths are relative to the config file and may
also be absolute. Set `seed_cache` to `null` to start without a cache.

- `inbox/cycle/` accepts additional UTF-8 CSV exports with `AccessionNumber`, `SignedBy`,
  `Modality`, `ExamCode`, `ExamDesc`, `DictationDate`, `CreateReadDurationSecs`, and
  `CreateReadDurationMins`. Keep accessions as text when exporting. Each CSV is validated
  separately. Exact exam duplicates across the SQLite source and CSVs are counted once.
- `inbox/reference/` is the default location for the approved exam CSV and work-unit
  workbook. The CSV uses `ExamCode`, `CPT`, `WorkRVU`, and `WorkUnits`. The workbook uses
  `Sheet1` with `exam`, `modality`, and `wu`. The workbook supplies missing exam values
  and the CSV's `WorkUnits` serves as a cross-check.
- Configure each PHP page with its historical report URL, POST date field, and date
  verification column. A live-only Assigned endpoint cannot backfill Facility.
  Use `ntlm` on macOS or `negotiate` for Windows integrated authentication.
  With NTLM, set `domain` if needed and enter the password at the terminal prompt.

```sh
uv sync --locked
uv run python radfetch.py -c radfetch.local.json check
uv run python radfetch.py -c radfetch.local.json run
```

`check` makes no PHP requests. It validates inputs and shows the page-day gaps,
including pages that lack historical settings. Its exit code reflects input
validation. `run` fetches missing or failed days and prompts for group authorization
before doing so. Pass `--confirm-group` only when the run is already authorized. Both
commands infer the fetch window from `DictationDate`. Override either bound with
`--from YYYY-MM-DD` or `--to YYYY-MM-DD`. These flags control PHP coverage. The release
retains the full exam population in the configured source database and cycle CSVs.

The first run copies the seed into `state/radfetch_group.db`. Later runs reuse that
cache and skip verified days. Cached page-days outside the fetch window can still
enrich matching exams. An incomplete completed-report window normally produces only
a report in `state/failures/`. Pass `--allow-incomplete` to publish from verified
cached days anyway. Missing Facility data is accounted for in the release report.
The report records counts and input fingerprints without accession numbers or
credentials. The config snapshot omits endpoint URLs and authentication domain.

Each release under `releases/YYYY-MM-DD_HHMMSS/` contains `rad_data.db`, `config.json`,
and one dated JSON report. Point the local rad-data config's `database` setting at
that `rad_data.db`. To roll back, point it at an earlier release's database. The loader
also accepts the previous SQLite schema. The release format does not contain a PACS
study-availability timestamp, so arrivals and turnaround still exclude rows that
only have a report-time fallback.

## Optional QGenda KM / NC group coverage (local pilot)

See [Site coverage pilot](SITE_COVERAGE.md) for the versioned group-only CSV
contract, local configuration, interpretation and validation. The Admin
**Site coverage** view reads it independently of the exam import and staging
release. It cannot change signing attribution, WU, or exam eligibility.
