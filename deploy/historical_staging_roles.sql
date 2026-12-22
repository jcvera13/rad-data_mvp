-- Isolated synthetic SQL Server staging database ONLY.
-- Server administrator must assign dedicated test principals, not production accounts.
CREATE ROLE rad_data_historical_stage_reader;
GRANT SELECT ON dbo.hs_state TO rad_data_historical_stage_reader;
GRANT SELECT ON dbo.hs_release TO rad_data_historical_stage_reader;
GRANT SELECT ON dbo.hs_version TO rad_data_historical_stage_reader;
GRANT SELECT ON dbo.hs_member TO rad_data_historical_stage_reader;

CREATE ROLE rad_data_historical_stage_operator;
GRANT SELECT, UPDATE ON dbo.hs_state TO rad_data_historical_stage_operator;
GRANT SELECT, INSERT ON dbo.hs_release TO rad_data_historical_stage_operator;
GRANT UPDATE ON dbo.hs_release (status) TO rad_data_historical_stage_operator;
GRANT SELECT, INSERT ON dbo.hs_version TO rad_data_historical_stage_operator;
GRANT SELECT, INSERT ON dbo.hs_member TO rad_data_historical_stage_operator;
GRANT SELECT, INSERT ON dbo.hs_event TO rad_data_historical_stage_operator;
