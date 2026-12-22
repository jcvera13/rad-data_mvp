# Rad-Data MVP: reconciled SHIPMG pilot (local development)

## Scope
Based on rad-data_demo main, this milestone is a **read-only local/test prototype**. No live data, external integration, SQL schema changes, production release changes, deployment or GitHub push. Existing legacy and production paths remain separate. Never run the development login mode with real data on a shared server. Any actual-data run needs a separately approved environment and release review.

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

## Adapter contract (pilot_export.py)
- Explicit opt-in via the pilot_export config object. Fixed SQLite table name: shipmg_pilot_export(table). Open read-only. Project only needed fields; raw referring providers, QGenda staff and raw assignment events are never retrieved.
- The operator must confirm the export is one latest-final row per exam in a single accession issuer namespace, that Radiologist is the canonical signing identity, and the final-state labels. No hard-coded real status names. Blank/repeated accession, unknown group, unapproved report state, blank signing attribution, invalid or inconsistent finalization timestamps stop the load; never auto-deduplicate or silently discard.
- UTC must have explicit UTC offset or Z, including seconds. The supplied Pacific wall time must agree with UTC converted using America/Los_Angeles; an explicit offset, if supplied, must match the instant. Date basis is derived from Pacific finalization; no guessing legacy date conventions. Date-only or ambiguous values fail closed.
- Assignment comparison requires operator-approved status labels AND matching normalized signing identity with Radiologist AND a known assignee. Unresolved rows still count toward signed exam totals but are excluded from assignment denominators. Identities are normalized case-insensitively; aliases and differing display names need upstream validation. Cross-coverage is not proof of a reassignment.
- CMS calculations use recorded values and release labels only, not fresh CMS downloads. Missing values stay null, and coverage counts accompany aggregates. WU/wRVU comparison uses positive wRVU and paired recorded WU. Data readiness is presence, not independent proof of complete source coverage. No PACS arrival, TAT, read-time efficiency, or original-report version claims are made.
- No production release store/authentication changes. Existing production views remain unchanged. Pilot member/group row projections drop admin provenance fields; group views apply reader and cell thresholds. The existing local development role model is not a production security boundary.
- Referral and QGenda task analytics are deferred until identity/timestamp semantics, schedule grain and data access are approved.

## Before considering actual-data integration
Review status categories (aggregate counts only), sign attribution and issuer scope, verify final-report policy and compare daily totals with an independent reference, document timezone formats, approve privacy controls and deployment environment. Decide on release manifest and stable exam/version key. Add/preserve StudyDateTime and JobTimeSecs only from verified source evidence if TAT/read efficiency are needed. The example pilot config intentionally has false confirmations and empty status lists, so it does not release unvalidated data.

## Tests
Focused adapter and UI tests are in tests/test_pilot_export.py and tests/test_pilot_ui.py. They use synthetic fixture values only. The full suite includes existing release and legacy reporting tests.

### Verification performed
In the available Python 3.12 environment with existing project dependencies installed (not the locked Python 3.13 target), `python -m pytest -q` reported **52 passed, 1 skipped, 6 subtests passed**. SQL Server integration service was unavailable; no production connection was attempted. `python -m compileall -q .` and `git diff --check` also completed. Windows/locked Python 3.13 and actual-data validation remain outstanding.
