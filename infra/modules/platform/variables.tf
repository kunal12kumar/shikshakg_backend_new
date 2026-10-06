variable "environment" {
  type        = string
  description = "staging or production; becomes ENV for the app and part of every resource name"
  validation {
    condition     = contains(["staging", "production"], var.environment)
    error_message = "environment must be staging or production."
  }
}

variable "app_env" {
  type        = string
  default     = null
  description = "Value of ENV for the app. Defaults to `environment`. A single launch stack runs as staging (test payment keys allowed, API docs on) until launch, then flips to production."
}

variable "container_insights" {
  type        = bool
  default     = true
  description = "ECS Container Insights costs per task; autoscaling on queue backlog needs it"
}

variable "api_spot" {
  type    = bool
  default = false
}

variable "region" {
  type    = string
  default = "ap-south-1"
}
variable "azs" {
  type    = list(string)
  default = ["ap-south-1a", "ap-south-1b"]
}
variable "vpc_cidr" { type = string }
variable "nat_gateway_count" { type = number }

# ── DNS and cross-site settings ──
variable "api_domain" {
  type        = string
  description = "e.g. api.shikshakg.com (DNS stays at Cloudflare, DNS-only record)"
}
variable "certificate_validated" {
  type        = bool
  default     = false
  description = "Set true after the ACM validation CNAME exists at Cloudflare"
}
variable "frontend_url" {
  type        = string
  description = "https URL of the website (used in emailed links)"
}
variable "cors_origins" {
  type        = list(string)
  description = "Explicit https origins of the website and console"
}
variable "google_client_ids" {
  type    = list(string)
  default = []
}
variable "notification_from_email" { type = string }

# ── images and rollout ──
variable "image_tag" {
  type        = string
  default     = "bootstrap"
  description = "Initial tag for the first task definitions; CI registers later revisions"
}
variable "deploy_services" {
  type        = bool
  default     = false
  description = "false = services exist with zero tasks until an image has been pushed"
}
variable "enable_execute_command" {
  type    = bool
  default = false
}

# ── sizing ──
variable "api" {
  type = object({
    cpu        = number
    memory     = number
    min        = number
    max        = number
    cpu_target = number
  })
}
variable "workers" {
  description = "One ECS service per entry; key is the service suffix"
  type = map(object({
    queue            = string # one queue, or several separated by commas
    concurrency      = number
    cpu              = number
    memory           = number
    min              = number
    max              = number
    backlog_per_task = optional(number, 50)
    autoscale_queue  = optional(string) # set only when `queue` is a single queue
    spot             = optional(bool, false)
  }))
}
variable "db_pool" {
  type = object({
    api_pool_size       = number
    api_max_overflow    = number
    worker_pool_size    = number
    worker_max_overflow = number
  })
  default = {
    api_pool_size       = 5
    api_max_overflow    = 5
    worker_pool_size    = 2
    worker_max_overflow = 1
  }
}
variable "baseline_limit_per_ip" {
  type    = number
  default = 6000
}
variable "clamav" {
  type    = object({ cpu = number, memory = number, count = number, spot = optional(bool, false) })
  default = { cpu = 1024, memory = 3072, count = 1 }
}

variable "rds" {
  type = object({
    instance_class        = string
    multi_az              = bool
    allocated_storage_gb  = number
    max_storage_gb        = number
    iops                  = optional(number)
    performance_insights  = optional(bool, true)
    apply_immediately     = optional(bool, false)
    backup_retention_days = number
    deletion_protection   = bool
    skip_final_snapshot   = bool
    connection_alarm      = number
  })
}
variable "redis" {
  type = object({
    node_type               = string
    node_count              = number
    engine                  = optional(string, "valkey")
    snapshot_retention_days = optional(number, 0)
  })
}

# ── optional integrations ──
variable "razorpay_enabled" {
  type        = bool
  default     = false
  description = "true wires the three Razorpay values (production requires them)"
}
variable "razorpay_key_id" {
  type    = string
  default = ""
}
variable "push_enabled" {
  type    = bool
  default = false
}

# ── operations ──
variable "alert_emails" { type = list(string) }
variable "monthly_budget_usd" {
  type    = number
  default = 0
}
variable "log_retention_days" {
  type    = number
  default = 30
}
variable "secret_recovery_days" {
  type    = number
  default = 30
}
variable "github_repo" {
  type    = string
  default = ""
}
variable "github_oidc_subjects" {
  type    = list(string)
  default = ["ref:refs/heads/main"]
}
variable "create_github_oidc_provider" {
  type    = bool
  default = true
}
variable "force_destroy_storage" {
  type    = bool
  default = false
}
