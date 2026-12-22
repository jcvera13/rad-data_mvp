# Rad-Data pilot decision record

## Confirmed on November 29, 2026

- **Interim exam key.** Use the pair `AccessionNumber` and `ExamCode`. The project owner confirmed that the pair is unique per billable exam. Validate that guarantee before promoting a batch. Keep raw accessions out of published reports and logs.
- **Ownership.** `jcvera` is the current project owner. Additional co-owners may be added later. Pilot admin appointments and vault custodian appointments are conditional and may be made later.
- **Timestamp source and handling.** Fluency exports `ObservationDateTime`, the report finalization timestamp. Confirm whether the extract carries a correct offset per timestamp. Until confirmed, exclude ambiguous timestamps from hour-of-day and elapsed-time calculations. Keep the date-only `ReportDate` as the basis for reporting ranges.

## Phase 2 acceptance decisions

- **CPT storage.** Preserve the exported CPT field as text, including numeric, letter, and mixed codes and leading zeros. Verify the billing meaning of source codes before treating the field as standardized billing CPT.

- **Recorded read time.** Show WU, wRVU, exam counts, and read hours as separate totals. WU per hour, minutes per WU, and rate-based rankings are retired. Prefer `JobTimeSecs` and fall back to `JobTimeMins` only when seconds are missing. Timed exams with missing WU still contribute to recorded hours. Flag reads over two hours and keep them in recorded hours. Separate WU and read-hours reconciliation tolerances still apply.

- **Timestamp and key validation conditionally approved.** The audit examined `StudyDateTime`. Producer confirmation of field meanings, source timezones, and offset behavior is pending, along with validation of the interim key on a representative extract.
- **Reconciliation criteria approved.** Compare closed months by report month, reader, and facility using documented exclusions. Counts must match exactly. WU must be within the greater of 0.5% or 1 WU, and read hours within the greater of 1% or 1 hour. Every residual difference needs a recorded explanation. The reconciliation run remains outstanding.
- **Quarantine, retention, and delivery workflow approved.** The product owner records retire or restore decisions within five business days. Reappearing keys stay quarantined until restored. Retain cumulative exams for 24 months, raw exports for 12 months, and online audit logs for 12 months. Apply the relevant retention window to correction versions and quarantined records, and review a purge dry run before the first live run. The shared alert mailbox and named backup are due at final production. End-to-end evidence remains outstanding.

## Other open decisions

- Name pilot admins and vault custodians before enabling the corresponding responsibilities.
