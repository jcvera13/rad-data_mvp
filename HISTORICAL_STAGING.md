# Historical staging v0.2 — isolated synthetic pilot

This feature branch adds a separate persistent store for reconciled Historical Completed CSV. The production 16-column snapshot importer, schema, permissions, sign-in and deployment remain unchanged. Use fabricated data only. This is not permission to load actual records or deploy the pilot on a shared server.

## Contract and decisions

- The export workspace remains the reconciliation authority. Confirm one exam per issuer/accession; the stable exam key is a full HMAC-SHA256 of the configured issuer and text accession. ExamCode is versioned evidence, not another productivity credit. Conflicting nonblank codes for an accession block the candidate, including after an intervening missing-code import. Duplicate accessions within a CSV reject it. The legacy production accession/ExamCode grain is deliberately not merged with this store.
- Use the same capability-aware Historical Completed rules as the local CSV/SQLite adapter. Original report date defines the inclusive window; later addenda never generate another exam or shift original productivity. Missing optional values remain unknown; the staging candidate must have **zero withheld completion rows**, since otherwise a claimed complete window cannot be validated. Explicit changed values replace the prior normalized row, including newly unknown optional fields. Do not silently fill a new source's missing fields from old evidence.
- The producer supplies a separate trusted manifest: schema_version `historical-v1`, approved issuer, ISO dates `start`/`end`, UTC `generated_at`, independent positive row count `rows`, lowercase full-file `sha256`, `complete_window: true`. A checksum verifies integrity, not authenticity or source completeness. Verify manifest provenance independently. The demo generator fabricates its own known coverage. Do not create an actual manifest from an unverified CSV and claim completeness.
- The source generation time orders promotions. Exact manifest/file replay returns the existing candidate without activating it. A different valid generation can be staged even if all rows are unchanged. Stale generations and stale candidate parents cannot promote. Use an independently regenerated producer manifest to revalidate after a stale preview.
- Retain previously active rows outside the declared window. Known missing exams within it, code conflicts, dates outside the window, or corrections that move an exam from outside the window reject the whole candidate. Ask the source custodian to reconcile/re-export; retirement/quarantine disposition is not yet implemented for this historical store. Corrected dates must cover both old and new dates. A previously rolled-back release must be restored to the latest promoted release before further ingestion, preventing accidental history loss.
- Each staged candidate has immutable version payloads, release membership, parent, source manifest, aggregate reconciliation, and a stage/promote/activate event with pseudonymous operator ID. The only mutable release state is promotion status and active pointer. Key/policy changes require a separately approved rebuilt store. Raw accession text, ignored columns, raw CSV and referrer identifiers are not stored; normalized payloads are still sensitive if actual data were ever authorized. Do not commit stores, keys or exports.
- SQLite is a single-machine synthetic test store; SQL Server uses separate test tables and dedicated reader/operator roles. Staging readers can read synthetic candidate payloads at the table level, so this is **not** a production row-level security boundary. Actual data, RLS/SSO, authorization, retention, backup/restore and producer authentication need separate review.

## macOS Terminal quick start

From the feature branch repository, install the locked dependencies. The generator creates a new directory and refuses to overwrite existing files. If already generated, skip generation and initialization; never delete a store just to retry.

```bash
uv sync --locked
uv run python make_staging_demo.py
export RAD_DATA_STAGE_KEY="$(uv run python -c 'import secrets; print(secrets.token_hex(32))')"
S="$PWD/demo/generated/staging"
uv run python historical_stage.py --db "$S/stage.db" init
uv run python historical_stage.py --db "$S/stage.db" stage "$S/staging_config.json" "$S/baseline.manifest.json" "$S/baseline.csv" --operator synthetic-admin
```

Keep the synthetic staging key constant for this store; use an approved secret-management procedure for any future actual-data use. The output gives the release ID, known changed fields, new/corrected/unchanged counts, input and release rows, source and candidate window totals and cumulative month totals. Missing measures remain null. Compare source and candidate totals and independently verified source totals before promotion.

```bash
uv run python historical_stage.py --db "$S/stage.db" history
uv run python historical_stage.py --db "$S/stage.db" preview <candidate-id>
uv run python historical_stage.py --db "$S/stage.db" promote <candidate-id> --operator synthetic-admin
export RAD_DATA_CONFIG="$S/staging_config.json"
uv run streamlit run app.py
```

Replace angle-bracketed IDs with the actual IDs; do not type the brackets. Use **Admin > Release history** for active release reconciliation and candidate metadata; My Data remains reader-scoped. The staging Streamlit app is read-only; upload/activation is deliberately disabled. The separate stage CLI previews and promotes. Stop Streamlit with Ctrl+C or use a second terminal with the same key to stage the overlap:

```bash
uv run python historical_stage.py --db "$S/stage.db" stage "$S/staging_config.json" "$S/overlap.manifest.json" "$S/overlap.csv" --operator synthetic-admin
uv run python historical_stage.py --db "$S/stage.db" promote <overlap-id> --operator synthetic-admin
uv run python historical_stage.py --db "$S/stage.db" activate <baseline-id> --operator synthetic-admin
uv run python historical_stage.py --db "$S/stage.db" activate <overlap-id> --operator synthetic-admin
```

The app reads the active immutable release on rerun. Activation selects an earlier promoted release without deleting newer versions. Exact replay leaves the visible release unchanged.

## SQL Server isolated integration

CI provisions a fresh SQL Server 2022 database and runs the same scenario with separate synthetic principals. The new scripts are [historical_staging.sql](deploy/historical_staging.sql) and [historical_staging_roles.sql](deploy/historical_staging_roles.sql); existing reporting.sql is not modified. No migration is required or authorized for the production reporting store.

For a separately approved **synthetic-only** SQL Server workstation, have a DBA provision a new database named `RadDataHistoricalStage` and run the two scripts there, grant a dedicated operator account the staging operator role and a separate reader the reader role. Configure an encrypted, certificate-verified ODBC connection through `RAD_DATA_STAGE_DSN` (never the production reporting/import DSN). Replace `--db "$S/stage.db"` in the CLI commands with `--sqlserver` (except init, which is DBA-managed). The CLI validates the database name. The Streamlit staging viewer presently reads SQLite only; SQL Server-to-Streamlit staging access and production security gates remain separate work. No SQL Server deployment or source-system calls are made by the generator.

## Verification

Run `uv run pytest -q`. The SQL Server component is skipped on machines without the dedicated loopback CI service. GitHub Actions separately runs the legacy and historical SQL Server integrations, including role permissions and rollback. The full synthetic fixture and acceptance tests demonstrate ingest, preview, exact replay, overlap, corrections, optional-field degradation, missing/conflicting records, stale candidate rejection and recovery; real source totals remain unverified.
