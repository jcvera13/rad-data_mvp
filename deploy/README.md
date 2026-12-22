# Report-fed pilot

The warehouse exports a rolling exam snapshot. Rad-Data ingests the scheduled CSV into its own approved SQL Server reporting database. The Streamlit application never connects to the upstream warehouse. SQLite is used by the synthetic demo and local tests.

## Confirm the import contract

Fluency supplies integers for `JobTimeSecs` and `JobTimeMins`, real numbers for `WorkRVU` and `WorkUnits`, and text for the remaining source fields. `CPT` accepts up to 64 letters or digits and preserves leading zeros and letter case. SQL Server stores it as `NVARCHAR(64)`, and SQLite tests use `TEXT`. Treat the value as an exported source code unless its billing meaning has been verified. For an existing SQL Server reporting database with integer CPT, apply [the CPT text migration](cpt_as_text.sql) before using the updated importer. The migration cannot recover leading zeros discarded by earlier imports. The other numeric fields retain their existing storage types. The protected version payload preserves text fields and original timestamp text, while normalized dates and derived instants support reporting. Raw accession text is excluded from the reporting database.

The candidate Fluency header has 16 columns and no `AssignedTo`. Confirm that this header matches the scheduled export. Have the producer approve the record grain, source key, timestamp meanings, report-window basis, timezone, delivery cadence, and retention. Validate the formats and edge cases with a synthetic extract before loading production data.

Start with [the example contract](snapshot-contract.example.json). The approved interim key is the pair `AccessionNumber` and `ExamCode`. Confirm format and uniqueness with synthetic producer examples. This version accepts a single approved timezone per feed. Offset-aware timestamps can distinguish the repeated hour at daylight-saving transitions. Ambiguous or nonexistent local timestamps without offsets retain their study or observation date and are excluded from hour-of-day and elapsed-time calculations. The protected import versions retain the exact source timestamp strings.

Mapped CSV fields and source-key columns form the allowed header. Unmapped fields, unexpected headers, duplicate keys, incomplete batches, bad dates, malformed numeric values, or rows outside the manifest window reject the full import. Blank study timestamps retain the existing fallback and its provenance. Blank or zero read time is handled explicitly. Job time in seconds takes precedence over rounded minutes. The current WU-per-hour calculations use positive recorded read time. WU and wRVU are separate measures, and the WU reference must be approved as such. Work-unit associations inferred from matching remain subject to the current manual review rules.

## Configure and schedule

1. Have the DBA apply [reporting.sql](reporting.sql) to a new reporting database. Grant the application and importer identities their corresponding database roles. Store DSNs centrally and require Microsoft ODBC Driver 18 with encryption enabled and certificate verification on. Give the app only the reporting credential. Restrict network and file access to the approved deployment.
2. Run `uv sync --locked --no-dev` on Python 3.13. Set `RAD_DATA_ENV=production`, `RAD_DATA_CONFIG` to a secured copy of [the production configuration](../rad_data.production.example.json), and `RAD_DATA_REPORT_DSN` to the application connection. If an approved reference is available, configure a protected local `reference` path, set `reference_units` to `WU`, and name the approved value column in `reference_wu_header`.
3. Configure enterprise Streamlit OIDC using the sample in `.streamlit/secrets.toml.example`. Set the expected issuer and map the IdP's exact `sub` claims to reader IDs and roles in the server-owned Rad-Data configuration. Use approved HTTPS ingress for all app paths, including media and downloads. Start the service with `deploy/start.sh`, which validates production configuration before launching Streamlit.
4. Have the scheduler invoke the importer when the producer has atomically delivered the CSV and its trusted manifest. The manifest contains `schema_version`, inclusive ISO dates `start` and `end`, the full file's lowercase `sha256` digest, and an independently supplied `rows` count excluding the header. Store both files in restricted landing storage. The importer account has its own `RAD_DATA_IMPORT_DSN` and `RAD_DATA_IMPORT_HMAC_KEY`. The application account does not receive the HMAC key.

```sh
uv run --locked --no-dev python snapshot.py import /secured/contract.json /secured/export.manifest.json /secured/export.csv
uv run --locked --no-dev python snapshot.py status --max-age-hours <approved-hours>
uv run --locked --no-dev python snapshot.py activate <validated-batch-id> --operator <operator-id>
```

Use the approved cadence and grace period for the status threshold. Have the scheduler collect exit codes and alert on nonzero results. Imports return success on promotion or verified replay. A promoted batch with unresolved missing keys returns a review-needed status and excludes those rows from reporting while retaining their versions. The product owner records a retire or restore decision within five business days. Reappearing keys stay quarantined until that owner records a restore decision. The shared alert mailbox and backup are due at final production. A gap between validated source windows also returns a review-needed status. Correction logs record changed field names and the prior and new version references. A row leaving the snapshot window stays in history. A rejected or incomplete batch leaves the active release unchanged. Inspect the protected batch metadata and reconcile the source with the warehouse owner before resubmission. Missing files should alert in the scheduler or freshness check. The Streamlit sidebar shows the active source window, available report dates, and the active batch refresh time.

## Validate, recover, and review access

### Resolve a quarantined exam

IT grants the product owner a separately managed connection in `RAD_DATA_REVIEW_DSN` using the `rad_data_quarantine_review` database role. Keep this connection out of the Streamlit process and scheduler. The operator ID is recorded as supplied, so use the signed-in owner's approved ID. For a reporting database provisioned before this feature, have the DBA review and apply the schema changes before running these commands.

```sh
uv run --locked --no-dev python snapshot.py quarantine-list
uv run --locked --no-dev python snapshot.py quarantine-resolve <release-id> <case-id> restore --operator <owner-id> --reason-file <protected-reason.txt>
```

Use `retire` for a confirmed exclusion. The queue gives a review date five weekdays after quarantine in Pacific time. Follow the organization’s holiday calendar when applying the five-business-day policy. Case IDs are protected pseudonymous identifiers. If the producer needs the original identifier to investigate, have an authorized custodian locate it in restricted source records and use the approved producer channel. Record the producer's finding in the reason file and omit accession numbers and patient details.

A decision publishes a new release and records the actor, reason, action, decision time, and prior release in `rd_quarantine_decision`. Restore publishes the latest version held for the exam. Retire keeps the exam excluded, including if it appears in later imports. Source coverage and last refresh time stay tied to the CSV. If an import or another review changes the active release, refresh the queue before deciding. Activating an older release restores its earlier published figures and quarantine state. The decision history remains available.

Before enabling summaries or exports, validate HTTPS download authorization through the actual ingress, enterprise login and logout, expired sessions, role revocation, audit persistence, and disclosure across repeated releases. The group summary uses a fixed report-month and modality partition with minimum reader and exam counts. It is disabled until that partition is approved. Admin and member summary exports are disabled by default. If approved, the app records export issuance before offering a download. Issuance does not report completed browser transfers. Row-level downloads are disabled throughout the pilot. The Admin reconciliation view reports exam counts, WU, wRVU, and positive recorded read hours by report month, reader, and facility.

Take DBA-managed backups and test restore to an isolated reporting database. To recover from a bad promotion, temporarily stop the scheduler and activate a previously validated batch. Prior release membership remains intact. Replaying an imported file does not change the active pointer. For a replacement batch after rollback, start from the chosen active release and use a corrected producer export whose window end is at least the newest previously promoted end. Confirm restored counts, permissions, audit writes, and the active refresh marker before resuming.

The importer HMACs the configured source key. It never stores the raw accession in reporting payloads or logs. Hashing provides pseudonymization and does not de-identify the exam data. IT/security owns key custody, rotation, and access. A changed key or source-key mapping is rejected against existing history. Plan and verify a protected rekey or a rebuilt reporting database from approved source history before rotating the key. The approved retention periods are 24 months for cumulative exams and 12 months each for raw exports and online audit. Retention enforcement requires an operational procedure. The schema script provisions a fresh database. An existing database requires a reviewed migration before using this importer.

## Optional fetcher enrichment

The separate local `rad-fetch` project has a parser, fetch manifest, local persistence, and an exam-shaped build command. Its live endpoints and credentials are outside the pilot. Before integrating it, confirm approved read-only access and join keys, compare its match coverage with the CSV in staging, and agree on which field it can authoritatively supply. Publish only explicitly mapped enrichment with its own freshness and provenance. Retain the CSV as the baseline and read-time source. This release does not run the fetcher or assume that its IDs can join to warehouse exams.
