# Billing: the Stripe webhook and buyer upload service (hotato-billing), the proof sprint
# fulfilment job (every 15 minutes) and the Hotato Cloud usage meter (hourly; per-plan
# allowances from billing/plans.py).
#
# Off by default. billing_enabled = true creates the bucket, secrets, identities, service and
# jobs; billing_live = true turns off dry run (DRY_RUN=0) and starts the two schedules. Images
# are deployed by build/deploy-billing.sh; Terraform only creates the resources with a
# placeholder image and never touches the image afterwards. Secret values are added by the
# owner (RUNBOOK: Billing); the code reads them from Secret Manager at run time, so an empty
# secret never blocks a deploy.

variable "billing_enabled" {
  type        = bool
  default     = false
  description = "Create the billing service, the sprints bucket, the billing secrets and the two billing jobs."
}

variable "billing_live" {
  type        = bool
  default     = false
  description = "DRY_RUN=0 on the billing service and jobs, and the fulfilment and meter schedules run. False: they record what they would do and change nothing."
}

variable "site_origin" {
  type        = string
  default     = "https://hotato.dev"
  description = "The only origin allowed to call the billing service and upload to the sprints bucket from a browser (the /thanks page)."
}

variable "sprint_price_id" {
  type        = string
  default     = ""
  description = "Stripe price id(s) of the proof sprint, comma-separated. Only a checkout for one of them creates a sprint order; empty creates none (fails closed)."
}

variable "hosted_app_url" {
  type        = string
  default     = ""
  description = "Base URL of the hosted team app (its operator API provisions and meters tenants). Empty: the hotato-cloud service URL when hosted_enabled (hosted.tf), else hosted orders are recorded but not provisioned."
}

variable "plan_price_ids" {
  type        = string
  default     = ""
  description = "Stripe price ids per Hotato Cloud plan, \"pro=price_a,price_b;team=price_c\". A paid subscription checkout whose price maps to no plan is not provisioned (alert plan_unknown; Stripe retries)."
}

variable "overage_price_ids" {
  type        = string
  default     = ""
  description = "Comma list of the metered overage Stripe price ids (stripe-plans.out.json overage_prices). The billing service adds them to each new Pro or Team subscription after checkout (secret stripe-billing-key)."
}

locals {
  # hosted-admin-token is shared with the hosted app (hosted.tf), so either switch creates it.
  billing            = var.billing_enabled ? 1 : 0
  billing_dry_run    = var.billing_live ? "0" : "1"
  billing_secrets    = toset(concat(var.billing_enabled ? ["stripe-webhook-secret", "stripe-restricted-key", "stripe-billing-key"] : [], var.billing_enabled || var.hosted_enabled ? ["hosted-admin-token"] : []))
  billing_hosted_url = var.hosted_app_url != "" ? var.hosted_app_url : try(google_cloud_run_v2_service.hosted[0].uri, "")
  billing_jobs_cfg   = { sprint-fulfil = { script = "sprint_fulfil.py", cron = "*/15 * * * *", timeout = 3600, cpu = "2", memory = "4Gi" }, meter = { script = "meter.py", cron = "7 * * * *", timeout = 900, cpu = "1", memory = "512Mi" } }
  billing_jobs       = var.billing_enabled ? local.billing_jobs_cfg : {}

  # State bucket objects billing may touch: its own records and the kill switch flag; the jobs
  # also write their run records, heartbeats and the shadow/live promotion state (common.run_job).
  billing_state_prefixes = {
    service = ["billing/", "flags/"]
    job     = ["billing/", "flags/", "runs/", "heartbeats/", "promotion/"]
  }
  billing_job_env = {
    sprint-fulfil = { SPRINT_IDLE_MIN = "120" }
    meter         = { HOSTED_APP_URL = local.billing_hosted_url }
  }
}

resource "google_project_service" "billing_api" {
  for_each           = var.billing_enabled ? toset(["iamcredentials.googleapis.com", "cloudscheduler.googleapis.com", "run.googleapis.com", "secretmanager.googleapis.com"]) : toset([])
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# ---- Sprints bucket: buyers' recordings and the reviewed deliverables ----------------------
# Private; the browser reaches it only through V4 signed URLs on the bucket's own host
# (<bucket>.storage.googleapis.com), which the /thanks page's CSP names.
resource "google_storage_bucket" "sprints" {
  count                       = local.billing
  name                        = "${var.project_id}-sprints"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  cors {
    origin          = [var.site_origin]
    method          = ["PUT", "POST", "OPTIONS"]
    response_header = ["content-type", "x-goog-resumable", "x-goog-content-length-range", "Location", "Range"]
    max_age_seconds = 3600
  }

  # Recordings and deliverables are kept 180 days after upload, then deleted.
  lifecycle_rule {
    condition {
      age = 180
    }
    action {
      type = "Delete"
    }
  }
}

# ---- Secrets (values added by the owner) ----------------------------------------------------
resource "google_secret_manager_secret" "billing" {
  for_each  = local.billing_secrets
  secret_id = each.value
  replication {
    auto {}
  }
  depends_on = [google_project_service.billing_api, google_project_service.hosted_api]
}

# ---- Identities: one per piece, each with only what it uses ---------------------------------
resource "google_service_account" "billing" {
  count        = local.billing
  account_id   = "hotato-billing"
  display_name = "hotato billing service (Stripe webhook, buyer uploads)"
}

resource "google_service_account" "billing_job" {
  for_each     = local.billing_jobs
  account_id   = "hotato-job-${each.key}"
  display_name = "hotato ${each.key} job"
}

resource "google_service_account" "billing_scheduler" {
  count        = local.billing
  account_id   = "hotato-billing-scheduler"
  display_name = "starts the billing jobs"
}

# State bucket: only the prefixes listed above. Listing is a bucket-level check, so the
# condition also admits the bucket itself (names only).
resource "google_storage_bucket_iam_member" "billing_state" {
  count  = local.billing
  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.billing[0].email}"
  condition {
    title      = "billing-prefixes"
    expression = join(" || ", concat(["resource.name == \"projects/_/buckets/${google_storage_bucket.state.name}\""], [for p in local.billing_state_prefixes.service : "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.state.name}/objects/${p}\")"]))
  }
}

resource "google_storage_bucket_iam_member" "billing_job_state" {
  for_each = local.billing_jobs
  bucket   = google_storage_bucket.state.name
  role     = "roles/storage.objectUser"
  member   = "serviceAccount:${google_service_account.billing_job[each.key].email}"
  condition {
    title      = "billing-job-prefixes"
    expression = join(" || ", concat(["resource.name == \"projects/_/buckets/${google_storage_bucket.state.name}\""], [for p in local.billing_state_prefixes.job : "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.state.name}/objects/${p}\")"]))
  }
}

# Sprints bucket: the service lists uploads and signs upload and download URLs (the signer
# must itself hold create and get); the fulfilment job reads uploads and writes review files.
# The meter job never touches it.
resource "google_storage_bucket_iam_member" "billing_sprints" {
  count  = local.billing
  bucket = google_storage_bucket.sprints[0].name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.billing[0].email}"
}

resource "google_storage_bucket_iam_member" "fulfil_sprints" {
  count  = local.billing
  bucket = google_storage_bucket.sprints[0].name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.billing_job["sprint-fulfil"].email}"
}

# Signed URLs without a key file: the service signs through the IAM signBlob API as itself.
resource "google_service_account_iam_member" "billing_signs_as_itself" {
  count              = local.billing
  service_account_id = google_service_account.billing[0].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.billing[0].email}"
}

resource "google_secret_manager_secret_iam_member" "billing_secrets" {
  for_each  = var.billing_enabled ? toset(["stripe-webhook-secret", "stripe-billing-key", "hosted-admin-token"]) : toset([])
  secret_id = google_secret_manager_secret.billing[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.billing[0].email}"
}

resource "google_secret_manager_secret_iam_member" "meter_secrets" {
  for_each  = var.billing_enabled ? toset(["stripe-restricted-key", "hosted-admin-token"]) : toset([])
  secret_id = google_secret_manager_secret.billing[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.billing_job["meter"].email}"
}

# ---- Service --------------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "billing" {
  count    = local.billing
  name     = "hotato-billing"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.billing[0].email
    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }
    containers {
      image = local.placeholder_image
      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }
      env {
        name  = "STATE_BUCKET"
        value = google_storage_bucket.state.name
      }
      env {
        name  = "SPRINT_BUCKET"
        value = google_storage_bucket.sprints[0].name
      }
      env {
        name  = "SITE_ORIGIN"
        value = var.site_origin
      }
      env {
        name  = "HOSTED_APP_URL"
        value = local.billing_hosted_url
      }
      env {
        name  = "SPRINT_PRICE_ID"
        value = var.sprint_price_id
      }
      env {
        name  = "PLAN_PRICE_IDS"
        value = var.plan_price_ids
      }
      env {
        name  = "OVERAGE_PRICE_IDS"
        value = var.overage_price_ids
      }
      env {
        name  = "GCP_PROJECT"
        value = var.project_id
      }
      env {
        name  = "DRY_RUN"
        value = local.billing_dry_run
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].containers[0].image, client, client_version, scaling] # scaling: the provider reads back an empty block and re-plans it forever; build/deploy-billing.sh deploys the real image
  }
  depends_on = [google_project_service.billing_api]
}

# Public: Stripe posts the webhook (signature-checked) and buyers' browsers call it from /thanks.
resource "google_cloud_run_v2_service_iam_member" "billing_public" {
  count    = local.billing
  name     = google_cloud_run_v2_service.billing[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# ---- Jobs and their schedules ---------------------------------------------------------------
resource "google_cloud_run_v2_job" "billing" {
  for_each = local.billing_jobs
  name     = "hotato-${each.key}"
  location = var.region

  template {
    template {
      service_account = google_service_account.billing_job[each.key].email
      max_retries     = 0
      timeout         = "${each.value.timeout}s"
      containers {
        image   = local.placeholder_image
        command = ["python", "jobs/${each.value.script}"]
        resources {
          limits = {
            cpu    = each.value.cpu
            memory = each.value.memory
          }
        }
        dynamic "env" {
          for_each = merge({
            STATE_BUCKET = google_storage_bucket.state.name
            GCP_PROJECT  = var.project_id
            DRY_RUN      = local.billing_dry_run
            }, each.key == "sprint-fulfil" ? { SPRINT_BUCKET = google_storage_bucket.sprints[0].name } : {},
          local.billing_job_env[each.key])
          content {
            name  = env.key
            value = env.value
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image, client, client_version] # build/deploy-billing.sh deploys the real image
  }
  depends_on = [google_project_service.billing_api]
}

# The scheduler may start these two jobs and nothing else.
resource "google_cloud_run_v2_job_iam_member" "billing_scheduler_runs" {
  for_each = local.billing_jobs
  name     = google_cloud_run_v2_job.billing[each.key].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.billing_scheduler[0].email}"
}

resource "google_cloud_scheduler_job" "billing" {
  for_each  = local.billing_jobs
  name      = "hotato-${each.key}"
  region    = var.region
  schedule  = each.value.cron
  time_zone = "Etc/UTC"
  paused    = !var.billing_live

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.billing[each.key].name}:run"
    oauth_token {
      service_account_email = google_service_account.billing_scheduler[0].email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
  depends_on = [google_cloud_run_v2_job_iam_member.billing_scheduler_runs]
}

output "billing_url" {
  value       = try(google_cloud_run_v2_service.billing[0].uri, null)
  description = "Billing service URL: the Stripe webhook endpoint is <url>/stripe/webhook; upload_host in the site's _data/checkout.json is this URL."
}

output "sprints_bucket" {
  value       = try(google_storage_bucket.sprints[0].name, null)
  description = "Bucket for sprint recordings and deliverables; the /thanks CSP names <bucket>.storage.googleapis.com."
}
