terraform {
  required_providers {
    aws    = { source = "hashicorp/aws", version = ">= 5.80, < 6.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }
}

variable "name" { type = string }
variable "subnet_ids" { type = list(string) }
variable "security_group_id" { type = string }
variable "node_type" { type = string }
variable "node_count" {
  type        = number
  description = "1 = primary only (staging); 2 = primary + replica with Multi-AZ failover"
}
variable "engine" {
  type    = string
  default = "valkey"
  validation {
    condition     = contains(["valkey", "redis"], var.engine)
    error_message = "engine must be valkey or redis."
  }
}
variable "engine_version" {
  type    = string
  default = "8.0"
}
variable "snapshot_retention_days" {
  type    = number
  default = 0
}
variable "maintenance_window" {
  type    = string
  default = "sun:22:00-sun:23:00" # 03:30-04:30 IST
}

locals {
  family = var.engine == "valkey" ? "valkey8" : "redis7"
  ha     = var.node_count > 1
}

# Alphanumeric only so it can sit inside a URL without escaping.
resource "random_password" "auth" {
  length  = 40
  special = false
}

resource "aws_elasticache_subnet_group" "this" {
  name       = var.name
  subnet_ids = var.subnet_ids
}

resource "aws_elasticache_parameter_group" "this" {
  name   = "${var.name}-${local.family}"
  family = local.family

  # The Celery broker lists and the session-revocation keys must never be evicted.
  parameter {
    name  = "maxmemory-policy"
    value = "noeviction"
  }

}

resource "aws_elasticache_replication_group" "this" {
  replication_group_id = var.name
  description          = "${var.name} cache, rate limits and Celery broker"
  engine               = var.engine
  engine_version       = var.engine_version
  node_type            = var.node_type
  port                 = 6379

  num_cache_clusters         = var.node_count
  automatic_failover_enabled = local.ha
  multi_az_enabled           = local.ha

  subnet_group_name    = aws_elasticache_subnet_group.this.name
  security_group_ids   = [var.security_group_id]
  parameter_group_name = aws_elasticache_parameter_group.this.name

  at_rest_encryption_enabled = true
  transit_encryption_enabled = true
  auth_token                 = random_password.auth.result
  auth_token_update_strategy = "ROTATE"

  snapshot_retention_limit   = var.snapshot_retention_days
  maintenance_window         = var.maintenance_window
  auto_minor_version_upgrade = true
  apply_immediately          = false
}

output "redis_url" {
  value     = "rediss://:${random_password.auth.result}@${aws_elasticache_replication_group.this.primary_endpoint_address}:6379/0"
  sensitive = true
}
output "replication_group_id" { value = aws_elasticache_replication_group.this.id }
output "primary_endpoint" { value = aws_elasticache_replication_group.this.primary_endpoint_address }
