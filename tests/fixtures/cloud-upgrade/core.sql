-- The original team-app surface (CHANGELOG 1.22). Before the first
-- ADDED_COLUMNS entry on each table. Synthetic password, tokens and keys.
CREATE TABLE users (
    id VARCHAR(32) NOT NULL PRIMARY KEY, email VARCHAR(320) NOT NULL,
    pw_hash VARCHAR(255) NOT NULL, created_at DATETIME NOT NULL
);
CREATE UNIQUE INDEX ix_users_email ON users(email);
CREATE TABLE orgs (
    id VARCHAR(32) NOT NULL PRIMARY KEY, name VARCHAR(200) NOT NULL, created_at DATETIME NOT NULL
);
CREATE TABLE memberships (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    org_id VARCHAR(32) NOT NULL REFERENCES orgs ON DELETE CASCADE,
    user_id VARCHAR(32) NOT NULL REFERENCES users ON DELETE CASCADE,
    role VARCHAR(10) NOT NULL, UNIQUE(org_id, user_id)
);
CREATE INDEX ix_memberships_org_id ON memberships(org_id);
CREATE INDEX ix_memberships_user_id ON memberships(user_id);
CREATE TABLE invites (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    org_id VARCHAR(32) NOT NULL REFERENCES orgs ON DELETE CASCADE,
    token_hash VARCHAR(64) NOT NULL UNIQUE, role VARCHAR(10) NOT NULL,
    created_by VARCHAR(32) NOT NULL, created_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL, used_at DATETIME
);
CREATE INDEX ix_invites_org_id ON invites(org_id);
CREATE TABLE sessions (
    id_hash VARCHAR(64) NOT NULL PRIMARY KEY,
    user_id VARCHAR(32) NOT NULL REFERENCES users ON DELETE CASCADE,
    created_at DATETIME NOT NULL, expires_at DATETIME NOT NULL
);
CREATE INDEX ix_sessions_user_id ON sessions(user_id);
CREATE TABLE login_attempts (
    id VARCHAR(32) NOT NULL PRIMARY KEY, key VARCHAR(80) NOT NULL, at DATETIME NOT NULL
);
CREATE INDEX ix_login_attempts_key ON login_attempts(key);
CREATE INDEX ix_login_attempts_at ON login_attempts(at);
CREATE TABLE projects (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    org_id VARCHAR(32) NOT NULL REFERENCES orgs ON DELETE CASCADE,
    name VARCHAR(200) NOT NULL, created_at DATETIME NOT NULL
);
CREATE INDEX ix_projects_org_id ON projects(org_id);
CREATE TABLE api_tokens (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    project_id VARCHAR(32) NOT NULL REFERENCES projects ON DELETE CASCADE,
    name VARCHAR(100) NOT NULL, token_hash VARCHAR(64) NOT NULL UNIQUE,
    hint VARCHAR(16) NOT NULL, created_at DATETIME NOT NULL,
    last_used_at DATETIME, revoked_at DATETIME
);
CREATE INDEX ix_api_tokens_project_id ON api_tokens(project_id);
CREATE TABLE connections (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    project_id VARCHAR(32) NOT NULL REFERENCES projects ON DELETE CASCADE,
    provider VARCHAR(20) NOT NULL, secret_enc TEXT NOT NULL, created_at DATETIME NOT NULL,
    last_test_at DATETIME, last_test_ok BOOLEAN, last_test_detail VARCHAR(300),
    UNIQUE(project_id, provider)
);
CREATE INDEX ix_connections_project_id ON connections(project_id);
CREATE TABLE calls (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    project_id VARCHAR(32) NOT NULL REFERENCES projects ON DELETE CASCADE,
    call_id VARCHAR(200) NOT NULL, stack VARCHAR(100) NOT NULL, agent_id VARCHAR(200),
    started_at DATETIME, ts DATETIME NOT NULL, scored_at DATETIME NOT NULL,
    duration_s FLOAT, score FLOAT, incidents JSON NOT NULL, alerts_fired JSON NOT NULL,
    report_path TEXT, n_incidents INTEGER NOT NULL, incident_types TEXT NOT NULL,
    UNIQUE(project_id, call_id)
);
CREATE INDEX ix_calls_project_ts ON calls(project_id, ts);
CREATE TABLE project_rules (
    project_id VARCHAR(32) NOT NULL PRIMARY KEY REFERENCES projects ON DELETE CASCADE,
    rules JSON NOT NULL, updated_at DATETIME NOT NULL, updated_by VARCHAR(32)
);
CREATE TABLE test_runs (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    project_id VARCHAR(32) NOT NULL REFERENCES projects ON DELETE CASCADE,
    run_id VARCHAR(200) NOT NULL, started_at DATETIME NOT NULL, finished_at DATETIME NOT NULL,
    agent_stack VARCHAR(100) NOT NULL, agent_id VARCHAR(200) NOT NULL,
    judge_provider VARCHAR(100) NOT NULL, judge_model VARCHAR(200) NOT NULL,
    n_cases INTEGER NOT NULL, pass_rate FLOAT NOT NULL, n_pass_all INTEGER NOT NULL,
    received_at DATETIME NOT NULL, UNIQUE(project_id, run_id)
);
CREATE INDEX ix_test_runs_project_started ON test_runs(project_id, started_at);
CREATE TABLE test_cases (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    project_id VARCHAR(32) NOT NULL REFERENCES projects ON DELETE CASCADE,
    test_run_pk VARCHAR(32) NOT NULL REFERENCES test_runs ON DELETE CASCADE,
    case_id VARCHAR(200) NOT NULL, name VARCHAR(300) NOT NULL, persona TEXT NOT NULL,
    goal TEXT NOT NULL, repeats INTEGER NOT NULL, passed INTEGER NOT NULL,
    pass_rate FLOAT NOT NULL, pass_all BOOLEAN NOT NULL, criteria JSON NOT NULL,
    runs JSON NOT NULL, UNIQUE(test_run_pk, case_id)
);
CREATE INDEX ix_test_cases_project_id ON test_cases(project_id);
CREATE INDEX ix_test_cases_test_run_pk ON test_cases(test_run_pk);

INSERT INTO users VALUES
 ('alice','alice@desk.test','$argon2id$v=19$m=65536,t=3,p=4$pyEcbJo0fTz9GNW/IrezQg$lbDXfPQtONo0L7nLX3mDHmx25vNN7h7Z9gj4AhPD5DI','2026-11-26 08:00:00');
INSERT INTO users SELECT 'bob','bob@other.test',pw_hash,'2026-11-27 08:00:00' FROM users;
INSERT INTO orgs VALUES ('desk','Réservations','2026-11-26 08:00:00'), ('other','Other','2026-11-27 08:00:00');
INSERT INTO memberships VALUES ('ma','desk','alice','owner'), ('mb','desk','bob','member'), ('mc','other','bob','owner');
INSERT INTO projects VALUES ('p','desk','Bookings','2026-11-26 08:00:00'), ('q','other','Bookings','2026-11-27 08:00:00');
INSERT INTO invites VALUES
 ('open','desk',sha('join'),'member','alice',datetime('now'),datetime('now','+7 days'),NULL),
 ('taken','desk',sha('taken'),'member','alice',datetime('now','-1 day'),datetime('now','+6 days'),datetime('now')),
 ('stale','desk',sha('stale'),'member','alice',datetime('now','-8 days'),datetime('now','-1 day'),NULL);
INSERT INTO sessions VALUES
 (sha('browser-fixture'),'alice',datetime('now','-1 day'),datetime('now','+13 days')),
 (sha('expired-fixture'),'bob',datetime('now','-15 days'),datetime('now','-1 day'));
INSERT INTO login_attempts VALUES ('try','ip:192.0.2.1','2026-11-27 10:00:00');
INSERT INTO api_tokens VALUES
 ('live','p','CI',sha('hto_live_fixture'),'hto_live','2026-11-26 11:00:00','2026-11-27 11:00:00',NULL),
 ('revoked','p','Old CI',sha('hto_dead_fixture'),'hto_dead','2026-11-26 09:00:00',NULL,'2026-11-26 11:00:00');
INSERT INTO connections VALUES ('key','p','vapi',
 'gAAAAABrJMxl2Kyhm_eKzVmeBDhIlzUf3tsmecKV50Pg27_ztynII7iyiR74634Jbte4li1oYEYmNjem91_6DgXofN23r6BlBE1p8DAP3_44jPAP5jg7vN4=',
 '2026-11-26 10:00:00','2026-11-27 10:30:00',1,'Connected');
INSERT INTO project_rules VALUES ('p',
 '[{"id":"overlap","when":{"metric":"score","op":"<","value":50},"window":null,"channels":["slack"],"cooldown_min":5}]',
 '2026-11-26 10:00:00','alice');
INSERT INTO calls VALUES
 ('c','p','vendor-42','vapi','reception','2026-11-27 10:10:00','2026-11-27 10:10:00','2026-11-27 10:11:00',
  18.25,0.75,'[{"type":"talk-over","at_s":2.5,"severity":"warning","detail":"overlap=0.49s"}]',
  '["overlap"]','reports/42.html',1,',talk-over,'),
 ('c2','q','vendor-42','retell',NULL,NULL,'2026-11-27 12:00:00','2026-11-27 12:00:00',NULL,NULL,'[]','[]',NULL,0,',');
INSERT INTO test_runs VALUES ('r','p','nightly-42','2026-11-27 11:00:00','2026-11-27 11:01:00',
 'vapi','reception','openai','gpt-4o',1,0.5,0,'2026-11-27 11:01:01');
INSERT INTO test_cases VALUES ('case','p','r','booking','Same-day booking','Busy caller','Book a table',2,1,0.5,0,
 '[{"name":"confirmed","pass_rate":0.5}]',
 '[{"run_index":0,"transcript":[{"role":"agent","text":"Booked!","t":1.25}],"tool_calls":[],"error":null,
    "verdicts":[{"criterion":"confirmed","verdict":"pass","confidence":1,"evidence":"Booked!","explanation":"Confirmed"}]},
   {"run_index":1,"transcript":[{"role":"agent","text":"Goodbye","t":2}],"tool_calls":[],"error":null,
    "verdicts":[{"criterion":"confirmed","verdict":"fail","confidence":0.9,"evidence":"Goodbye","explanation":"Hung up"}]}]');
