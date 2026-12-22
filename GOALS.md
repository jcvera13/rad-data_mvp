# Rad-Data Goals

## 1. Purpose

Develop Rad-Data into a reliable, maintainable application for radiology productivity and operational analytics.

Rad-Data should make examination-level data easier to explore, validate, and report while preserving existing ExamAudit functionality. Over time, it should support analysis that connects radiologist productivity, imaging workflow, staffing, and scheduling across facilities.

The application should evolve incrementally. It should remain useful as a local or self-hosted application and should not depend on completion of the longer-term enterprise data platform.

### Approved pilot target

Keep the existing Streamlit application and launch My Data and Admin for a small internal cohort. The separate on-premises SQL Server reporting database receives only the monthly Fluency CSV during the pilot. SQLite supports synthetic development and tests. Use the confirmed `AccessionNumber` and `ExamCode` pair as the interim billable exam key and date-only `ReportDate` for reporting ranges. The production cadence request is weekly.

Require enterprise OIDC with group claims, SQL Server row-level security for member access, and a read-only application database account. Use separate authorized paths for audit writes and rollback. Keep the other tiles in the prototype until the pilot figures reconcile. All exports remain disabled for the pilot. Later approved exports are aggregate-only and exclude accession numbers. See [PLANS.md](PLANS.md) for the decision record.

## 2. Primary goals

### Goal 1 — Preserve and improve examination-level productivity analytics

Provide accurate, reproducible analysis of examination-level productivity.

The application should support:

- Filtering and summarizing examinations by date, radiologist, facility, modality, and CPT code.
- Reporting work units (WU), work RVUs (wRVU), and professional productivity counts (PPC) as distinct measures.
- Daily, monthly, reader-level, and modality-level summaries.
- Examination-description lookup and reference matching.
- Calculation and comparison of productivity values against approved reference data.
- Identification of missing, duplicate, unmatched, or conflicting data.
- CSV and Excel exports that respect user permissions and reporting rules.

Preserve existing, validated behavior from ExamAudit, particularly the functionality in `localdb.py` and `examcalc.py`, unless a deliberate change is approved and tested.

### Goal 2 — Provide useful personal and administrative reporting

Support two clearly separated reporting pathways:

- **My Data:** A radiologist without admin privileges can review only examinations associated with their explicitly mapped reader identity. Personal reporting should support self-comparison and examination-level productivity analysis.
- **Admin:** Authorized administrators, a few of whom are also radiologists, can review group-level data, including reader-level analysis where permitted, and access administrative reporting and exports.

The application should provide useful group-level summaries without unnecessarily exposing individual reader or examination information. Apply configured minimum-reader and minimum-examination thresholds to aggregate comparisons and small cells.

### Goal 3 — Establish trustworthy data ingestion and quality controls

Make data loading predictable, repeatable, and transparent.

The application should:

- Accept the currently supported examination data extracts and map them to a documented, consistent data model.
- Validate required fields, types, timestamps, identifiers, and reference values.
- Identify malformed, incomplete, duplicate, unmatched, and potentially corrected records.
- Preserve import metadata and report actionable errors.
- Support repeatable imports without creating unintended duplicates or silently losing historical data.
- Retain the provenance of derived or fallback values.

Data-quality issues should be visible to users or administrators rather than silently concealed.

### Goal 4 — Make the application suitable for shared use

Move beyond a local demonstration toward a dependable multi-user, self-hosted application.

The application should have:

- Authentication appropriate to the deployment environment.
- Server-side authorization for every protected page, query, and export.
- Explicit mapping between authenticated users and radiologist identities.
- Clear separation of member and administrator permissions.
- Audit logging for relevant access and export activity.
- Configurable environments and secrets managed outside source control.
- Documented setup, operation, backup, recovery, and deployment procedures.

A local prototype that filters data in application memory is not, by itself, an acceptable production security boundary. Production access controls must be enforced by trusted server-side code and, where appropriate, the database.

### Goal 5 — Support operational analytics beyond productivity

As reliable data becomes available, extend reporting to include imaging workflow and operational performance.

Potential analyses include:

- Examination volume by facility, modality, day, and time of day.
- Examination arrival patterns and reporting turnaround intervals.
- Acquisition-to-first-report and acquisition-to-final-report intervals.
- Workload distribution by reader, shift, and time period.
- Relationships between staffing, examination volume, productivity, and reporting delays.

Use source timestamps according to their defined meanings. In particular, distinguish examination completion, PACS availability, and report finalization. Do not treat a fallback timestamp as a true PACS arrival time.

### Goal 6 — Integrate scheduling and staffing data incrementally

Enable analysis of scheduled staffing alongside actual examination volume and productivity.

The longer-term application should be able to analyze:

- Radiologist assignments by date, shift, and facility.
- On-site versus off-site staffing.
- Staffing coverage and gaps.
- Shift distribution and scheduling equity.
- Scheduled versus observed work patterns.
- Cross-coverage requirements.

QGenda remains the authoritative scheduling system. Begin with historical exports or approved read-only integration. Rad-Data should not become a competing schedule-management system.

## 3. Longer-term data architecture goals

Build toward a shared, extensible analytical data environment that can combine information from existing systems without requiring those systems to be replaced.

Relevant sources include:

- QGenda scheduling.
- Royal Solutions RIS.
- Merative Merge PACS.
- Radiology reporting exports, including XML and CSV.
- HL7 and DICOM feeds.
- Existing on-premises SQL Server data warehouse.

Evaluate a hybrid architecture in which operational systems remain authoritative and Rad-Data consumes normalized data for analytics. Google Cloud Healthcare, BigQuery, Cloud Storage, and other services are candidates for future integration; the appropriate role of each should be assessed rather than assumed.

The longer-term data environment should aim to:

- Establish consistent identifiers for radiologists, facilities, examinations, shifts, and scheduling records.
- Normalize data from multiple systems into documented analytical structures.
- Preserve historical records and source provenance.
- Support repeatable synchronization and data-quality monitoring.
- Make approved data available to Rad-Data and future analytical applications.
- Remain resilient when an individual source system or integration is unavailable.

## 4. Delivery priorities

Develop the project in stages. Do not attempt to build the entire enterprise integration environment before the core application is stable.

### Phase 1 — Assess and stabilize the existing application

- Inventory the repository, dependencies, current functionality, and data flows.
- Establish a reproducible local development and test environment.
- Preserve existing ExamAudit calculations and supported workflows.
- Create synthetic test data and automated checks for core business rules.
- Document current capabilities, known limitations, and unresolved decisions.

**Outcome:** A working, testable application with a clear understanding of what is implemented and what remains incomplete.

### Phase 2 — Establish a dependable data foundation

- Define and document the examination data model.
- Standardize ingestion, validation, and data-quality reporting.
- Preserve historical data and import provenance.
- Verify timestamp semantics and productivity calculations.
- Separate data access, business logic, and presentation.

**Outcome:** Reliable examination-level data that can support repeatable reporting.

### Phase 3 — Deliver secure shared application workflows

- Implement and verify authentication and identity mapping.
- Enforce member and administrator permissions server-side.
- Implement approved anonymization, suppression, and audit rules.
- Validate access restrictions across pages, queries, and exports.
- Prepare documented self-hosted deployment and recovery procedures.

**Outcome:** A controlled multi-user application suitable for an approved deployment environment.

### Phase 4 — Expand operational analytics

- Add facility-level and workflow reporting where source data supports it.
- Define and validate operational timestamp metrics.
- Add staffing and workload comparisons when suitable scheduling data is available.
- Clearly identify missing data and limitations in each metric.

**Outcome:** Reporting that connects productivity with operational performance.

### Phase 5 — Evaluate enterprise integrations

- Assess QGenda export and API capabilities, access requirements, and costs.
- Develop a read-only scheduling ingestion proof of concept.
- Evaluate integration options for RIS, PACS, reporting, HL7, and DICOM data.
- Compare centralized, distributed, and hybrid data architectures.
- Evaluate Google Cloud services for appropriate storage and analytical workloads.

**Outcome:** A documented integration architecture and validated proof of concept, with implementation decisions based on actual requirements and available interfaces.

### Current delivery status

- **Phase 1 · Verified locally.** The locked environment, synthetic fixture, and My Data and Admin regression checks passed. The SQL Server integration test passed locally in Docker. GitHub Actions remains unverified for this uncommitted worktree.
- **Phase 2 · Import and quarantine review verified locally with synthetic data.** The importer validates and promotes snapshots, retains record versions, records changed fields, and surfaces freshness and source-window gaps. The product owner can list pending cases and record a reasoned retire or restore decision. Reappearing exams stay excluded until restored, and retired exams stay excluded in subsequent imports. Each decision preserves prior releases and the original CSV refresh time. Local regression checks and the disposable SQL Server integration test passed, including reviewer permissions and restricted access to decision records. The queue calculates review dates using Pacific weekdays. Operators apply the organization’s holiday calendar for the five-business-day requirement. See the [quarantine review runbook](deploy/README.md#resolve-a-quarantined-exam).
- **Phase 2 · Full reconciled extract imported into disposable SQL Server.** All 49,975 rows for July 1–September 30, 2026 passed manifest validation and were promoted. Stored CPT values matched the CSV in both the SQL text column and the version payload, including 467 rows across 13 letter codes. The reconciled file had no missing modalities or duplicate accession–exam code pairs. The manifest was generated locally for this reconciled copy. No production database was contacted.
- **Phase 2 acceptance · Open.** Timestamp and key validation are conditionally approved. The corrected extract passed import validation. Producer confirmation of timestamp semantics, particularly the timezone of naive StudyDateTime values, and sign-off on the source-key findings and correction rules remain pending. The reconciliation criteria are approved and the closed-month comparison remains outstanding. Counts must match after documented exclusions, WU must be within the greater of 0.5% or 1 WU, and read hours within the greater of 1% or 1 hour. Record a cause for every residual difference. The quarantine, retention, and delivery workflow is approved. Retention enforcement and its purge dry run, plus the end-to-end scheduler, alert, and failure-case demonstration, remain outstanding. The shared alert mailbox and backup are due at final production.
- **Phase 3 · Pilot gate open.** Existing application scaffolding has OIDC checks and reader-scoped queries. The current role mapping is configuration-based and the reporting credential can write audit events. The approved enterprise group mapping, database-enforced row isolation, read-only app role, separate audit and rollback paths, and real staging verification remain open. No pilot deployment has been verified.
- **Later work · Deferred.** Prototype productivity, arrival, and turnaround views exist. Release approved group reports and aggregate exports only after reconciliation and disclosure review. Treat PHP-table enrichment, QGenda and staffing analysis, and any cloud or direct-source integration as separate approved work. The full legacy ExamAudit workflow remains a longer-term goal.

## 5. Measures of success

Rad-Data is progressing toward its goals when:

- Existing productivity calculations and lookup behavior are preserved or intentionally revised with validated tests.
- The same input data produces reproducible results.
- Data imports are repeatable, traceable, and do not silently overwrite historical information.
- Data-quality problems can be identified and investigated.
- Members cannot access another reader's protected data.
- Administrative access and exports are restricted, authorized, and auditable.
- Aggregate reports apply the required anonymization and suppression rules.
- WU, wRVU, and PPC are consistently defined and never conflated.
- Operational metrics use correctly defined source timestamps and disclose limitations.
- The application can be run and maintained using documented procedures.
- Future integrations can be added without making Rad-Data the system of record for scheduling or clinical workflow.

## 6. Non-goals and boundaries

Unless separately approved, Rad-Data is not intended to:

- Replace QGenda or independently manage the authoritative radiologist schedule.
- Replace Royal Solutions RIS, Merative Merge PACS, or the radiology reporting system.
- Replace existing clinical workflows or become a clinical decision-support system.
- Require Google Cloud as a prerequisite for local or self-hosted operation.
- Automatically change approved productivity reference values based on suggested matches.
- Automatically modify live schedules or write to production vendor systems.
- Treat a prototype, local file filter, or demonstration authentication flow as production-ready security.
- Claim regulatory or organizational compliance without the required formal review.

## 7. Guiding principles

1. **Preserve working functionality.** Improve the existing application rather than rewriting it without a demonstrated need.
2. **Accuracy before breadth.** Reliable definitions, calculations, and data quality take priority over adding more dashboards.
3. **Security by design.** Authorization, privacy, and auditability are core application requirements, not later UI enhancements.
4. **Source systems remain authoritative.** Consume and analyze operational data without silently taking ownership of it.
5. **Build incrementally.** Start with local, testable workflows and read-only integrations; expand only when the data and interfaces are understood.
6. **Keep business logic testable.** Separate calculations and data rules from Streamlit presentation code.
7. **Make limitations explicit.** Distinguish implemented functionality, prototypes, planned work, and unresolved decisions in both the application and its documentation.
