-- Isolated synthetic staging schema ONLY. Do not apply to the production database.
CREATE TABLE hs_state (
    singleton INT PRIMARY KEY CHECK (singleton=1),
    active_release VARCHAR(32) NULL,
    policy_seal VARCHAR(64) NULL
);
INSERT INTO hs_state VALUES (1, NULL, NULL);
CREATE TABLE hs_release (
    release_id VARCHAR(32) PRIMARY KEY,
    parent_id VARCHAR(32) NULL REFERENCES hs_release(release_id),
    import_token VARCHAR(64) NOT NULL UNIQUE,
    generated_at VARCHAR(32) NOT NULL,
    window_start VARCHAR(10) NOT NULL,
    window_end VARCHAR(10) NOT NULL,
    status VARCHAR(12) NOT NULL CHECK (status IN ('staged','promoted')),
    manifest NVARCHAR(MAX) NOT NULL,
    summary NVARCHAR(MAX) NOT NULL
);
CREATE TABLE hs_version (
    exam_key VARCHAR(64) NOT NULL,
    version_id VARCHAR(64) NOT NULL,
    payload NVARCHAR(MAX) NOT NULL,
    PRIMARY KEY (exam_key,version_id)
);
CREATE TABLE hs_member (
    release_id VARCHAR(32) NOT NULL REFERENCES hs_release(release_id),
    exam_key VARCHAR(64) NOT NULL,
    version_id VARCHAR(64) NOT NULL,
    known_code_digest VARCHAR(64) NULL,
    PRIMARY KEY (release_id,exam_key),
    FOREIGN KEY (exam_key,version_id) REFERENCES hs_version(exam_key,version_id)
);
CREATE TABLE hs_event (
    event_id VARCHAR(32) PRIMARY KEY,
    release_id VARCHAR(32) NOT NULL REFERENCES hs_release(release_id),
    action VARCHAR(12) NOT NULL,
    operator_id VARCHAR(64) NOT NULL,
    event_time VARCHAR(32) NOT NULL
);
