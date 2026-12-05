variable "project_id" {
  type        = string
  default     = "hotato-autopilot"
  description = "Dedicated Google Cloud project. Created, with its budgets and base APIs, by the owner's one-time setup script."
}

variable "region" {
  type    = string
  default = "us-central1"
}

variable "phase" {
  type        = string
  default     = "sprint"
  description = "sprint = the sprint spend limits apply; monthly = the steady monthly limits apply. The budgets themselves are made by the owner's one-time setup script."
  validation {
    condition     = contains(["sprint", "monthly"], var.phase)
    error_message = "phase must be sprint or monthly."
  }
}

# Spend limits in USD, mirrored from the budgets one-time.sh creates. Jobs enforce them with a ledger.
variable "sprint_budget_usd" {
  type = object({ total = number, agents = number, simulated_calls = number, evaluation = number, infrastructure = number })
  default = {
    total           = 2000
    agents          = 1400
    simulated_calls = 300
    evaluation      = 200
    infrastructure  = 100
  }
}

variable "monthly_budget_usd" {
  type = object({ total = number, agents = number, simulated_calls = number, infrastructure = number, buffer = number })
  default = {
    total           = 500
    agents          = 300
    simulated_calls = 100
    infrastructure  = 50
    buffer          = 50
  }
}

variable "github_repo" {
  type        = string
  description = "owner/name of the hotato repo."
}

variable "github_repo_id" {
  type        = string
  default     = "1290364502"
  description = "Numeric id of the github_repo repository (gh api repos/OWNER/NAME --jq .id). The GitHub token conditions match it, not the name."
  validation {
    condition     = can(regex("^[0-9]+$", var.github_repo_id))
    error_message = "github_repo_id must be the numeric repository id."
  }
}

variable "github_deployer_workflows" {
  type        = list(string)
  default     = []
  description = "Workflow files (for example .github/workflows/x.yml) that may act as hotato-github-deployer, on main only. Empty: none may."
  validation {
    condition     = alltrue([for w in var.github_deployer_workflows : can(regex("^\\.github/workflows/[A-Za-z0-9._-]+\\.ya?ml$", w))])
    error_message = "Each entry is a workflow file path under .github/workflows/."
  }
}

variable "alert_email" {
  type        = string
  description = "Email for the alerts the owner must act on: site or monitor down, budget kill-switch error, Atlas publish failed. Every other alert goes to the lane Pub/Sub channel (monitoring.tf)."
}

variable "lane_alert_readers" {
  type        = list(string)
  default     = []
  description = "IAM members (serviceAccount:...) allowed to pull the lane-alert subscription hotato-lane-alerts-fleet. Set in hotato.tfvars."
}

variable "monitor_public" {
  type        = bool
  default     = false
  description = "Allow unauthenticated access to the hosted monitoring service."
}


variable "enable_secrets" {
  type        = bool
  default     = false
  description = "Wire Secret Manager values into jobs. Set true only after every secret has a version."
}

variable "site_url" {
  type    = string
  default = "https://hotato.dev"
}

variable "atlas_site_repo" {
  type        = string
  default     = ""
  description = "owner/name of the private hotato.dev site repository the Atlas pages deploy with. Empty: the Atlas jobs keep the store current and publish nothing."
}

variable "atlas_collector_repo" {
  type        = string
  default     = ""
  description = "owner/name of the private Atlas collector repository atlas-wheel builds new versions from. Empty: no automatic collector releases."
}

variable "atlas_publish_live" {
  type        = bool
  default     = true
  description = "The hourly Atlas job deploys hotato.dev/atlas (DRY_RUN=0). false keeps it in shadow: it renders and checks, and deploys nothing."
}

variable "insights_enabled" {
  type        = bool
  default     = true
  description = "The insights jobs (jobs/insights.py) score Atlas changes daily and may publish one note a week. false makes both exit at once; notes already published stay on the site."
}

variable "growth_enabled" {
  type        = bool
  default     = true
  description = "The growth engine jobs (jobs/growth_sense.py, jobs/growth_aeo.py). false makes them exit at once; stored data stays. Their schedules are created paused."
}

variable "growth_gsc_site" {
  type        = string
  default     = "sc-domain:hotato.dev"
  description = "Search Console property growth-sense-daily reads (a Domain property; use https://hotato.dev/ for a URL-prefix property)."
}

variable "growth_cloudflare_zone_id" {
  type        = string
  default     = ""
  description = "Cloudflare zone id of the site for the analytics pull. Empty: looked up by name, which needs Zone: Read on the cloudflare-analytics-token."
}

variable "growth_aeo_providers" {
  type        = string
  default     = "vertex-gemini"
  description = "Comma-separated answer-engine providers growth-aeo-weekly asks (jobs/growth_aeo.py PROVIDERS). Key-based ones run only once their secret has a version."
}
