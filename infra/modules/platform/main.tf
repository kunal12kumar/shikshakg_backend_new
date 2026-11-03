terraform {
  required_providers {
    aws    = { source = "hashicorp/aws", version = ">= 5.80, < 6.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }
}

# The whole stack for one environment. staging and production call this module with different
# sizes, so they cannot drift apart structurally.

data "aws_caller_identity" "current" {}

locals {
  name       = "shikshag-${var.environment}"
  aws_prefix = "shikshag/${var.environment}"
  celery_app = "app.workers.celery_app:celery_app"
}

# ───────────────────────── network, security, registry, storage ─────────────────────────
module "network" {
  source            = "../network"
  name              = local.name
  cidr              = var.vpc_cidr
  azs               = var.azs
  nat_gateway_count = var.nat_gateway_count
}

module "security" {
  source = "../security"
  name   = local.name
  vpc_id = module.network.vpc_id
}

module "ecr" {
  source = "../ecr"
  name   = "shikshag/backend-${var.environment}"
}

module "storage" {
  source        = "../storage"
  bucket_name   = "${local.name}-uploads-${data.aws_caller_identity.current.account_id}"
  force_destroy = var.force_destroy_storage
  cors_origins  = var.cors_origins
}

# ───────────────────────── data stores ─────────────────────────
module "rds" {
  source                   = "../rds"
  name                     = local.name
  subnet_ids               = module.network.data_subnet_ids
  security_group_id        = module.security.rds_sg_id
  instance_class           = var.rds.instance_class
  multi_az                 = var.rds.multi_az
  allocated_storage_gb     = var.rds.allocated_storage_gb
  max_allocated_storage_gb = var.rds.max_storage_gb
  iops                     = var.rds.iops
  performance_insights     = var.rds.performance_insights
  apply_immediately        = var.rds.apply_immediately
  backup_retention_days    = var.rds.backup_retention_days
  deletion_protection      = var.rds.deletion_protection
  skip_final_snapshot      = var.rds.skip_final_snapshot
}

module "redis" {
  source                  = "../redis"
  name                    = local.name
  subnet_ids              = module.network.data_subnet_ids
  security_group_id       = module.security.redis_sg_id
  node_type               = var.redis.node_type
  node_count              = var.redis.node_count
  engine                  = var.redis.engine
  snapshot_retention_days = var.redis.snapshot_retention_days
}

# ───────────────────────── secrets ─────────────────────────
resource "random_password" "jwt" {
  length  = 64
  special = false
}

resource "random_password" "metrics" {
  length  = 48
  special = false
}

locals {
  generated_secrets = {
    DATABASE_URL          = module.rds.app_database_url
    DATABASE_URL_MIGRATOR = module.rds.migrator_database_url
    REDIS_URL             = module.redis.redis_url
    JWT_SECRET_KEY        = random_password.jwt.result
    METRICS_TOKEN         = random_password.metrics.result
    DB_MASTER_PASSWORD    = module.rds.master_password
    DB_APP_PASSWORD       = module.rds.app_password
    DB_MIGRATOR_PASSWORD  = module.rds.migrator_password
  }
  generated_secret_names = [
    "DATABASE_URL", "DATABASE_URL_MIGRATOR", "REDIS_URL", "JWT_SECRET_KEY", "METRICS_TOKEN",
    "DB_MASTER_PASSWORD", "DB_APP_PASSWORD", "DB_MIGRATOR_PASSWORD",
  ]
  # Values the owner enters out of band (never in Terraform state or git).
  external_secret_names = concat(
    ["RESEND_API_KEY"],
    var.razorpay_enabled ? ["RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET"] : [],
    var.push_enabled ? ["FCM_SERVICE_ACCOUNT_JSON"] : [],
  )
}

resource "aws_secretsmanager_secret" "generated" {
  for_each                = toset(local.generated_secret_names)
  name                    = "${local.aws_prefix}/${each.key}"
  recovery_window_in_days = var.secret_recovery_days
}

resource "aws_secretsmanager_secret_version" "generated" {
  for_each      = toset(local.generated_secret_names)
  secret_id     = aws_secretsmanager_secret.generated[each.key].id
  secret_string = local.generated_secrets[each.key]
}

resource "aws_secretsmanager_secret" "external" {
  for_each                = toset(local.external_secret_names)
  name                    = "${local.aws_prefix}/${each.key}"
  recovery_window_in_days = var.secret_recovery_days
}

# A placeholder so the secret has a version; the owner overwrites it with `aws secretsmanager
# put-secret-value`. Terraform then never touches the value again.
resource "aws_secretsmanager_secret_version" "external" {
  for_each      = toset(local.external_secret_names)
  secret_id     = aws_secretsmanager_secret.external[each.key].id
  secret_string = "SET-ME"
  lifecycle { ignore_changes = [secret_string] }
}

locals {
  secret_arn = merge(
    { for k, s in aws_secretsmanager_secret.generated : k => s.arn },
    { for k, s in aws_secretsmanager_secret.external : k => s.arn },
  )

  # Secrets injected into every app process.
  common_secrets = merge(
    {
      DATABASE_URL   = local.secret_arn["DATABASE_URL"]
      REDIS_URL      = local.secret_arn["REDIS_URL"]
      JWT_SECRET_KEY = local.secret_arn["JWT_SECRET_KEY"]
      METRICS_TOKEN  = local.secret_arn["METRICS_TOKEN"]
      RESEND_API_KEY = local.secret_arn["RESEND_API_KEY"]
    },
    var.razorpay_enabled ? {
      RAZORPAY_KEY_SECRET     = local.secret_arn["RAZORPAY_KEY_SECRET"]
      RAZORPAY_WEBHOOK_SECRET = local.secret_arn["RAZORPAY_WEBHOOK_SECRET"]
    } : {},
    var.push_enabled ? { FCM_SERVICE_ACCOUNT_JSON = local.secret_arn["FCM_SERVICE_ACCOUNT_JSON"] } : {},
  )
}

# ───────────────────────── certificate, load balancer ─────────────────────────
module "edge" {
  source              = "../edge"
  domain_name         = var.api_domain
  wait_for_validation = var.certificate_validated
}

module "alb" {
  source              = "../alb"
  name                = local.name
  vpc_id              = module.network.vpc_id
  subnet_ids          = module.network.public_subnet_ids
  security_group_id   = module.security.alb_sg_id
  certificate_arn     = var.certificate_validated ? module.edge.certificate_arn : ""
  deletion_protection = var.environment == "production"
}

# ───────────────────────── cluster, roles ─────────────────────────
module "cluster" {
  source             = "../ecs-cluster"
  name               = local.name
  vpc_id             = module.network.vpc_id
  namespace          = "${local.name}.local"
  container_insights = var.container_insights
}

module "iam" {
  source                        = "../iam"
  name                          = local.name
  secret_arns                   = values(local.secret_arn)
  uploads_bucket_arn            = module.storage.bucket_arn
  ecr_repository_arn            = module.ecr.repository_arn
  cluster_arn                   = module.cluster.cluster_arn
  github_repo                   = var.github_repo
  github_branch_or_env_subjects = var.github_oidc_subjects
  create_github_oidc_provider   = var.create_github_oidc_provider
}

resource "aws_service_discovery_service" "clamav" {
  name = "clamav"
  dns_config {
    namespace_id   = module.cluster.namespace_id
    routing_policy = "MULTIVALUE"
    dns_records {
      type = "A"
      ttl  = 10
    }
  }
  health_check_custom_config { failure_threshold = 1 }
}

# ───────────────────────── application configuration ─────────────────────────
locals {
  image = "${module.ecr.repository_url}:${var.image_tag}"

  common_env = {
    ENV                = coalesce(var.app_env, var.environment)
    LOG_LEVEL          = "INFO"
    FRONTEND_URL       = var.frontend_url
    CORS_ORIGINS       = join(",", var.cors_origins)
    GOOGLE_CLIENT_ID   = join(",", var.google_client_ids)
    TRUSTED_PROXY_HOPS = "1" # one proxy: the ALB (Cloudflare record for the API is DNS-only)
    METRICS_ENABLED    = "true"
    # Queue depth, outbox lag and the beat heartbeat go to CloudWatch (namespace Shikshag).
    CLOUDWATCH_METRICS_ENABLED        = "true"
    AWS_REGION                        = var.region
    AWS_BEDROCK_REGION                = var.region
    EMAIL_PROVIDER                    = "resend"
    NOTIFICATION_FROM_EMAIL           = var.notification_from_email
    PUSH_PROVIDER                     = var.push_enabled ? "fcm" : "console"
    PUSH_ENABLED                      = tostring(var.push_enabled)
    CLAMAV_HOST                       = "clamav.${module.cluster.namespace_name}"
    UPLOAD_SCAN_REQUIRED              = "true"
    STORAGE_BACKEND                   = "s3"
    STORAGE_S3_BUCKET                 = module.storage.bucket_name
    API_DB_POOL_SIZE                  = tostring(var.db_pool.api_pool_size)
    API_DB_MAX_OVERFLOW               = tostring(var.db_pool.api_max_overflow)
    WORKER_DB_POOL_SIZE               = tostring(var.db_pool.worker_pool_size)
    WORKER_DB_MAX_OVERFLOW            = tostring(var.db_pool.worker_max_overflow)
    BASELINE_LIMIT_PER_IP             = tostring(var.baseline_limit_per_ip)
    OUTBOX_RELAY_BATCH_SIZE           = "500"
    CELERY_VISIBILITY_TIMEOUT_SECONDS = "900"
    RAZORPAY_KEY_ID                   = var.razorpay_enabled ? var.razorpay_key_id : ""
  }

  python_healthcheck = [
    "CMD", "python", "-c",
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2)",
  ]
}

module "api" {
  source = "../ecs-service"

  name                   = "${local.name}-api"
  cluster_arn            = module.cluster.cluster_arn
  cluster_name           = module.cluster.cluster_name
  region                 = var.region
  image                  = local.image
  cpu                    = var.api.cpu
  memory                 = var.api.memory
  execution_role_arn     = module.iam.execution_role_arn
  task_role_arn          = module.iam.api_task_role_arn
  subnet_ids             = module.network.app_subnet_ids
  security_group_ids     = [module.security.api_sg_id]
  container_port         = 8000
  target_group_arn       = module.alb.target_group_arn
  health_check_command   = local.python_healthcheck
  deploy                 = var.deploy_services
  min_count              = var.api.min
  max_count              = var.api.max
  autoscale_cpu_target   = var.api.cpu_target
  capacity_provider      = var.api_spot ? "FARGATE_SPOT" : "FARGATE"
  assign_public_ip       = module.network.uses_public_ips
  stop_timeout           = 30
  log_retention_days     = var.log_retention_days
  enable_execute_command = var.enable_execute_command

  command = [
    "uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000",
    "--no-access-log", "--timeout-keep-alive", "75", "--timeout-graceful-shutdown", "25",
    "--limit-concurrency", "200",
  ]
  environment = merge(local.common_env, { PROCESS_ROLE = "api" })
  secrets     = local.common_secrets
}

module "worker" {
  source   = "../ecs-service"
  for_each = var.workers

  name                       = "${local.name}-worker-${each.key}"
  cluster_arn                = module.cluster.cluster_arn
  cluster_name               = module.cluster.cluster_name
  region                     = var.region
  image                      = local.image
  cpu                        = each.value.cpu
  memory                     = each.value.memory
  execution_role_arn         = module.iam.execution_role_arn
  task_role_arn              = module.iam.worker_task_role_arn
  subnet_ids                 = module.network.app_subnet_ids
  security_group_ids         = [module.security.worker_sg_id]
  deploy                     = var.deploy_services
  min_count                  = each.value.min
  max_count                  = each.value.max
  autoscale_queue            = each.value.autoscale_queue
  capacity_provider          = each.value.spot ? "FARGATE_SPOT" : "FARGATE"
  assign_public_ip           = module.network.uses_public_ips
  autoscale_backlog_per_task = each.value.backlog_per_task
  # One task: the new one must start before the old one stops, so the maximum must allow two.
  deployment_max_percent    = 200
  stop_timeout              = 120
  log_retention_days        = var.log_retention_days
  enable_execute_command    = var.enable_execute_command
  health_check_start_period = 60
  # Celery writes scratch files; see the ecs-service variable.
  mount_tmp                 = false
  read_only_root_filesystem = false

  command = [
    "celery", "-A", local.celery_app, "worker", "-Q", each.value.queue,
    "--concurrency", tostring(each.value.concurrency), "--loglevel", "INFO",
  ]
  health_check_command = [
    "CMD-SHELL",
    "celery -A ${local.celery_app} inspect ping -d celery@$HOSTNAME --timeout 5 > /dev/null",
  ]
  environment = merge(local.common_env, { PROCESS_ROLE = "worker" })
  secrets     = local.common_secrets
}

# Exactly one scheduler. A deploy stops the old task before starting the new one.
module "beat" {
  source = "../ecs-service"

  name                           = "${local.name}-beat"
  cluster_arn                    = module.cluster.cluster_arn
  cluster_name                   = module.cluster.cluster_name
  region                         = var.region
  image                          = local.image
  cpu                            = 256
  memory                         = 512
  execution_role_arn             = module.iam.execution_role_arn
  task_role_arn                  = module.iam.worker_task_role_arn
  subnet_ids                     = module.network.app_subnet_ids
  security_group_ids             = [module.security.worker_sg_id]
  deploy                         = var.deploy_services
  min_count                      = 1
  max_count                      = 1
  deployment_min_healthy_percent = 0
  deployment_max_percent         = 100
  assign_public_ip               = module.network.uses_public_ips
  stop_timeout                   = 30
  mount_tmp                      = false
  read_only_root_filesystem      = false
  log_retention_days             = var.log_retention_days
  enable_execute_command         = var.enable_execute_command

  command = [
    "celery", "-A", local.celery_app, "beat", "--loglevel", "INFO",
    "--schedule", "/tmp/celerybeat-schedule",
  ]
  environment = merge(local.common_env, { PROCESS_ROLE = "worker" })
  secrets     = local.common_secrets
}

# clamd. Needs its own writable filesystem for signature updates, so no read-only root.
module "clamav" {
  source = "../ecs-service"

  name                           = "${local.name}-clamav"
  cluster_arn                    = module.cluster.cluster_arn
  cluster_name                   = module.cluster.cluster_name
  region                         = var.region
  image                          = "clamav/clamav:1.4"
  cpu                            = var.clamav.cpu
  memory                         = var.clamav.memory
  execution_role_arn             = module.iam.execution_role_arn
  subnet_ids                     = module.network.app_subnet_ids
  security_group_ids             = [module.security.clamav_sg_id]
  container_port                 = 3310
  service_registry_arn           = aws_service_discovery_service.clamav.arn
  deploy                         = true # independent of the app image
  min_count                      = var.clamav.count
  max_count                      = var.clamav.count
  deployment_min_healthy_percent = 0
  deployment_max_percent         = 200
  read_only_root_filesystem      = false
  mount_tmp                      = false
  capacity_provider              = var.clamav.spot ? "FARGATE_SPOT" : "FARGATE"
  assign_public_ip               = module.network.uses_public_ips
  # Avoids holding two copies of the signature database in memory during a reload, which lets
  # clamd run in 2 GB. (Option read by the official image; check the clamav log on first start.)
  environment               = { CLAMD_CONF_ConcurrentDatabaseReload = "no" }
  health_check_command      = ["CMD-SHELL", "/usr/local/bin/clamdcheck.sh"]
  health_check_start_period = 300
  stop_timeout              = 30
  log_retention_days        = var.log_retention_days
  enable_execute_command    = false # no task role, which ECS Exec requires
}

# ───────────────────────── one-off task definitions ─────────────────────────
resource "aws_cloudwatch_log_group" "oneoff" {
  name              = "/shikshag/${local.name}-oneoff"
  retention_in_days = var.log_retention_days
}

# `alembic upgrade head` as the migrator role. Run by CI before every release.
resource "aws_ecs_task_definition" "migrate" {
  family                   = "${local.name}-migrate"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = module.iam.execution_role_arn
  task_role_arn            = module.iam.worker_task_role_arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  volume { name = "tmp" }
  container_definitions = jsonencode([{
    name                   = "migrate"
    image                  = local.image
    essential              = true
    command                = ["alembic", "upgrade", "head"]
    readonlyRootFilesystem = true
    mountPoints            = [{ sourceVolume = "tmp", containerPath = "/tmp", readOnly = false }]
    environment            = [for k, v in merge(local.common_env, { PROCESS_ROLE = "migrate" }) : { name = k, value = v }]
    secrets                = [for k, v in merge(local.common_secrets, { DATABASE_URL = local.secret_arn["DATABASE_URL_MIGRATOR"] }) : { name = k, valueFrom = v }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.oneoff.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "migrate"
      }
    }
  }])
  lifecycle { ignore_changes = [container_definitions] }
}

# Runs infra/scripts/db_bootstrap.sql once as the master user (README step 4). The SQL travels in
# an environment variable; the passwords come from Secrets Manager.
resource "aws_ecs_task_definition" "ops" {
  family                   = "${local.name}-ops"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = module.iam.execution_role_arn
  task_role_arn            = module.iam.worker_task_role_arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  container_definitions = jsonencode([{
    name      = "ops"
    image     = "postgres:17-alpine"
    essential = true
    command = [
      "sh", "-c",
      "printf '%s' \"$BOOTSTRAP_SQL\" | psql \"host=$PGHOST dbname=$PGDATABASE user=shikshag_master sslmode=require\" -v ON_ERROR_STOP=1",
    ]
    environment = [
      { name = "PGHOST", value = module.rds.host },
      { name = "PGDATABASE", value = module.rds.database_name },
      { name = "BOOTSTRAP_SQL", value = file("${path.module}/../../scripts/db_bootstrap.sql") },
    ]
    secrets = [
      { name = "PGPASSWORD", valueFrom = local.secret_arn["DB_MASTER_PASSWORD"] },
      { name = "APP_DB_PASSWORD", valueFrom = local.secret_arn["DB_APP_PASSWORD"] },
      { name = "MIGRATOR_DB_PASSWORD", valueFrom = local.secret_arn["DB_MIGRATOR_PASSWORD"] },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.oneoff.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "ops"
      }
    }
  }])
}

# ───────────────────────── monitoring ─────────────────────────
module "monitoring" {
  source                     = "../monitoring"
  name                       = local.name
  alert_emails               = var.alert_emails
  cluster_name               = module.cluster.cluster_name
  api_service_name           = module.api.service_name
  alb_arn_suffix             = module.alb.arn_suffix
  target_group_arn_suffix    = module.alb.target_group_arn_suffix
  rds_identifier             = module.rds.identifier
  rds_connection_alarm       = var.rds.connection_alarm
  redis_replication_group_id = module.redis.replication_group_id
  min_healthy_api_tasks      = var.environment == "production" ? 2 : 1
  monthly_budget_usd         = var.monthly_budget_usd
}
