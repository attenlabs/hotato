-- First shapes of the later tables that also have ADD COLUMN history.
CREATE TABLE sso_connections (
    org_id VARCHAR(32) NOT NULL PRIMARY KEY REFERENCES orgs ON DELETE CASCADE,
    protocol VARCHAR(10) NOT NULL, issuer VARCHAR(500) NOT NULL, client_id VARCHAR(300) NOT NULL,
    client_secret_enc TEXT NOT NULL, enabled BOOLEAN NOT NULL, enforce BOOLEAN NOT NULL,
    jit BOOLEAN NOT NULL, default_role VARCHAR(10) NOT NULL, last_test_at DATETIME,
    last_test_ok BOOLEAN, last_test_detail VARCHAR(300), updated_at DATETIME NOT NULL,
    updated_by VARCHAR(32)
);
CREATE TABLE sso_domains (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    org_id VARCHAR(32) NOT NULL REFERENCES orgs ON DELETE CASCADE,
    domain VARCHAR(253) NOT NULL, token VARCHAR(64) NOT NULL, created_at DATETIME NOT NULL,
    verified_at DATETIME, verified_domain VARCHAR(253) UNIQUE, UNIQUE(org_id, domain)
);
CREATE INDEX ix_sso_domains_org_id ON sso_domains(org_id);
CREATE TABLE sso_identities (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    org_id VARCHAR(32) NOT NULL REFERENCES orgs ON DELETE CASCADE,
    issuer VARCHAR(500) NOT NULL, subject VARCHAR(255) NOT NULL,
    user_id VARCHAR(32) NOT NULL REFERENCES users ON DELETE CASCADE,
    email VARCHAR(320) NOT NULL, created_at DATETIME NOT NULL, last_login_at DATETIME,
    UNIQUE(org_id, issuer, subject)
);
CREATE INDEX ix_sso_identities_user_id ON sso_identities(user_id);
CREATE TABLE audit_events (
    id VARCHAR(32) NOT NULL PRIMARY KEY, org_id VARCHAR(32) NOT NULL, seq INTEGER NOT NULL,
    at DATETIME NOT NULL, actor_kind VARCHAR(10) NOT NULL, actor_id VARCHAR(32),
    actor_label VARCHAR(320) NOT NULL, action VARCHAR(80) NOT NULL, target JSON NOT NULL,
    status INTEGER, ip VARCHAR(45) NOT NULL, user_agent VARCHAR(200) NOT NULL,
    prev_hash VARCHAR(64) NOT NULL, hash VARCHAR(64) NOT NULL, UNIQUE(org_id, seq)
);
CREATE INDEX ix_audit_events_org_at ON audit_events(org_id, at);
CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TABLE mfa_challenges (
    id_hash VARCHAR(64) NOT NULL PRIMARY KEY,
    user_id VARCHAR(32) NOT NULL REFERENCES users ON DELETE CASCADE,
    method VARCHAR(12) NOT NULL, next_path VARCHAR(500) NOT NULL,
    enrol_secret_enc TEXT, attempts INTEGER NOT NULL, expires_at DATETIME NOT NULL
);
CREATE INDEX ix_mfa_challenges_user_id ON mfa_challenges(user_id);

INSERT INTO users VALUES ('lee','lee@desk.test','!sso','2026-12-03 09:10:00');
INSERT INTO memberships VALUES ('md','desk','lee','viewer');
INSERT INTO sso_connections VALUES ('desk','oidc','https://id.desk.test','bookings',
 'gAAAAABrJMxlhHfHXhpD_eyHqpTVy9q-WB3BnvaVj9aurZgJlLZAvWZlr2S5rPErYOz7witGZ_SikNDCd-utpzbTfe91w_LXVw==',
 1,1,1,'viewer','2026-12-03 09:05:00',1,'Test passed','2026-12-03 09:06:00','alice');
INSERT INTO sso_domains VALUES ('domain','desk','desk.test',sha('verify'),
 '2026-12-03 09:00:00','2026-12-03 09:01:00','desk.test');
INSERT INTO sso_identities VALUES ('link','desk','https://id.desk.test','staff-701','lee',
 'lee@desk.test','2026-12-03 09:10:00','2026-12-03 09:10:00');
-- Legacy hash covers the inline personal fields, not a pii_commit.
INSERT INTO audit_events VALUES ('event','desk',1,'2026-12-03 09:00:00','user','alice',
 'alice@desk.test','auth.sign_in','{"method":"password"}',200,'192.0.2.1','Browser','',
 '88c107e93d00dc93d918e7fca0b9950b0294b74c598420850acc3b08f97a79ec');
INSERT INTO mfa_challenges VALUES (sha('challenge'),'bob','password','/p/q',NULL,1,datetime('now','+5 minutes'));
