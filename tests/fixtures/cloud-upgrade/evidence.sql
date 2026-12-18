-- A site already upgraded through evidence and scoped tokens.
UPDATE calls SET audio_path='calls/p/c.wav',
 timeline='{"duration":18.25,"caller_spans":[[0.5,2.99]],"agent_spans":[[2.5,8]],"talkover_spans":[[2.5,2.99]]}'
 WHERE id='c';
UPDATE calls SET evidence_note='Recording unavailable' WHERE id='c2';
UPDATE api_tokens SET created_by='alice', last_used_ip='192.0.2.9' WHERE id='live';
INSERT INTO api_tokens VALUES
 ('limited','q','Analytics',sha('hto_read_fixture'),'hto_read',datetime('now'),NULL,NULL,
  'read',datetime('now','+7 days'),'bob',NULL,NULL),
 ('ended','p','Pilot',sha('hto_past_fixture'),'hto_past',datetime('now','-8 days'),NULL,NULL,
  'ingest',datetime('now','-1 day'),'alice',NULL,NULL);
UPDATE users SET failed_logins=3, locked_until='2026-12-09 09:14:12' WHERE id='bob';
UPDATE sessions SET ip='192.0.2.8', user_agent='Browser', mfa=1, last_seen_at=datetime('now','-1 hour')
 WHERE user_id='alice';
UPDATE sso_connections SET recheck_minutes=30;
CREATE TABLE project_roles (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    project_id VARCHAR(32) NOT NULL REFERENCES projects ON DELETE CASCADE,
    user_id VARCHAR(32) NOT NULL REFERENCES users ON DELETE CASCADE,
    role VARCHAR(10) NOT NULL, updated_at DATETIME NOT NULL, updated_by VARCHAR(32),
    UNIQUE(project_id, user_id)
);
CREATE INDEX ix_project_roles_project_id ON project_roles(project_id);
CREATE INDEX ix_project_roles_user_id ON project_roles(user_id);
INSERT INTO project_roles VALUES ('limit','p','bob','auditor','2026-12-09 10:00:00','alice');
