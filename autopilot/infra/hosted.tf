# Hotato Cloud: the hosted team app (src/hotato/cloud, image from the repository's
# Dockerfile.cloud) on Cloud Run, with its Postgres database on Cloud SQL.
#
# Off by default. hosted_enabled = true creates the database, the secrets, the identity and the
# service (running a placeholder image). The secrets get their values from
# build/deploy-hosted.sh secrets --go (the operator's step); hosted_secrets_ready = true then
# wires them into the service, and build/deploy-hosted.sh --go rolls out the app image.
# Terraform never touches the image afterwards. RUNBOOK: Hotato Cloud go-live.

variable "hosted_enabled" {
  type        = bool
  default     = false
  description = "Create the hosted team app: Cloud SQL Postgres, its secrets, its service account and the Cloud Run service hotato-cloud."
}

variable "hosted_secrets_ready" {
  type        = bool
  default     = false
  description = "Wire hosted-database-url, hosted-session-secret and hosted-admin-token into hotato-cloud. Set true only after build/deploy-hosted.sh secrets --go has added a version of each (Cloud Run refuses a revision whose secret has none)."
}

variable "hosted_image" {
  type        = string
  default     = ""
  description = "Image the service is created with. Empty: the placeholder; build/deploy-hosted.sh deploys every real revision."
}

variable "hosted_max_instances" {
  type        = number
  default     = 2
  description = "Upper bound on hotato-cloud instances (it scales to zero)."
}

variable "hosted_db_tier" {
  type        = string
  default     = "db-f1-micro"
  description = "Cloud SQL machine tier of the hosted database. The shared-core tiers (db-f1-micro, db-g1-small) carry no Cloud SQL SLA; a dedicated-core tier is db-custom-<vCPUs>-<MiB>, for example db-custom-1-3840."
}

variable "hosted_db_availability_type" {
  type        = string
  default     = "ZONAL"
  description = "ZONAL: one zone. REGIONAL: a standby in a second zone with automatic failover (about twice the instance cost; needs a dedicated-core hosted_db_tier)."
  validation {
    condition     = contains(["ZONAL", "REGIONAL"], var.hosted_db_availability_type)
    error_message = "hosted_db_availability_type is ZONAL or REGIONAL."
  }
}

variable "hosted_db_backup_location" {
  type        = string
  default     = ""
  description = "Where Cloud SQL stores the hosted database's automated backups: a region or multi-region (for example us-east1 or eu). Empty: Cloud SQL's default, the multi-region holding the instance's region. A region other than var.region keeps the backups out of the instance's region."
}

variable "hosted_db_pool_size" {
  type        = number
  default     = 4
  description = "HOTATO_CLOUD_DB_POOL_SIZE: database connections each hotato-cloud instance, worker run and retention run keeps open."
}

variable "hosted_db_max_overflow" {
  type        = number
  default     = 4
  description = "HOTATO_CLOUD_DB_MAX_OVERFLOW: connections each process may open beyond the pool under load. The database's max_connections is sized from these, hosted_max_instances and the two jobs."
}

variable "hosted_cpu_idle" {
  type        = bool
  default     = true
  description = "true: hotato-cloud gets CPU only while it serves a request (request-based billing), so console test runs and background jobs are only queued (HOTATO_CLOUD_BACKGROUND=queue) and the worker job runs them. false: CPU stays allocated (instance-based billing, higher cost) and they run on in-process threads at once; the worker still runs monitors and anything left behind."
}

variable "hosted_worker_cron" {
  type        = string
  default     = "* * * * *"
  description = "When the worker (python -m hotato.cloud worker: due project monitors, background jobs, queued test runs) runs, UTC cron. Each run is one Cloud Run job execution; overlapping runs are safe."
}

variable "hosted_rate_limit_per_min" {
  type        = number
  default     = 300
  description = "HOTATO_CLOUD_RATE_LIMIT_PER_MIN: requests a minute one API token, or one client address without a token, may make of one instance before HTTP 429. 0 = no limit."
}

variable "hosted_artifact_bucket" {
  type        = string
  default     = ""
  description = "Name of the private Cloud Storage bucket for call recordings and contract bundles. Empty: <project_id>-hotato-cloud-artifacts."
}

variable "hosted_artifact_kms_key" {
  type        = string
  default     = ""
  description = "Optional Cloud KMS key (projects/.../cryptoKeys/...) the artifact bucket encrypts new objects with (CMEK). Empty: Google-managed encryption. Set: Cloud Storage's service agent is granted encrypt/decrypt on the key."
}

variable "hosted_artifact_soft_delete_days" {
  type        = number
  default     = 7
  description = "Days a deleted or overwritten recording stays restorable (Cloud Storage soft delete) before it is gone for good. 0 = deleted at once."
}

variable "hosted_artifact_max_age_days" {
  type        = number
  default     = 0
  description = "Backstop lifecycle rule: delete any artifact object older than this many days, whatever a workspace's retention says. 0 = no such rule (the daily retention job applies each workspace's own policy). Set it to the longest retention the plans offer."
}

variable "hosted_domain" {
  type        = string
  default     = ""
  description = "Custom domain mapped to hotato-cloud, for example app.hotato.dev. Empty: no mapping; the run.app URL serves the app."
}

variable "hosted_allow_signup" {
  type        = bool
  default     = false
  description = "HOTATO_CLOUD_ALLOW_SIGNUP: anyone may create a free organisation. False: accounts come from paid checkouts and invites only."
}

variable "hosted_checkout_pro" {
  type        = string
  default     = ""
  description = "HOTATO_CLOUD_CHECKOUT_PRO: the Stripe Payment Link for the pro plan (public)."
}

variable "hosted_checkout_team" {
  type        = string
  default     = ""
  description = "HOTATO_CLOUD_CHECKOUT_TEAM: the Stripe Payment Link for the team plan (public)."
}

variable "hosted_billing_portal_url" {
  type        = string
  default     = ""
  description = "HOTATO_CLOUD_BILLING_PORTAL_URL: the Stripe customer portal login link (public). Also shown on a suspended workspace."
}

variable "hosted_smtp_host" {
  type        = string
  default     = ""
  description = "HOTATO_SMTP_HOST: the relay that sends sign-up and sign-in links (STARTTLS on hosted_smtp_port). Empty: no email links; accounts then open from invite links."
}

variable "hosted_smtp_port" {
  type        = number
  default     = 587
  description = "HOTATO_SMTP_PORT."
}

variable "hosted_smtp_user" {
  type        = string
  default     = ""
  description = "HOTATO_SMTP_USER. Set: the secret hosted-smtp-password is created; hosted_smtp_ready wires it in as HOTATO_SMTP_PASSWORD."
}

variable "hosted_smtp_ready" {
  type        = bool
  default     = false
  description = "Wire hosted-smtp-password into hotato-cloud as HOTATO_SMTP_PASSWORD. Set true only after infra/hosted-golive.sh smtp has added a version (Cloud Run refuses a revision whose secret has none)."
}

variable "hosted_smtp_from" {
  type        = string
  default     = ""
  description = "HOTATO_SMTP_FROM, for example \"hotato <no-reply@hotato.dev>\"."
}

variable "hosted_retention_cron" {
  type        = string
  default     = "30 3 * * *"
  description = "When the daily retention purge (python -m hotato.cloud.retention) runs, UTC cron. It applies each workspace's retention policy from Security, purges deleted projects and workspaces past their grace period (with their artifact objects) and pseudonymises old audit entries."
}
locals {
  hosted = var.hosted_enabled ? 1 : 0
  # Database connections each process may hold (pool plus overflow); the database allows every
  # service instance, the worker and the retention job that many, plus room for an operator.
  hosted_db_conns_per_process = var.hosted_db_pool_size + var.hosted_db_max_overflow
  hosted_db_max_connections   = max(50, (var.hosted_max_instances + 2) * local.hosted_db_conns_per_process + 10)
  hosted_artifact_bucket      = var.hosted_artifact_bucket != "" ? var.hosted_artifact_bucket : "${var.project_id}-hotato-cloud-artifacts"
  hosted_smtp                 = var.hosted_smtp_user != ""
  hosted_secrets = var.hosted_enabled ? toset(concat(
    ["hosted-database-url", "hosted-session-secret"],
    local.hosted_smtp ? ["hosted-smtp-password"] : [],
  )) : toset([])
  # Environment variable -> secret id. hosted-admin-token is the billing service's secret too.
  hosted_secret_env = {
    DATABASE_URL             = "hosted-database-url"
    HOTATO_CLOUD_SECRET      = "hosted-session-secret"
    HOTATO_CLOUD_ADMIN_TOKEN = "hosted-admin-token"
  }
  # What the service reads from Secret Manager: the above, plus the relay password once set.
  hosted_service_secret_env = merge(local.hosted_secret_env,
  local.hosted_smtp && var.hosted_smtp_ready ? { HOTATO_SMTP_PASSWORD = "hosted-smtp-password" } : {})
  hosted_env = {
    HOTATO_CLOUD_ALLOW_SIGNUP       = tostring(var.hosted_allow_signup)
    HOTATO_CLOUD_TRUST_PROXY        = "true" # Cloud Run's front end sets X-Forwarded-For and -Proto
    HOTATO_CLOUD_SECURE_COOKIES     = "true" # Cloud Run serves HTTPS only
    HOTATO_CLOUD_CHECKOUT_PRO       = var.hosted_checkout_pro
    HOTATO_CLOUD_CHECKOUT_TEAM      = var.hosted_checkout_team
    HOTATO_CLOUD_BILLING_PORTAL_URL = var.hosted_billing_portal_url
    HOTATO_CLOUD_BILLING_URL        = var.hosted_billing_portal_url
    # Plans on: self-serve organisations start on Free and its hard limits apply (402);
    # without this every hosted organisation would be unlimited.
    HOTATO_CLOUD_PLANS = "true"
    # Self-serve sign-up proves the mailbox through an emailed link (emailauth.py).
    HOTATO_CLOUD_VERIFY_EMAIL = "true"
    # Email links and alert links point here, never at a request's Host header.
    HOTATO_CLOUD_PUBLIC_URL = var.hosted_domain != "" ? "https://${var.hosted_domain}" : var.hosted_app_url
    HOTATO_SMTP_HOST        = var.hosted_smtp_host
    HOTATO_SMTP_PORT        = tostring(var.hosted_smtp_port)
    HOTATO_SMTP_USER        = var.hosted_smtp_user
    HOTATO_SMTP_FROM        = var.hosted_smtp_from
    # Recordings and contract bundles live in the artifact bucket; the instance's own disk
    # (in memory on Cloud Run) is only a bounded cache.
    HOTATO_CLOUD_ARTIFACT_BUCKET   = local.hosted_artifact_bucket
    HOTATO_CLOUD_ARTIFACT_DIR      = "/tmp/hotato-artifacts"
    HOTATO_CLOUD_ARTIFACT_CACHE_MB = "64"
    # Without CPU between requests, test runs and jobs wait for the worker job.
    HOTATO_CLOUD_BACKGROUND         = var.hosted_cpu_idle ? "queue" : "thread"
    HOTATO_CLOUD_RATE_LIMIT_PER_MIN = tostring(var.hosted_rate_limit_per_min)
    HOTATO_CLOUD_DB_POOL_SIZE       = tostring(var.hosted_db_pool_size)
    HOTATO_CLOUD_DB_MAX_OVERFLOW    = tostring(var.hosted_db_max_overflow)
    # One JSON object a line: Cloud Logging severity, request ids, Error Reporting events.
    HOTATO_CLOUD_LOG_FORMAT = "json"
    GOOGLE_CLOUD_PROJECT    = var.project_id
  }
}

locals {
  # The worker and retention jobs work serially: two connections each are enough.
  hosted_job_env = merge(local.hosted_env, { HOTATO_CLOUD_DB_POOL_SIZE = "2", HOTATO_CLOUD_DB_MAX_OVERFLOW = "0" })
}

resource "google_project_service" "hosted_api" {
  for_each           = var.hosted_enabled ? toset(["cloudscheduler.googleapis.com", "run.googleapis.com", "secretmanager.googleapis.com", "sqladmin.googleapis.com", "storage.googleapis.com"]) : toset([])
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# ---- Database: Cloud SQL Postgres, reached only through the Cloud SQL connector ------------
# No authorised networks: the public IP accepts only IAM-authorised connector connections.
resource "google_sql_database_instance" "hosted" {
  count               = local.hosted
  name                = "hotato-cloud"
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = true

  settings {
    tier                        = var.hosted_db_tier
    edition                     = "ENTERPRISE" # the shared-core tiers exist only in this edition
    availability_type           = var.hosted_db_availability_type
    disk_type                   = "PD_SSD"
    disk_size                   = 10
    disk_autoresize             = true
    deletion_protection_enabled = true

    backup_configuration {
      enabled                        = true
      start_time                     = "07:00"
      point_in_time_recovery_enabled = true
      transaction_log_retention_days = 7
      location                       = var.hosted_db_backup_location != "" ? var.hosted_db_backup_location : null
      backup_retention_settings {
        retained_backups = 14
        retention_unit   = "COUNT"
      }
    }

    ip_configuration {
      ipv4_enabled = true
      ssl_mode     = "ENCRYPTED_ONLY"
    }

    maintenance_window {
      day  = 7
      hour = 8
    }

    # Each process pools hosted_db_pool_size + hosted_db_max_overflow connections (set in its
    # environment); local.hosted_db_max_connections leaves room for every instance, both jobs
    # and an operator. 50 at the defaults.
    database_flags {
      name  = "max_connections"
      value = tostring(local.hosted_db_max_connections)
    }
  }
  lifecycle {
    precondition {
      condition     = var.hosted_db_availability_type == "ZONAL" || startswith(var.hosted_db_tier, "db-custom-") || startswith(var.hosted_db_tier, "db-perf-optimized-")
      error_message = "REGIONAL availability needs a dedicated-core hosted_db_tier (db-custom-* or db-perf-optimized-*); shared-core tiers have no failover standby."
    }
  }
  depends_on = [google_project_service.hosted_api]
}

resource "google_sql_database" "hosted" {
  count    = local.hosted
  name     = "hotato"
  instance = google_sql_database_instance.hosted[0].name
}

# The password is set by build/deploy-hosted.sh secrets (it never enters Terraform state).
resource "google_sql_user" "hosted" {
  count           = local.hosted
  name            = "hotato"
  instance        = google_sql_database_instance.hosted[0].name
  deletion_policy = "ABANDON"
  lifecycle {
    ignore_changes = [password]
  }
}

# ---- Secrets (values added by build/deploy-hosted.sh secrets) -------------------------------
resource "google_secret_manager_secret" "hosted" {
  for_each  = local.hosted_secrets
  secret_id = each.value
  replication {
    auto {}
  }
  depends_on = [google_project_service.hosted_api]
}

# ---- Identity: reads its three secrets and connects to its one database -------------------
resource "google_service_account" "hosted" {
  count        = local.hosted
  account_id   = "hotato-cloud"
  display_name = "Hotato Cloud app (hotato-cloud service)"
}

locals {
  hosted_secret_ids = merge(
    { for k, v in google_secret_manager_secret.hosted : k => v.id },
    { for k, v in google_secret_manager_secret.billing : k => v.id if k == "hosted-admin-token" },
  )
}

resource "google_secret_manager_secret_iam_member" "hosted_secrets" {
  for_each  = var.hosted_enabled ? toset(values(local.hosted_service_secret_env)) : toset([])
  secret_id = local.hosted_secret_ids[each.value]
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.hosted[0].email}"
}

resource "google_project_iam_member" "hosted_sql_client" {
  count   = local.hosted
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.hosted[0].email}"
  condition {
    title      = "hotato-cloud-instance-only"
    expression = "resource.name == \"projects/${var.project_id}/instances/${google_sql_database_instance.hosted[0].name}\" && resource.service == \"sqladmin.googleapis.com\""
  }
}

# ---- Artifact bucket: call recordings, contract bundles and review fixtures -----------------
# Private (uniform access, public access prevention enforced); only the app's identity reads and
# writes it. A deletion (retention, a removed test-set item) stays restorable for
# hosted_artifact_soft_delete_days, then is gone. Versioning stays off, so a delete is a delete.
data "google_storage_project_service_account" "hosted" {
  count = var.hosted_enabled && var.hosted_artifact_kms_key != "" ? 1 : 0
}

resource "google_kms_crypto_key_iam_member" "hosted_artifacts" {
  count         = var.hosted_enabled && var.hosted_artifact_kms_key != "" ? 1 : 0
  crypto_key_id = var.hosted_artifact_kms_key
  role          = "roles/cloudkms.cryptoKeyEncrypterDecrypter"
  member        = "serviceAccount:${data.google_storage_project_service_account.hosted[0].email_address}"
}

resource "google_storage_bucket" "hosted_artifacts" {
  count                       = local.hosted
  name                        = local.hosted_artifact_bucket
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = false
  }

  soft_delete_policy {
    retention_duration_seconds = var.hosted_artifact_soft_delete_days * 86400
  }

  dynamic "lifecycle_rule" {
    for_each = var.hosted_artifact_max_age_days > 0 ? [var.hosted_artifact_max_age_days] : []
    content {
      condition {
        age = lifecycle_rule.value
      }
      action {
        type = "Delete"
      }
    }
  }

  dynamic "encryption" {
    for_each = var.hosted_artifact_kms_key != "" ? [var.hosted_artifact_kms_key] : []
    content {
      default_kms_key_name = encryption.value
    }
  }

  depends_on = [google_project_service.hosted_api, google_kms_crypto_key_iam_member.hosted_artifacts]
}

resource "google_storage_bucket_iam_member" "hosted_artifacts" {
  count  = local.hosted
  bucket = google_storage_bucket.hosted_artifacts[0].name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.hosted[0].email}"
}

# ---- Service --------------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "hosted" {
  count    = local.hosted
  name     = "hotato-cloud"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.hosted[0].email
    scaling {
      min_instance_count = 0
      max_instance_count = var.hosted_max_instances
    }
    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = [google_sql_database_instance.hosted[0].connection_name]
      }
    }
    containers {
      image = var.hosted_image != "" ? var.hosted_image : local.placeholder_image
      ports {
        container_port = 8080
      }
      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        cpu_idle          = var.hosted_cpu_idle
        startup_cpu_boost = true
      }
      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }
      # A revision takes traffic only once the app answers /healthz (which reads the database).
      startup_probe {
        period_seconds    = 3
        timeout_seconds   = 3
        failure_threshold = 20
        http_get {
          path = "/healthz"
        }
      }
      dynamic "env" {
        for_each = local.hosted_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = var.hosted_secrets_ready ? local.hosted_service_secret_env : {}
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value
              version = "latest"
            }
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].containers[0].image, client, client_version] # build/deploy-hosted.sh deploys the real image
  }
  depends_on = [google_project_service.hosted_api, google_secret_manager_secret_iam_member.hosted_secrets, google_project_iam_member.hosted_sql_client, google_storage_bucket_iam_member.hosted_artifacts]
}

# Public: it is a web app with its own accounts.
resource "google_cloud_run_v2_service_iam_member" "hosted_public" {
  count    = local.hosted
  name     = google_cloud_run_v2_service.hosted[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# ---- Retention purge: a daily job on the app's image, settings and identity -----------------
# Applies every workspace's retention policy (src/hotato/cloud/retention.py). Created once the
# secrets are wired (it needs the database), on the image the service runs then; the deploy
# pipeline (build/pipeline.sh, component hosted) moves it to each new image with the service.
locals {
  hosted_retention = var.hosted_enabled && var.hosted_secrets_ready ? 1 : 0
}

resource "google_cloud_run_v2_job" "hosted_retention" {
  count    = local.hosted_retention
  name     = "hotato-cloud-retention"
  location = var.region

  template {
    template {
      service_account = google_service_account.hosted[0].email
      max_retries     = 1
      timeout         = "3600s"
      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.hosted[0].connection_name]
        }
      }
      containers {
        image = google_cloud_run_v2_service.hosted[0].template[0].containers[0].image
        # the image's entrypoint (deploy/cloud-start.py) settles the same settings, then execs
        args = ["exec", "python", "-m", "hotato.cloud.retention"]
        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }
        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
        dynamic "env" {
          for_each = local.hosted_job_env
          content {
            name  = env.key
            value = env.value
          }
        }
        dynamic "env" {
          for_each = local.hosted_service_secret_env
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = env.value
                version = "latest"
              }
            }
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image, client, client_version] # build/pipeline.sh deploys the real image
  }
  depends_on = [google_project_service.hosted_api, google_secret_manager_secret_iam_member.hosted_secrets, google_project_iam_member.hosted_sql_client, google_storage_bucket_iam_member.hosted_artifacts]
}

# The scheduler's own identity may start this one job and nothing else.
resource "google_service_account" "hosted_scheduler" {
  count        = local.hosted_retention
  account_id   = "hotato-cloud-scheduler"
  display_name = "starts the hotato-cloud retention purge and worker"
}

resource "google_cloud_run_v2_job_iam_member" "hosted_scheduler_runs" {
  count    = local.hosted_retention
  name     = google_cloud_run_v2_job.hosted_retention[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.hosted_scheduler[0].email}"
}

resource "google_cloud_scheduler_job" "hosted_retention" {
  count     = local.hosted_retention
  name      = "hotato-cloud-retention"
  region    = var.region
  schedule  = var.hosted_retention_cron
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.hosted_retention[0].name}:run"
    oauth_token {
      service_account_email = google_service_account.hosted_scheduler[0].email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
  depends_on = [google_project_service.hosted_api, google_cloud_run_v2_job_iam_member.hosted_scheduler_runs]
}

# ---- Worker: due project monitors, background jobs and queued test runs ---------------------
# python -m hotato.cloud worker (src/hotato/cloud/worker.py), started by Cloud Scheduler on
# hosted_worker_cron. Every item is claimed atomically and each phase is held by a database lease,
# so a run that starts while the last is still draining skips that phase instead of piling on.
# Same image, settings and identity as the service; the deploy pipeline moves it to each new image.
resource "google_cloud_run_v2_job" "hosted_worker" {
  count    = local.hosted_retention
  name     = "hotato-cloud-worker"
  location = var.region

  template {
    template {
      service_account = google_service_account.hosted[0].email
      max_retries     = 0 # the next scheduled run picks up whatever this one left
      timeout         = "3600s"
      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.hosted[0].connection_name]
        }
      }
      containers {
        image = google_cloud_run_v2_service.hosted[0].template[0].containers[0].image
        args  = ["exec", "python", "-m", "hotato.cloud", "worker", "--budget-s", "3000"]
        resources {
          limits = {
            cpu    = "1"
            memory = "1Gi"
          }
        }
        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
        dynamic "env" {
          for_each = local.hosted_job_env
          content {
            name  = env.key
            value = env.value
          }
        }
        dynamic "env" {
          for_each = local.hosted_service_secret_env
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = env.value
                version = "latest"
              }
            }
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image, client, client_version] # build/pipeline.sh deploys the real image
  }
  depends_on = [google_project_service.hosted_api, google_secret_manager_secret_iam_member.hosted_secrets, google_project_iam_member.hosted_sql_client, google_storage_bucket_iam_member.hosted_artifacts]
}

resource "google_cloud_run_v2_job_iam_member" "hosted_scheduler_runs_worker" {
  count    = local.hosted_retention
  name     = google_cloud_run_v2_job.hosted_worker[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.hosted_scheduler[0].email}"
}

resource "google_cloud_scheduler_job" "hosted_worker" {
  count     = local.hosted_retention
  name      = "hotato-cloud-worker"
  region    = var.region
  schedule  = var.hosted_worker_cron
  time_zone = "Etc/UTC"

  retry_config {
    retry_count = 0 # the next tick is the retry
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.hosted_worker[0].name}:run"
    oauth_token {
      service_account_email = google_service_account.hosted_scheduler[0].email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
  depends_on = [google_project_service.hosted_api, google_cloud_run_v2_job_iam_member.hosted_scheduler_runs_worker]
}

# ---- Monitoring of the hosted app ----------------------------------------------------------
# Uptime of /health (Cloud Run reserves /healthz on run.app; it reads the database), to the owner like the site and monitor checks in
# monitoring.tf; 5xx answers and a stalled worker go to the lanes. A failed worker or retention
# execution is already reported by monitoring.tf's job_failed (every hotato-* job). Exceptions
# reach Cloud Error Reporting through the app's structured logs (observability.py).
locals {
  hosted_uptime_host = var.hosted_domain != "" ? var.hosted_domain : trimprefix(try(google_cloud_run_v2_service.hosted[0].uri, ""), "https://")
}

resource "google_monitoring_uptime_check_config" "hosted" {
  count        = local.hosted
  display_name = "hotato cloud app"
  timeout      = "10s"
  period       = "300s"

  http_check {
    path           = "/health"
    port           = 443
    use_ssl        = true
    validate_ssl   = true
    request_method = "GET"
  }

  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = var.project_id
      host       = local.hosted_uptime_host
    }
  }
}

resource "google_monitoring_alert_policy" "hosted_down" {
  count        = local.hosted
  display_name = "hotato cloud app down"
  combiner     = "OR"

  conditions {
    display_name = "uptime check failing"
    condition_threshold {
      filter          = "metric.type=\"monitoring.googleapis.com/uptime_check/check_passed\" AND metric.label.check_id=\"${google_monitoring_uptime_check_config.hosted[0].uptime_check_id}\" AND resource.type=\"uptime_url\""
      comparison      = "COMPARISON_GT"
      threshold_value = 1
      duration        = "300s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_NEXT_OLDER"
        cross_series_reducer = "REDUCE_COUNT_FALSE"
        group_by_fields      = ["resource.label.host"]
      }
    }
  }
  alert_strategy {
    notification_prompts = ["OPENED"]
  }
  documentation {
    subject   = "Hotato: the hosted team app is down"
    content   = "The uptime check for https://${local.hosted_uptime_host}/health has failed from more than one region for 5 minutes. /health reads the database, so a database outage shows here too. No notice is sent when it recovers."
    mime_type = "text/markdown"
  }
  notification_channels = local.notify_owner
}

resource "google_monitoring_alert_policy" "hosted_5xx" {
  count        = local.hosted
  display_name = "hotato cloud app 5xx answers"
  combiner     = "OR"

  conditions {
    display_name = "more than 5 server errors in 5 minutes"
    condition_threshold {
      filter          = "metric.type=\"run.googleapis.com/request_count\" AND resource.type=\"cloud_run_revision\" AND resource.label.service_name=\"hotato-cloud\" AND metric.label.response_code_class=\"5xx\""
      comparison      = "COMPARISON_GT"
      threshold_value = 5
      duration        = "0s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }
  alert_strategy {
    auto_close           = "86400s"
    notification_prompts = ["OPENED"]
  }
  documentation {
    subject   = "Hotato: the hosted team app is answering 5xx"
    content   = "hotato-cloud answered more than 5 server errors in 5 minutes. Its logs carry a request_id per line; unhandled exceptions are grouped in Cloud Error Reporting."
    mime_type = "text/markdown"
  }
  notification_channels = local.notify_lanes
}

resource "google_monitoring_alert_policy" "hosted_worker_stalled" {
  count        = local.hosted_retention
  display_name = "hotato cloud worker stalled"
  combiner     = "OR"

  conditions {
    display_name = "no finished worker execution for 30 minutes"
    condition_absent {
      filter   = "metric.type=\"run.googleapis.com/job/completed_execution_count\" AND resource.type=\"cloud_run_job\" AND resource.label.job_name=\"hotato-cloud-worker\""
      duration = "1800s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }
  alert_strategy {
    auto_close           = "86400s"
    notification_prompts = ["OPENED"]
  }
  documentation {
    subject   = "Hotato: the hosted worker has not finished a run in 30 minutes"
    content   = "No execution of hotato-cloud-worker finished in 30 minutes: project monitors, background jobs and (with hosted_cpu_idle) console test runs are not being run. Check the hotato-cloud-worker Cloud Scheduler job and the job's executions."
    mime_type = "text/markdown"
  }
  notification_channels = local.notify_lanes
}

# ---- Custom domain (the domain must be verified for the deploying identity first) -----------
resource "google_cloud_run_domain_mapping" "hosted" {
  count    = var.hosted_enabled && var.hosted_domain != "" ? 1 : 0
  name     = var.hosted_domain
  location = var.region
  metadata {
    namespace = var.project_id
  }
  spec {
    route_name = google_cloud_run_v2_service.hosted[0].name
  }
}

output "hosted_url" {
  value       = try(google_cloud_run_v2_service.hosted[0].uri, null)
  description = "hotato-cloud's run.app URL. The billing service uses it as HOSTED_APP_URL unless hosted_app_url is set."
}

output "hosted_app_url" {
  value       = var.hosted_enabled ? (var.hosted_domain != "" ? "https://${var.hosted_domain}" : try(google_cloud_run_v2_service.hosted[0].uri, null)) : null
  description = "The address customers use: the custom domain when set, else the run.app URL. Put it in hosted_app_url once the domain serves."
}

output "hosted_dns_records" {
  value       = try(google_cloud_run_domain_mapping.hosted[0].status[0].resource_records, [])
  description = "DNS records to create for hosted_domain."
}

output "hosted_artifact_bucket" {
  value       = try(google_storage_bucket.hosted_artifacts[0].name, null)
  description = "The private bucket holding the hosted app's recordings and contract bundles."
}

output "hosted_db_connection_name" {
  value       = try(google_sql_database_instance.hosted[0].connection_name, null)
  description = "Cloud SQL connection name; the database URL's socket is /cloudsql/<this>."
}
