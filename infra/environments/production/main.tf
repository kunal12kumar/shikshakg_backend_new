terraform {
  required_version = ">= 1.9"
  required_providers {
    aws    = { source = "hashicorp/aws", version = ">= 5.80, < 6.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }

  # Account 110796371195 (shared with another project). Created by infra/bootstrap.
  backend "s3" {
    bucket         = "shikshag-tfstate-110796371195"
    key            = "production/terraform.tfstate"
    region         = "ap-south-1"
    dynamodb_table = "shikshag-tfstate-lock"
    encrypt        = true
  }
}

provider "aws" {
  region = "ap-south-1"
  # The account also hosts another project: refuse to run anywhere else by accident.
  allowed_account_ids = ["110796371195"]
  default_tags {
    tags = { Project = "shikshag", Environment = "production", ManagedBy = "terraform" }
  }
}

module "platform" {
  source = "../../modules/platform"

  environment = "production"
  # The ENV the app runs as. "staging" until launch (test payment keys allowed, API docs on),
  # then "production" (live Razorpay keys required, docs off). See infra/README.md.
  app_env = var.app_env

  vpc_cidr = "10.20.0.0/16"
  # No NAT gateway: tasks sit in subnets that route to the internet gateway and get a public IP,
  # but accept nothing from the internet except the load balancer (security groups). RDS and
  # Redis stay in subnets with no internet route at all. Saves about USD 45 a month; set 1 or 2
  # to move tasks behind NAT again.
  nat_gateway_count  = 0
  container_insights = false

  api_domain              = var.api_domain
  certificate_validated   = var.certificate_validated
  frontend_url            = var.frontend_url
  cors_origins            = var.cors_origins
  google_client_ids       = var.google_client_ids
  notification_from_email = var.notification_from_email

  image_tag              = var.image_tag
  deploy_services        = var.deploy_services
  enable_execute_command = true

  # ── LOW-TRAFFIC SIZING ──────────────────────────────────────────────────────────────────────
  # Sized for a few hundred students, not for exam-day load. The growth steps back to the full
  # design (see docs/AWS_DEPLOYMENT_PLAN.md section 27 and infra/README.md) are all changes to
  # the values below.
  api = { cpu = 512, memory = 2048, min = 2, max = 6, cpu_target = 60 }

  # One worker service for all four queues (the way docker-compose runs them), on Spot: if AWS
  # reclaims it, queued work waits a minute or two and resumes (tasks are acked late and
  # idempotent, the outbox keeps the events). Split into per-queue services when slow AI or OCR
  # jobs start delaying email and payments.
  workers = {
    all = { queue = "critical,default,ai,ingest", concurrency = 2, cpu = 1024, memory = 3072, min = 1, max = 1, spot = true }
  }

  clamav = { cpu = 512, memory = 2048, count = 1, spot = true }

  # Multi-AZ: a synchronous standby in the other AZ; an AZ failure or maintenance fails over in
  # about 1 to 2 minutes with no data loss. Switched on 2026-10-07 for production traffic.
  rds = {
    instance_class        = "db.t4g.small"
    multi_az              = true
    allocated_storage_gb  = 30
    max_storage_gb        = 100
    backup_retention_days = 7
    deletion_protection   = true
    skip_final_snapshot   = false
    performance_insights  = false # not offered on the small burstable classes
    apply_immediately     = true  # for the Multi-AZ change; may go back to false afterwards
    connection_alarm      = 150   # about 70 % of max_connections on 2 GiB
  }

  redis = { node_type = "cache.t4g.micro", node_count = 1 }

  razorpay_enabled = var.razorpay_enabled
  razorpay_key_id  = var.razorpay_key_id
  push_enabled     = var.push_enabled

  alert_emails         = var.alert_emails
  monthly_budget_usd   = var.monthly_budget_usd
  log_retention_days   = 30
  secret_recovery_days = 30

  github_repo                 = var.github_repo
  github_oidc_subjects        = ["environment:production"]
  create_github_oidc_provider = var.create_github_oidc_provider
  force_destroy_storage       = false
}

output "platform" {
  value     = module.platform
  sensitive = false
}
