terraform {
  required_version = ">= 1.9"
  required_providers {
    aws    = { source = "hashicorp/aws", version = ">= 5.80, < 6.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }

  # Account 110796371195. Created by infra/bootstrap.
  backend "s3" {
    bucket         = "shikshag-tfstate-110796371195"
    key            = "staging/terraform.tfstate"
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
    tags = { Project = "shikshag", Environment = "staging", ManagedBy = "terraform" }
  }
}

module "platform" {
  source = "../../modules/platform"

  environment       = "staging"
  vpc_cidr          = "10.10.0.0/16"
  nat_gateway_count = 1

  api_domain              = var.api_domain
  certificate_validated   = var.certificate_validated
  frontend_url            = var.frontend_url
  cors_origins            = var.cors_origins
  google_client_ids       = var.google_client_ids
  notification_from_email = var.notification_from_email

  image_tag              = var.image_tag
  deploy_services        = var.deploy_services
  enable_execute_command = true

  api = { cpu = 1024, memory = 2048, min = 1, max = 4, cpu_target = 50 }

  workers = {
    critical = { queue = "critical", concurrency = 2, cpu = 512, memory = 1024, min = 1, max = 2, backlog_per_task = 50 }
    default  = { queue = "default", concurrency = 4, cpu = 1024, memory = 2048, min = 1, max = 2, backlog_per_task = 200 }
    ai       = { queue = "ai", concurrency = 3, cpu = 1024, memory = 2048, min = 1, max = 1, backlog_per_task = 20 }
    ingest   = { queue = "ingest", concurrency = 2, cpu = 1024, memory = 4096, min = 1, max = 1, backlog_per_task = 5 }
  }

  clamav = { cpu = 1024, memory = 3072, count = 1 }

  rds = {
    instance_class        = "db.t4g.medium"
    multi_az              = false
    allocated_storage_gb  = 50
    max_storage_gb        = 200
    backup_retention_days = 7
    deletion_protection   = false
    skip_final_snapshot   = true
    connection_alarm      = 250 # about 70 % of max_connections on 4 GiB
  }

  redis = { node_type = "cache.t4g.small", node_count = 1 }

  razorpay_enabled = var.razorpay_enabled
  razorpay_key_id  = var.razorpay_key_id
  push_enabled     = var.push_enabled

  alert_emails         = var.alert_emails
  monthly_budget_usd   = var.monthly_budget_usd
  log_retention_days   = 14
  secret_recovery_days = 7

  github_repo                 = var.github_repo
  github_oidc_subjects        = ["ref:refs/heads/main", "environment:staging"]
  create_github_oidc_provider = var.create_github_oidc_provider
  force_destroy_storage       = true
}

output "platform" {
  value     = module.platform
  sensitive = false
}
