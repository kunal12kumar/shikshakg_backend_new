terraform {
  required_providers {
    aws    = { source = "hashicorp/aws", version = ">= 5.80, < 6.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }
}

variable "name" { type = string }
variable "subnet_ids" { type = list(string) }
variable "security_group_id" { type = string }
variable "instance_class" { type = string }
variable "multi_az" { type = bool }
variable "allocated_storage_gb" { type = number }
variable "max_allocated_storage_gb" { type = number }
variable "iops" {
  type        = number
  default     = null
  description = "Provisioned IOPS for gp3 (null = baseline). gp3 baseline applies below 400 GB."
}
variable "backup_retention_days" { type = number }
variable "deletion_protection" { type = bool }
variable "skip_final_snapshot" { type = bool }
variable "apply_immediately" {
  type        = bool
  default     = false
  description = "true applies instance changes now instead of in the maintenance window"
}
variable "performance_insights" {
  type    = bool
  default = true
}
variable "engine_version" {
  type    = string
  default = "17"
}
variable "database_name" {
  type    = string
  default = "shikshag"
}
variable "maintenance_window" {
  type    = string
  default = "sun:21:30-sun:22:30" # 03:00-04:00 IST
}
variable "backup_window" {
  type    = string
  default = "20:00-21:00" # 01:30-02:30 IST
}

resource "random_password" "master" {
  length  = 40
  special = false
}

resource "random_password" "app" {
  length  = 40
  special = false
}

resource "random_password" "migrator" {
  length  = 40
  special = false
}

resource "aws_db_subnet_group" "this" {
  name       = var.name
  subnet_ids = var.subnet_ids
}

resource "aws_db_parameter_group" "this" {
  name_prefix = "${var.name}-pg17-"
  family      = "postgres17"

  parameter {
    name         = "shared_preload_libraries"
    value        = "pg_stat_statements"
    apply_method = "pending-reboot"
  }
  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }
  parameter {
    name  = "log_min_duration_statement"
    value = "250"
  }
  parameter {
    name  = "log_lock_waits"
    value = "1"
  }
  parameter {
    name  = "deadlock_timeout"
    value = "1000"
  }
  parameter {
    name  = "track_io_timing"
    value = "1"
  }
  parameter {
    name  = "pg_stat_statements.track"
    value = "all"
  }

  lifecycle { create_before_destroy = true }
}

resource "aws_iam_role" "monitoring" {
  name = "${var.name}-rds-monitoring"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "monitoring.rds.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "monitoring" {
  role       = aws_iam_role.monitoring.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonRDSEnhancedMonitoringRole"
}

resource "aws_db_instance" "this" {
  identifier     = var.name
  engine         = "postgres"
  engine_version = var.engine_version
  instance_class = var.instance_class

  db_name  = var.database_name
  username = "shikshag_master"
  password = random_password.master.result
  port     = 5432

  multi_az               = var.multi_az
  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = [var.security_group_id]
  publicly_accessible    = false
  parameter_group_name   = aws_db_parameter_group.this.name

  storage_type          = "gp3"
  allocated_storage     = var.allocated_storage_gb
  max_allocated_storage = var.max_allocated_storage_gb
  iops                  = var.iops
  storage_encrypted     = true

  backup_retention_period   = var.backup_retention_days
  backup_window             = var.backup_window
  maintenance_window        = var.maintenance_window
  copy_tags_to_snapshot     = true
  delete_automated_backups  = false
  deletion_protection       = var.deletion_protection
  skip_final_snapshot       = var.skip_final_snapshot
  final_snapshot_identifier = var.skip_final_snapshot ? null : "${var.name}-final"

  auto_minor_version_upgrade            = true
  performance_insights_enabled          = var.performance_insights
  performance_insights_retention_period = var.performance_insights ? 7 : null
  monitoring_interval                   = 60
  monitoring_role_arn                   = aws_iam_role.monitoring.arn
  enabled_cloudwatch_logs_exports       = ["postgresql", "upgrade"]

  apply_immediately = var.apply_immediately
}

locals {
  host = aws_db_instance.this.address
}

# SQLAlchemy URLs for the two application roles (created by infra/scripts/db_bootstrap.sql).
output "app_database_url" {
  value     = "postgresql+psycopg://shikshag_app:${random_password.app.result}@${local.host}:5432/${var.database_name}?sslmode=require"
  sensitive = true
}
output "migrator_database_url" {
  value     = "postgresql+psycopg://shikshag_migrator:${random_password.migrator.result}@${local.host}:5432/${var.database_name}?sslmode=require"
  sensitive = true
}
output "master_password" {
  value     = random_password.master.result
  sensitive = true
}
output "app_password" {
  value     = random_password.app.result
  sensitive = true
}
output "migrator_password" {
  value     = random_password.migrator.result
  sensitive = true
}
output "host" { value = local.host }
output "identifier" { value = aws_db_instance.this.identifier }
output "database_name" { value = var.database_name }
