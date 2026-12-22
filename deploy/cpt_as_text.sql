-- Apply to an existing reporting database before running the updated importer.
-- Fresh databases already receive this type from reporting.sql.
SET XACT_ABORT ON;
BEGIN TRANSACTION;
ALTER TABLE dbo.rd_exam ALTER COLUMN cpt NVARCHAR(64) NULL;
COMMIT TRANSACTION;
