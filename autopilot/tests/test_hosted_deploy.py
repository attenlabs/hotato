"""Hotato Cloud deployment: the Terraform for the hosted app (infra/hosted.tf), the billing
wiring it feeds (infra/billing.tf) and build/deploy-hosted.sh, checked offline. The script runs
with a gcloud on PATH that records every call and fails, so a dry run that calls it is caught."""
import os
import re
import shutil
import stat
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
AUTOPILOT = os.path.dirname(HERE)
REPO = os.path.dirname(AUTOPILOT)
SCRIPT = os.path.join(AUTOPILOT, "build", "deploy-hosted.sh")


def read(*parts):
    return open(os.path.join(AUTOPILOT, *parts), encoding="utf-8").read()


def block(text, head):
    """The body of the block whose opening line is `head {`, by brace depth."""
    i = text.index(head + " {\n")
    depth, j = 0, i + len(head) + 1
    while True:
        c = text[j]
        depth += c == "{"
        depth -= c == "}"
        j += 1
        if depth == 0:
            return text[i:j]


def variable_default(text, name):
    m = re.search(r'variable "%s" \{\n  type        = \w+\n  default     = ([^\n]+)' % name, text)
    assert m, name
    return m.group(1)


# --- infra
def test_terraform_files_balance_their_braces():
    for f in ("hosted.tf", "billing.tf"):
        text = re.sub(r'"(?:[^"\\]|\\.)*"', '""', read("infra", f))
        text = re.sub(r"#[^\n]*", "", text)
        assert text.count("{") == text.count("}"), f


def test_hosted_is_off_by_default_and_gates_every_resource():
    tf = read("infra", "hosted.tf")
    assert variable_default(tf, "hosted_enabled") == "false"
    assert variable_default(tf, "hosted_secrets_ready") == "false"
    assert variable_default(tf, "hosted_domain") == '""'
    for m in re.finditer(r'resource "(\w+)" "(\w+)" \{\n  (\w+)\s+= ([^\n]+)', tf):
        kind, name, attr, value = m.groups()
        assert attr in ("count", "for_each"), (kind, name)
        assert "local.hosted" in value or "var.hosted_enabled" in value, (kind, name)


def test_hosted_service_shape():
    svc = block(read("infra", "hosted.tf"), 'resource "google_cloud_run_v2_service" "hosted"')
    assert 'name     = "hotato-cloud"' in svc
    assert "min_instance_count = 0" in svc
    assert "max_instance_count = var.hosted_max_instances" in svc
    assert 'cpu    = "1"' in svc and 'memory = "512Mi"' in svc
    assert "google_service_account.hosted[0].email" in svc
    assert "cloud_sql_instance" in svc and 'mount_path = "/cloudsql"' in svc
    assert 'path = "/healthz"' in svc
    assert "template[0].containers[0].image" in svc  # the deploy script owns the image
    # secrets only through Secret Manager references, never as plain values
    tf = read("infra", "hosted.tf")
    secret_env = block(tf, "  hosted_secret_env =")
    for env in ("DATABASE_URL", "HOTATO_CLOUD_SECRET", "HOTATO_CLOUD_ADMIN_TOKEN"):
        assert env in secret_env
    assert "secret_key_ref" in svc and "var.hosted_secrets_ready" in svc
    plain = block(tf, "  hosted_env =")
    for env in ("HOTATO_CLOUD_CHECKOUT_PRO", "HOTATO_CLOUD_CHECKOUT_TEAM",
                "HOTATO_CLOUD_BILLING_PORTAL_URL", "HOTATO_CLOUD_ALLOW_SIGNUP"):
        assert env in plain
    assert "SECRET" not in plain and "DATABASE_URL" not in plain


def test_hosted_env_turns_plans_and_email_links_on():
    """Self-serve Free needs plans on (else every hosted org is unlimited), sign-up by
    emailed link, and links built from the public URL, never from a Host header."""
    tf = read("infra", "hosted.tf")
    plain = block(tf, "  hosted_env =")
    assert 'HOTATO_CLOUD_PLANS = "true"' in plain
    assert 'HOTATO_CLOUD_VERIFY_EMAIL = "true"' in plain
    assert "HOTATO_CLOUD_PUBLIC_URL" in plain and "HOTATO_SMTP_HOST" in plain
    assert "PASSWORD" not in plain and "MAIL_OUTBOX" not in plain
    # the relay password is a secret, wired only once it has a version
    assert 'HOTATO_SMTP_PASSWORD = "hosted-smtp-password"' in tf
    assert "local.hosted_smtp && var.hosted_smtp_ready" in tf
    assert variable_default(tf, "hosted_smtp_ready") == "false"


def test_hosted_database_is_protected_and_backed_up():
    db = block(read("infra", "hosted.tf"), 'resource "google_sql_database_instance" "hosted"')
    assert 'database_version    = "POSTGRES_16"' in db
    assert "deletion_protection = true" in db
    assert "deletion_protection_enabled = true" in db
    assert re.search(r"backup_configuration \{\n\s+enabled\s+= true", db)
    assert "point_in_time_recovery_enabled = true" in db
    assert "authorized_networks" not in db
    assert variable_default(read("infra", "hosted.tf"), "hosted_db_tier") == '"db-f1-micro"'


def test_hosted_identity_is_least_privilege():
    tf = read("infra", "hosted.tf")
    sql = block(tf, 'resource "google_project_iam_member" "hosted_sql_client"')
    assert 'role    = "roles/cloudsql.client"' in sql and "condition {" in sql
    roles = re.findall(r'role\s+= "([^"]+)"', tf)
    assert sorted(set(roles)) == ["roles/cloudkms.cryptoKeyEncrypterDecrypter",
                                  "roles/cloudsql.client", "roles/run.invoker",
                                  "roles/secretmanager.secretAccessor",
                                  "roles/storage.objectAdmin"]
    # objects in its own bucket only (a bucket-level grant, never a project role)
    assert 'resource "google_project_iam_member"' not in tf.replace(
        'resource "google_project_iam_member" "hosted_sql_client"', "")
    # the key grant goes to Cloud Storage's service agent, and only when a key is set
    kms = block(tf, 'resource "google_kms_crypto_key_iam_member" "hosted_artifacts"')
    assert 'var.hosted_artifact_kms_key != ""' in kms and "email_address" in kms
    public = block(tf, 'resource "google_cloud_run_v2_service_iam_member" "hosted_public"')
    assert "google_cloud_run_v2_service.hosted[0].name" in public


def test_retention_purge_runs_daily_on_the_app_image_and_settings():
    tf = read("infra", "hosted.tf")
    assert variable_default(tf, "hosted_retention_cron") == '"30 3 * * *"'
    assert "hosted_retention = var.hosted_enabled && var.hosted_secrets_ready ? 1 : 0" in tf
    job = block(tf, 'resource "google_cloud_run_v2_job" "hosted_retention"')
    assert 'name     = "hotato-cloud-retention"' in job
    assert "google_service_account.hosted[0].email" in job
    assert "google_cloud_run_v2_service.hosted[0].template[0].containers[0].image" in job
    assert 'args = ["exec", "python", "-m", "hotato.cloud.retention"]' in job
    assert "for_each = local.hosted_job_env" in job and "for_each = local.hosted_service_secret_env" in job
    assert "hosted_job_env = merge(local.hosted_env," in tf  # the app settings, smaller pool
    assert "cloud_sql_instance" in job and "ignore_changes" in job
    sched = block(tf, 'resource "google_cloud_scheduler_job" "hosted_retention"')
    assert "schedule  = var.hosted_retention_cron" in sched
    assert "google_cloud_run_v2_job.hosted_retention[0].name}:run" in sched
    assert "google_service_account.hosted_scheduler[0].email" in sched
    runs = block(tf, 'resource "google_cloud_run_v2_job_iam_member" "hosted_scheduler_runs"')
    assert "google_service_account.hosted_scheduler[0].email" in runs


def test_pipeline_ships_the_retention_and_worker_jobs_with_the_hosted_image():
    pipeline = read("build", "pipeline.sh")
    hosted = re.search(r"\n    hosted\)\n(.*?);;", pipeline, re.S).group(1)
    assert "service hotato-cloud cloud" in hosted and 'echo "job $h cloud"' in hosted
    assert "for h in hotato-cloud-retention hotato-cloud-worker" in hosted
    assert "grep -vE '^hotato-(meter|sprint-fulfil|cloud-retention|cloud-worker)$'" in pipeline
    deploy = read("build", "deploy-hosted.sh")
    assert "for JOB in hotato-cloud-retention hotato-cloud-worker" in deploy
    assert 'jobs update "$JOB"' in deploy


def test_worker_runs_on_a_schedule_on_the_app_image_and_settings():
    tf = read("infra", "hosted.tf")
    assert variable_default(tf, "hosted_worker_cron") == '"* * * * *"'
    job = block(tf, 'resource "google_cloud_run_v2_job" "hosted_worker"')
    assert "count    = local.hosted_retention" in job
    assert 'name     = "hotato-cloud-worker"' in job
    assert 'args  = ["exec", "python", "-m", "hotato.cloud", "worker", "--budget-s", "3000"]' in job
    assert 'timeout         = "3600s"' in job          # longer than the drain budget
    assert "google_cloud_run_v2_service.hosted[0].template[0].containers[0].image" in job
    assert "for_each = local.hosted_job_env" in job and "for_each = local.hosted_service_secret_env" in job
    assert "hosted_job_env = merge(local.hosted_env," in tf  # the app settings, smaller pool
    assert "cloud_sql_instance" in job and "ignore_changes" in job
    sched = block(tf, 'resource "google_cloud_scheduler_job" "hosted_worker"')
    assert "schedule  = var.hosted_worker_cron" in sched
    assert "google_cloud_run_v2_job.hosted_worker[0].name}:run" in sched
    runs = block(tf, 'resource "google_cloud_run_v2_job_iam_member" "hosted_scheduler_runs_worker"')
    assert "google_service_account.hosted_scheduler[0].email" in runs
    # CPU only during requests means the web tier only queues; the worker runs the queue
    assert "cpu_idle          = var.hosted_cpu_idle" in tf
    assert 'HOTATO_CLOUD_BACKGROUND         = var.hosted_cpu_idle ? "queue" : "thread"' in tf


def test_artifacts_live_in_a_private_bucket_only_the_app_reads():
    tf = read("infra", "hosted.tf")
    bucket = block(tf, 'resource "google_storage_bucket" "hosted_artifacts"')
    assert "uniform_bucket_level_access = true" in bucket
    assert 'public_access_prevention    = "enforced"' in bucket
    assert "force_destroy               = false" in bucket
    assert "soft_delete_policy" in bucket and "default_kms_key_name" in bucket
    iam = block(tf, 'resource "google_storage_bucket_iam_member" "hosted_artifacts"')
    assert '"roles/storage.objectAdmin"' in iam and "google_service_account.hosted[0].email" in iam
    assert "HOTATO_CLOUD_ARTIFACT_BUCKET   = local.hosted_artifact_bucket" in tf
    assert variable_default(tf, "hosted_artifact_max_age_days") == "0"


def test_database_availability_and_pool_are_variables_with_todays_defaults():
    tf = read("infra", "hosted.tf")
    assert variable_default(tf, "hosted_db_availability_type") == '"ZONAL"'
    assert variable_default(tf, "hosted_db_backup_location") == '""'
    assert "availability_type           = var.hosted_db_availability_type" in tf
    assert "value = tostring(local.hosted_db_max_connections)" in tf
    # defaults: (2 instances + 2 jobs) * (4 + 4) + 10 = 42, so the flag stays at 50
    assert "max(50, (var.hosted_max_instances + 2) * local.hosted_db_conns_per_process + 10)" in tf
    assert variable_default(tf, "hosted_db_pool_size") == "4"
    assert variable_default(tf, "hosted_db_max_overflow") == "4"


def test_hosted_app_is_watched():
    tf = read("infra", "hosted.tf")
    up = block(tf, 'resource "google_monitoring_uptime_check_config" "hosted"')
    assert 'path           = "/health"' in up
    down = block(tf, 'resource "google_monitoring_alert_policy" "hosted_down"')
    assert "notification_channels = local.notify_owner" in down
    for name in ("hosted_5xx", "hosted_worker_stalled"):
        pol = block(tf, f'resource "google_monitoring_alert_policy" "{name}"')
        assert "notification_channels = local.notify_lanes" in pol
    assert 'HOTATO_CLOUD_LOG_FORMAT = "json"' in tf


def test_domain_mapping_only_when_a_domain_is_set():
    dm = block(read("infra", "hosted.tf"), 'resource "google_cloud_run_domain_mapping" "hosted"')
    assert 'var.hosted_enabled && var.hosted_domain != ""' in dm
    assert "route_name = google_cloud_run_v2_service.hosted[0].name" in dm


def test_billing_reads_plans_and_the_hosted_url():
    tf = read("infra", "billing.tf")
    assert "METER_FREE_CALLS" not in tf
    assert 'name  = "PLAN_PRICE_IDS"' in tf and "value = var.plan_price_ids" in tf
    assert "google_cloud_run_v2_service.hosted[0].uri" in tf
    assert "meter         = { HOSTED_APP_URL = local.billing_hosted_url }" in tf
    # the admin token secret exists whenever either side needs it
    assert 'var.billing_enabled || var.hosted_enabled ? ["hosted-admin-token"]' in tf
    assert 'output "hosted_app_url"' in read("infra", "hosted.tf")


def test_hosted_image_is_built_from_the_cloud_dockerfile():
    cb = read("build", "cloudbuild-hosted.yaml")
    assert '"-f", "Dockerfile.cloud"' in cb and "/cloud:${_TAG}" in cb
    dockerfile = open(os.path.join(REPO, "Dockerfile.cloud"), encoding="utf-8").read()
    # the cloud and sso dependencies come from the hashed lock; hotato itself installs with --no-deps
    assert "--require-hashes -r /tmp/requirements-cloud.txt" in dockerfile and "--no-deps" in dockerfile
    assert "8080" in dockerfile and "/healthz" in dockerfile


# --- deploy script
@pytest.fixture
def fake_gcloud(tmp_path):
    if shutil.which("bash") is None or shutil.which("git") is None:
        pytest.skip("needs bash and git")
    # The script tags its image from the checkout; Cloud Build uploads the tree without .git.
    if subprocess.run(["git", "-C", REPO, "rev-parse", "--is-inside-work-tree"],
                      capture_output=True).returncode != 0:
        pytest.skip("needs a git checkout (the build's upload has no .git)")
    bindir, log = tmp_path / "bin", tmp_path / "calls.log"
    bindir.mkdir()
    for tool in ("gcloud", "curl", "docker"):
        p = bindir / tool
        p.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\nexit 97\n')
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
           "PROJECT_ID": "proj-x", "REGION": "us-central1"}
    return env, log


def run_script(env, *args):
    return subprocess.run(["bash", SCRIPT, *args], env=env, cwd=AUTOPILOT,
                          capture_output=True, text=True, timeout=60)


def test_script_parses():
    if shutil.which("bash") is None:
        pytest.skip("needs bash")
    assert subprocess.run(["bash", "-n", SCRIPT]).returncode == 0


def test_dry_run_prints_the_rollout_and_runs_nothing(fake_gcloud):
    env, log = fake_gcloud
    r = run_script(env)
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "+ gcloud builds submit --project proj-x --config autopilot/build/cloudbuild-hosted.yaml" in out
    assert re.search(r"\+ gcloud run deploy hotato-cloud .*--image us-central1-docker\.pkg\.dev/proj-x/hotato/cloud:[0-9a-f]{12}", out)
    assert "<service URL>/health" in out and "/healthz" not in out and "printed only" in out
    assert not log.exists()


def test_secrets_dry_run_names_every_secret_and_runs_nothing(fake_gcloud):
    env, log = fake_gcloud
    r = run_script(env, "secrets")
    assert r.returncode == 0, r.stderr
    for name in ("hosted-database-url", "hosted-session-secret", "hosted-admin-token"):
        assert name in r.stdout
    assert "host=/cloudsql/proj-x:us-central1:hotato-cloud" in r.stdout
    assert "printed only" in r.stdout and not log.exists()


def test_unknown_argument_is_a_usage_error(fake_gcloud):
    env, log = fake_gcloud
    r = run_script(env, "--yes")
    assert r.returncode == 2 and "usage" in r.stderr and not log.exists()


def gcloud_answering(env, log, describe_env):
    """Replace the fake gcloud: `run services describe` prints describe_env and succeeds;
    every other call is logged and fails."""
    path = os.path.join(env["PATH"].split(os.pathsep)[0], "gcloud")
    with open(path, "w") as fh:
        fh.write(f'#!/bin/sh\necho "gcloud $*" >> "{log}"\n'
                 f'case "$*" in "run services describe"*) echo "{describe_env}"; exit 0 ;; esac\n'
                 "exit 97\n")


def require_clean_tree():
    clean = subprocess.run(["git", "status", "--porcelain", "--", "src", "pyproject.toml",
                            "Dockerfile.cloud", "README.pypi.md", "MANIFEST.in",
                            "autopilot/build"], cwd=REPO, capture_output=True, text=True)
    if clean.stdout.strip():
        pytest.skip("uncommitted changes: the script stops at its commit check first")


def test_go_stops_before_building_when_no_secrets_are_wired(fake_gcloud):
    require_clean_tree()
    env, log = fake_gcloud
    gcloud_answering(env, log, "{'name': 'HOTATO_CLOUD_ALLOW_SIGNUP', 'value': 'false'}")
    r = run_script(env, "--go")
    assert r.returncode == 3 and "no secrets wired" in r.stderr
    calls = log.read_text().splitlines()
    assert calls and all(c.startswith("gcloud run services describe") for c in calls)


def test_go_builds_once_the_secrets_are_wired(fake_gcloud):
    require_clean_tree()
    env, log = fake_gcloud
    gcloud_answering(env, log, "{'name': 'HOTATO_CLOUD_SECRET', 'valueFrom': {}}")
    r = run_script(env, "--go")
    assert r.returncode == 97  # the fake build fails; the script stops there
    calls = log.read_text().splitlines()
    assert calls[-1].startswith("gcloud builds submit") and not any("run deploy" in c for c in calls)


def test_secrets_go_stops_when_the_listing_fails(fake_gcloud):
    env, log = fake_gcloud
    r = run_script(env, "secrets", "--go")
    assert r.returncode == 1 and "could not list" in r.stderr
    calls = log.read_text().splitlines()
    assert len(calls) == 1 and calls[0].startswith("gcloud secrets versions list hosted-database-url")
