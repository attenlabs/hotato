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
  description = "Cloud SQL machine tier of the hosted database."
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
  description = "When the daily retention purge (python -m hotato.cloud.retention) runs, UTC cron. It applies each workspace's retention policy from Security."
}
locals {
  hosted      = var.hosted_enabled ? 1 : 0
  hosted_smtp = var.hosted_smtp_user != ""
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
  }
}

resource "google_project_service" "hosted_api" {
  for_each           = var.hosted_enabled ? toset(["cloudscheduler.googleapis.com", "run.googleapis.com", "secretmanager.googleapis.com", "sqladmin.googleapis.com"]) : toset([])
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
    availability_type           = "ZONAL"
    disk_type                   = "PD_SSD"
    disk_size                   = 10
    disk_autoresize             = true
    deletion_protection_enabled = true

    backup_configuration {
      enabled                        = true
      start_time                     = "07:00"
      point_in_time_recovery_enabled = true
      transaction_log_retention_days = 7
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

    # Each app instance pools up to 15 connections (SQLAlchemy's default); the smallest tier
    # allows 25 by default, so this leaves room for hosted_max_instances = 2 and an operator.
    database_flags {
      name  = "max_connections"
      value = "50"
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
        cpu_idle          = true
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
  depends_on = [google_project_service.hosted_api, google_secret_manager_secret_iam_member.hosted_secrets, google_project_iam_member.hosted_sql_client]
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
          for_each = local.hosted_env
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
  depends_on = [google_project_service.hosted_api, google_secret_manager_secret_iam_member.hosted_secrets, google_project_iam_member.hosted_sql_client]
}

# The scheduler's own identity may start this one job and nothing else.
resource "google_service_account" "hosted_scheduler" {
  count        = local.hosted_retention
  account_id   = "hotato-cloud-scheduler"
  display_name = "starts the hotato-cloud retention purge"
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

output "hosted_db_connection_name" {
  value       = try(google_sql_database_instance.hosted[0].connection_name, null)
  description = "Cloud SQL connection name; the database URL's socket is /cloudsql/<this>."
}
