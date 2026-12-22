# Phase 2 acceptance: responses and timestamp audit

Nov 29, 2026 · @johnny

Product owner responses to the three Phase 2 confirmations, with the results of my own SQL checks on a normalized temporary view of the extract. The SQL and results are my own work.

## Status at a glance

| Confirmation | Status | What stands in the way |
| --- | --- | --- |
| 1. Timestamps and key validation | Conditionally approved | Producer confirmation of timestamp meanings, timezones and offsets; representative extract key validation |
| 2. Reconciliation by reader-month | Criteria approved | Reconciliation run and results; exclusion list and read-hours comparison source |
| 3. Quarantine, retention, delivery | Workflow approved | End-to-end demonstration; shared alert mailbox and backup due at final production |

## Responses to engineering

### 1. Timestamps and key validation

- The audited column is naive local Pacific wall-clock time with no offset. The hourly profile is the same in winter and summer, the skipped spring-forward hour has zero rows on all four dates (2023 to 2026), and 679,766 of 679,957 rows parse, with 191 nulls.
- 39 rows outside 05:00 to 20:59 have been reviewed. None falls on a transition date, and zero rows exist in the repeated fall-back hour for any year. They form four clusters plus 13 scattered evening rows. The producer is asked what the clusters represent. They stay in the data, flagged.
- If applicable, rename the view column from `utc_ts` to `local_ts` and drop `pacific_offset` for this column. Durations that cross 02:00 on a transition date can be off by one hour. We accept that and will document it.
- Open items:
  - The producer confirms in writing the time zone of every timestamp column and whether any carry offsets.
  - Any column that carries offsets gets the offset-versus-true-offset check, by month.
  - Every repeated AccessionNumber + ExamCode pair is reported, so the producer can confirm key uniqueness.

### 2. Reconciliation by reader-month

- Reconcile by report month, reader and facility, using an exclusion list I will approve before the run.
- Allowed exclusions: voided or quarantined keys, exams with no recorded WU, and fallback-dated rows. Anything else needs a written reason.
- WU and counts are compared with the existing completed-exam dashboard, after the month closes so timing differences do not count.
- The existing dashboards carry no read time. Read hours are reconciled against the warehouse or the producer's own Fluency report totals, and engineering names that comparison source.
- Tolerances: WU within 0.5% or 1 WU, whichever is larger; read hours within 1% or 1 hour, whichever is larger; counts exact after documented exclusions.
- Every residual gets a recorded cause: timing, exclusion, lookup versus recorded WU, minute truncation, or unexplained. Any "unexplained" blocks sign-off.

### 3. Quarantine, retention, delivery

- The product owner resolves quarantine cases within 5 business days, as retire or restore, with the reason recorded.
- Alerts go to a shared mailbox with a named backup recipient, not a personal one.
- Retention: cumulative table 24 months, archived raw exports 12 months, audit log 12 months online. These apply equally to retained correction versions and quarantined records, and the purge job is reviewed as a dry run before its first live run.
- Evidence needed from an end-to-end demonstration:
  - a normal scheduled delivery;
  - a missed delivery, which raises a stale-data alert while the previous release stays available;
  - a malformed file, which fails the batch;
  - a removed key, which is quarantined and excluded from figures;
  - a key that reappears, which stays quarantined until restored;
  - a key that merely ages out of the window, which is not flagged;
  - a retention purge dry run.
- The aging-out test should use the new window start with date-only `ReportDate`, which is where boundary errors tend to occur.

## Timestamp audit: results from the temporary view

Method: a normalized view built over the CSV in an in-memory SQLite session, queried by `step1.sql`, `step2.sql`, `step3.sql`, `query1.sql`, `query2.sql` and `review.sql`. The audited column has raw text in the form `M/D/YY H:MM`, for example `3/12/23 8:01`.

### Check 1: coverage and ordering (step3)

| Measure | Result |
| --- | --- |
| Total CSV rows | 679,957 |
| Parsed timestamps | 679,766 |
| Nulls | 191 |
| UTC order errors | 0 |
| Collapsed fall-back rows | 0 |

The parse counts are real. The two zero results are trivially true, because the view copies the raw text into `utc_ts` unchanged and nothing was converted.

### Check 2: transition samples (step1 and step2)

- Every Step 2 row shows `utc_ts` equal to `raw_ts` digit for digit, so the view treated the raw local times as UTC.
- The split at 09:55 and 10:03 on 2023-03-12 is simply where 2 a.m. Pacific falls on a UTC clock. It shows what the view assumes, not what the data does.
- The Step 2 sample is labeled "Spring\_Mar8" but shows 2023-03-12, and the 30 rows shown stop before the transition. The fall-back sample was not in the output. Step 1 output was cut off at 2024-W48.
- Weekly volume is about 3,000 to 4,000 rows, with a plausible holiday dip.

### Check 3: hourly profile by season label (query1)

The two groups below add up to exactly 679,766. "Winter" means rows the view labels -08:00 (215,766 rows) and "summer" means rows labeled -07:00 (464,000 rows). Shares are within each group.

| Hour | Winter rows | Winter share | Summer rows | Summer share |
| --- | --- | --- | --- | --- |
| 05 | 261 | 0.12% | 629 | 0.14% |
| 06 | 1,714 | 0.79% | 4,302 | 0.93% |
| 07 | 11,941 | 5.53% | 26,823 | 5.78% |
| 08 | 21,880 | 10.14% | 46,475 | 10.02% |
| 09 | 22,725 | 10.53% | 48,010 | 10.35% |
| 10 | 23,400 | 10.84% | 48,987 | 10.56% |
| 11 | 19,976 | 9.26% | 41,750 | 9.00% |
| 12 | 20,931 | 9.70% | 44,809 | 9.66% |
| 13 | 22,975 | 10.65% | 48,852 | 10.53% |
| 14 | 22,052 | 10.22% | 46,968 | 10.12% |
| 15 | 19,888 | 9.22% | 42,795 | 9.22% |
| 16 | 14,233 | 6.60% | 31,797 | 6.85% |
| 17 | 6,261 | 2.90% | 14,003 | 3.02% |
| 18 | 3,480 | 1.61% | 8,028 | 1.73% |
| 19 | 2,922 | 1.35% | 6,930 | 1.49% |
| 20 | 1,100 | 0.51% | 2,830 | 0.61% |
| Outside 05 to 20 | 27 |  | 12 |  |

The shape is the same in both groups. If these were true UTC values for daytime work, the summer profile would sit one hour earlier. It does not, so the column holds local clock time.

### Check 4: skipped spring-forward hour (query2)

No rows exist in the 02:00 hour on 2023-03-12, 2024-03-10, 2025-03-09 or 2026-03-08. The query returned an empty result, which I read as zero.

### Check 5: rows outside 05:00 to 20:59 (review.sql)

39 rows in total: 23 between 00:00 and 04:59, and 16 at 21:00 or later. None is on a transition date.

| Pattern | Rows |
| --- | --- |
| 2024-06-10, 04:23 to 04:52 | 3 |
| 2024-12-04 to 2024-12-09, 02:31 to 04:49 | 14 |
| 2025-01-04 to 2025-01-06, around midnight and late evening | 6 |
| 2026-03-12, 01:44 to 02:22 (four days after the spring-forward date) | 3 |
| Scattered rows, 21:00 to 23:13, across 2023 to 2025 | 13 |

The clusters on specific days look like real events, not clock errors. What they represent is a question for the producer or radiology operations. The view's `local_iso` column still converts these rows as if they were UTC, so for example 21:06 shows as 14:06 and 04:23 shows as 21:23 the previous day. Those converted values are not valid.

### What the checks show and do not show

- Shown: all non-null timestamps parse; the column is naive local Pacific time; no row falls in the skipped hour; none of the 39 off-hours rows is on a transition date; the fall-back hour has no rows.
- Not shown: that any offset-bearing column carries correct offsets (the earlier sample had `-07:00` style offsets, and no check has covered them); which columns were audited; that the file reaches the 2026 transitions in every column; key uniqueness.
- Rule for durations: arithmetic on naive local times is off by one hour for the few intervals that cross 02:00 on a transition date. This is documented, not corrected.

## Open items

| Item | Owner |
| --- | --- |
| Written time-zone confirmation for every timestamp column | Producer |
| Offset-versus-true-offset check on any offset-bearing column, by month | Me or engineering |
| Repeated AccessionNumber + ExamCode report and written key confirmation | Engineering, producer |
| Exclusion list and read-hours comparison source | Me, engineering |
| Shared alert mailbox and backup at final production | Me |
| End-to-end failure-case demonstration | Engineering |
