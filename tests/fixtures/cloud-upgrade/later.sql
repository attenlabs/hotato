-- A 2.7-style site. 2.8's pending_recording_deletes is still absent.
UPDATE users SET mailbox_proved_at='2026-12-17 09:00:00' WHERE id='lee';
UPDATE invites SET email='new@desk.test' WHERE id='open';
UPDATE invites SET email='bob@other.test' WHERE id='taken';
UPDATE invites SET email='third@desk.test' WHERE id='stale';
UPDATE mfa_challenges SET checked=(SELECT sha(pw_hash) FROM users WHERE id='bob');
CREATE TABLE dashboards (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    project_id VARCHAR(32) NOT NULL REFERENCES projects ON DELETE CASCADE,
    name VARCHAR(60) NOT NULL, position INTEGER NOT NULL, created_by VARCHAR(32),
    created_at DATETIME NOT NULL
);
CREATE INDEX ix_dashboards_project_id ON dashboards(project_id);
CREATE TABLE dashboard_widgets (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    dashboard_id VARCHAR(32) NOT NULL REFERENCES dashboards ON DELETE CASCADE,
    position INTEGER NOT NULL, width INTEGER NOT NULL, config JSON NOT NULL
);
CREATE INDEX ix_dashboard_widgets_dashboard_id ON dashboard_widgets(dashboard_id);
CREATE TABLE dashboard_home (
    project_id VARCHAR(32) NOT NULL PRIMARY KEY REFERENCES projects ON DELETE CASCADE,
    dashboard_id VARCHAR(32) NOT NULL REFERENCES dashboards ON DELETE CASCADE,
    set_by VARCHAR(32), set_at DATETIME NOT NULL
);
INSERT INTO dashboards VALUES ('board','p','Call quality',0,'alice','2026-12-17 10:00:00');
INSERT INTO dashboard_widgets VALUES ('tile','board',0,3,
 '{"kind":"series","figure":"talk_over_s","stat":"p95","period":14,"agent":"reception","group":"day",
   "compare":true,"title":"Overlap","fault":"talk-over","limit":null}');
INSERT INTO dashboard_home VALUES ('p','board','alice','2026-12-17 10:10:00');

CREATE TABLE test_set_items (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    project_id VARCHAR(32) NOT NULL REFERENCES projects ON DELETE CASCADE,
    contract_id VARCHAR(120) NOT NULL, name VARCHAR(300) NOT NULL, source_kind VARCHAR(10) NOT NULL,
    source_pk VARCHAR(32) NOT NULL, source_run_pk VARCHAR(32), source_label VARCHAR(200) NOT NULL,
    agent_id VARCHAR(200), incident_type VARCHAR(40) NOT NULL, onset_s FLOAT NOT NULL,
    expect VARCHAR(5) NOT NULL, bundle_path TEXT NOT NULL, created_by VARCHAR(32) NOT NULL,
    created_at DATETIME NOT NULL, UNIQUE(project_id, contract_id)
);
CREATE INDEX ix_test_set_items_project_id ON test_set_items(project_id);
CREATE TABLE test_set_groups (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    project_id VARCHAR(32) NOT NULL REFERENCES projects ON DELETE CASCADE,
    name VARCHAR(60) NOT NULL, created_at DATETIME NOT NULL, UNIQUE(project_id, name)
);
CREATE INDEX ix_test_set_groups_project_id ON test_set_groups(project_id);
CREATE TABLE test_set_group_items (
    item_id VARCHAR(32) NOT NULL PRIMARY KEY REFERENCES test_set_items ON DELETE CASCADE,
    group_id VARCHAR(32) NOT NULL REFERENCES test_set_groups ON DELETE CASCADE
);
CREATE INDEX ix_test_set_group_items_group_id ON test_set_group_items(group_id);
CREATE TABLE run_infos (
    test_run_pk VARCHAR(32) NOT NULL PRIMARY KEY REFERENCES test_runs ON DELETE CASCADE,
    project_id VARCHAR(32) NOT NULL REFERENCES projects ON DELETE CASCADE,
    repeats INTEGER NOT NULL, group_name VARCHAR(60)
);
CREATE INDEX ix_run_infos_project_id ON run_infos(project_id);
INSERT INTO test_set_items VALUES ('pin','p','pause','Wait for caller','call','c',NULL,'vendor-42',
 'reception','talk-over',2.5,'hold','p/pause.hotato','alice','2026-12-17 11:00:00');
INSERT INTO test_set_groups VALUES ('group1','p','Interruptions','2026-12-17 11:30:00');
INSERT INTO test_set_group_items VALUES ('pin','group1');
INSERT INTO test_runs VALUES ('repeat','p','test-set-7','2026-12-17 12:00:00','2026-12-17 12:01:00',
 'test set','reception','hotato','verify',1,0,0,'2026-12-17 12:01:00');
INSERT INTO test_cases VALUES ('repeat-case','p','repeat','pause','Wait for caller','','Hold',2,0,0,0,
 '[{"name":"Hold","pass_rate":0}]',
 '[{"verdicts":[{"criterion":"Hold","verdict":"fail","explanation":"Overlap"}]},
   {"verdicts":[{"criterion":"Hold","verdict":"fail","explanation":"Overlap"}]}]');
INSERT INTO run_infos VALUES ('repeat','p',2,'Interruptions');

CREATE TABLE saml_connections (
    org_id VARCHAR(32) NOT NULL PRIMARY KEY REFERENCES orgs ON DELETE CASCADE,
    idp_entity_id VARCHAR(500) NOT NULL, idp_sso_url VARCHAR(500) NOT NULL,
    idp_certs TEXT NOT NULL, idp_certs_old TEXT NOT NULL, old_until DATETIME,
    allow_idp_initiated BOOLEAN NOT NULL, enabled BOOLEAN NOT NULL, enforce BOOLEAN NOT NULL,
    jit BOOLEAN NOT NULL, default_role VARCHAR(10) NOT NULL, last_test_at DATETIME,
    last_test_ok BOOLEAN, last_test_detail VARCHAR(300), updated_at DATETIME NOT NULL,
    updated_by VARCHAR(32)
);
-- Saved but not yet tested/enabled.
INSERT INTO saml_connections VALUES ('other','urn:other','https://other.test/saml','','',NULL,
 0,0,0,1,'member',NULL,NULL,NULL,'2026-12-17 10:00:00','bob');
