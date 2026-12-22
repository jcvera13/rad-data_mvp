-- Run once in the approved reporting database, using a migration identity.
-- Assign existing database users to the roles after reviewing network and credential policy.
SET XACT_ABORT ON;
BEGIN TRANSACTION;

CREATE TABLE dbo.rd_batch (
    batch_id CHAR(32) NOT NULL PRIMARY KEY,
    checksum CHAR(64) NOT NULL,
    schema_version VARCHAR(64) NOT NULL,
    window_start DATE NOT NULL,
    window_end DATE NOT NULL,
    received_at VARCHAR(32) NOT NULL,
    completed_at VARCHAR(32) NOT NULL,
    status VARCHAR(16) NOT NULL,
    row_count INT NOT NULL,
    missing_count INT NOT NULL,
    failure_code VARCHAR(64) NULL,
    key_id VARCHAR(64) NOT NULL
);
CREATE INDEX IX_rd_batch_checksum ON dbo.rd_batch(checksum, status);
CREATE TABLE dbo.rd_state (
    singleton INT NOT NULL PRIMARY KEY CHECK (singleton = 1),
    active_batch CHAR(32) NULL REFERENCES dbo.rd_batch(batch_id)
);
INSERT INTO dbo.rd_state VALUES (1, NULL);
CREATE TABLE dbo.rd_exam (
    version_id CHAR(32) NOT NULL REFERENCES dbo.rd_batch(batch_id),
    exam_key CHAR(64) NOT NULL,
    reader_key VARBINARY(512) NOT NULL,
    source_day DATE NOT NULL,
    report_day DATE NOT NULL,
    modality NVARCHAR(64) NOT NULL,
    cpt NVARCHAR(64) NULL,
    job_time_secs INT NULL,
    job_time_mins INT NULL,
    wrvu FLOAT(53) NULL,
    wu FLOAT(53) NULL,
    payload NVARCHAR(MAX) NOT NULL CHECK (ISJSON(payload) = 1),
    PRIMARY KEY (version_id, exam_key)
);
CREATE INDEX IX_rd_exam_reader ON dbo.rd_exam(reader_key, report_day);
CREATE TABLE dbo.rd_release_exam (
    release_id CHAR(32) NOT NULL REFERENCES dbo.rd_batch(batch_id),
    exam_key CHAR(64) NOT NULL,
    version_id CHAR(32) NOT NULL,
    quarantined_at VARCHAR(32) NULL,
    retired BIT NOT NULL DEFAULT 0,
    PRIMARY KEY (release_id, exam_key),
    FOREIGN KEY (version_id, exam_key) REFERENCES dbo.rd_exam(version_id, exam_key)
);
CREATE TABLE dbo.rd_quarantine_decision (
    release_id CHAR(32) NOT NULL PRIMARY KEY REFERENCES dbo.rd_batch(batch_id),
    prior_release_id CHAR(32) NOT NULL REFERENCES dbo.rd_batch(batch_id),
    exam_key CHAR(64) NOT NULL,
    action VARCHAR(7) NOT NULL CHECK (action IN ('retire', 'restore')),
    actor NVARCHAR(512) NOT NULL,
    reason NVARCHAR(512) NOT NULL,
    decided_at VARCHAR(32) NOT NULL
);
CREATE TABLE dbo.rd_exam_change (
    batch_id CHAR(32) NOT NULL, exam_key CHAR(64) NOT NULL, prior_version CHAR(32) NOT NULL,
    field_name VARCHAR(64) NOT NULL,
    PRIMARY KEY (batch_id, exam_key, field_name),
    FOREIGN KEY (batch_id, exam_key) REFERENCES dbo.rd_exam(version_id, exam_key),
    FOREIGN KEY (prior_version, exam_key) REFERENCES dbo.rd_exam(version_id, exam_key)
);
CREATE TABLE dbo.rd_audit (
    event_id CHAR(32) NOT NULL PRIMARY KEY,
    occurred_at VARCHAR(32) NOT NULL,
    actor NVARCHAR(512) NOT NULL,
    role VARCHAR(16) NOT NULL,
    action VARCHAR(32) NOT NULL,
    detail NVARCHAR(512) NOT NULL
);

CREATE ROLE rad_data_reporting;
GRANT SELECT ON dbo.rd_state TO rad_data_reporting;
GRANT SELECT ON dbo.rd_batch TO rad_data_reporting;
GRANT SELECT ON dbo.rd_release_exam TO rad_data_reporting;
GRANT SELECT ON dbo.rd_exam TO rad_data_reporting;
GRANT INSERT ON dbo.rd_audit TO rad_data_reporting;

CREATE ROLE rad_data_import;
GRANT SELECT, UPDATE ON dbo.rd_state TO rad_data_import;
GRANT SELECT, INSERT ON dbo.rd_batch TO rad_data_import;
GRANT UPDATE ON dbo.rd_batch (missing_count, completed_at) TO rad_data_import;
GRANT SELECT, INSERT ON dbo.rd_release_exam TO rad_data_import;
GRANT SELECT, INSERT ON dbo.rd_exam TO rad_data_import;
GRANT INSERT ON dbo.rd_audit TO rad_data_import;
GRANT SELECT, INSERT ON dbo.rd_exam_change TO rad_data_import;

CREATE ROLE rad_data_quarantine_review;
GRANT SELECT, UPDATE ON dbo.rd_state TO rad_data_quarantine_review;
GRANT SELECT, INSERT ON dbo.rd_batch TO rad_data_quarantine_review;
GRANT SELECT, INSERT ON dbo.rd_release_exam TO rad_data_quarantine_review;
GRANT SELECT ON dbo.rd_exam (version_id, exam_key, report_day) TO rad_data_quarantine_review;
GRANT SELECT, INSERT ON dbo.rd_quarantine_decision TO rad_data_quarantine_review;

COMMIT TRANSACTION;
