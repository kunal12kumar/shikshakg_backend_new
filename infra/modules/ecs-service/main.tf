terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = ">= 5.80, < 6.0" }
  }
}

# One reusable shape for every service: api, the four workers, beat and clamd.
#
# Terraform owns the first task definition and the service settings. CI registers new task
# definition revisions for each release and updates the service, so `task_definition` is ignored
# here (otherwise every `terraform apply` would roll the service back to the bootstrap image).

variable "name" { type = string }
variable "cluster_arn" { type = string }
variable "cluster_name" { type = string }
variable "region" { type = string }
variable "image" { type = string }
variable "command" {
  type    = list(string)
  default = null
}
variable "cpu" { type = number }
variable "memory" { type = number }
variable "execution_role_arn" { type = string }
variable "task_role_arn" {
  type    = string
  default = null
}
variable "subnet_ids" { type = list(string) }
variable "security_group_ids" { type = list(string) }
variable "environment" {
  type    = map(string)
  default = {}
}
variable "secrets" {
  type        = map(string)
  default     = {}
  description = "ENV_NAME => Secrets Manager ARN (optionally with :json-key::)"
}
variable "container_port" {
  type    = number
  default = null
}
variable "target_group_arn" {
  type    = string
  default = null
}
variable "health_check_command" {
  type    = list(string)
  default = null
}
variable "health_check_start_period" {
  type    = number
  default = 30
}
variable "service_registry_arn" {
  type    = string
  default = null
}
variable "deploy" {
  type        = bool
  default     = true
  description = "false = create the service with zero tasks (before the first image exists)"
}
variable "min_count" { type = number }
variable "max_count" { type = number }
variable "autoscale_cpu_target" {
  type        = number
  default     = null
  description = "Target tracking on average CPU %, null = no CPU policy"
}
variable "autoscale_queue" {
  type        = string
  default     = null
  description = "Celery queue name; scales on backlog per running task"
}
variable "autoscale_backlog_per_task" {
  type    = number
  default = 50
}
variable "deployment_min_healthy_percent" {
  type    = number
  default = 100
}
variable "deployment_max_percent" {
  type    = number
  default = 150
}
variable "stop_timeout" {
  type    = number
  default = 30
}
variable "log_retention_days" {
  type    = number
  default = 30
}
variable "enable_execute_command" {
  type    = bool
  default = false
}
variable "grace_period_seconds" {
  type    = number
  default = 60
}
variable "read_only_root_filesystem" {
  type    = bool
  default = true
}
variable "capacity_provider" {
  type        = string
  default     = "FARGATE"
  description = "FARGATE (on demand) or FARGATE_SPOT (about 70 % cheaper, can be interrupted with 2 minutes notice)"
  validation {
    condition     = contains(["FARGATE", "FARGATE_SPOT"], var.capacity_provider)
    error_message = "capacity_provider must be FARGATE or FARGATE_SPOT."
  }
}
variable "assign_public_ip" {
  type    = bool
  default = false
}
variable "mount_tmp" {
  type        = bool
  default     = true
  description = "Mount an ephemeral volume at /tmp. Fargate creates it root-owned, so only containers that run as root, or never write to /tmp, can use it. Services that write scratch files set this false and keep a writable root filesystem."
}
variable "run_user" {
  type    = string
  default = null
}

locals {
  effective_min = var.deploy ? var.min_count : 0
  autoscaled    = var.autoscale_cpu_target != null || var.autoscale_queue != null
}

resource "aws_cloudwatch_log_group" "this" {
  name              = "/shikshag/${var.name}"
  retention_in_days = var.log_retention_days
}

resource "aws_ecs_task_definition" "this" {
  family                   = var.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.cpu
  memory                   = var.memory
  execution_role_arn       = var.execution_role_arn
  task_role_arn            = var.task_role_arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  # Ephemeral scratch space; the root filesystem is read-only.
  dynamic "volume" {
    for_each = var.mount_tmp ? [1] : []
    content {
      name = "tmp"
    }
  }

  container_definitions = jsonencode([
    merge(
      {
        name                   = var.name
        image                  = var.image
        essential              = true
        command                = var.command
        user                   = var.run_user
        readonlyRootFilesystem = var.read_only_root_filesystem
        stopTimeout            = var.stop_timeout
        linuxParameters        = { initProcessEnabled = true }
        mountPoints            = var.mount_tmp ? [{ sourceVolume = "tmp", containerPath = "/tmp", readOnly = false }] : []
        environment            = [for k, v in var.environment : { name = k, value = v }]
        secrets                = [for k, v in var.secrets : { name = k, valueFrom = v }]
        logConfiguration = {
          logDriver = "awslogs"
          options = {
            awslogs-group         = aws_cloudwatch_log_group.this.name
            awslogs-region        = var.region
            awslogs-stream-prefix = "ecs"
          }
        }
      },
      var.container_port == null ? {} : {
        portMappings = [{ containerPort = var.container_port, protocol = "tcp" }]
      },
      var.health_check_command == null ? {} : {
        healthCheck = {
          command     = var.health_check_command
          interval    = 30
          timeout     = 10
          retries     = 3
          startPeriod = var.health_check_start_period
        }
      },
    )
  ])
}

resource "aws_ecs_service" "this" {
  name            = var.name
  cluster         = var.cluster_arn
  task_definition = aws_ecs_task_definition.this.arn
  desired_count   = local.effective_min

  capacity_provider_strategy {
    capacity_provider = var.capacity_provider
    weight            = 1
  }

  deployment_minimum_healthy_percent = var.deployment_min_healthy_percent
  deployment_maximum_percent         = var.deployment_max_percent
  enable_execute_command             = var.enable_execute_command
  health_check_grace_period_seconds  = var.target_group_arn == null ? null : var.grace_period_seconds
  propagate_tags                     = "SERVICE"

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.subnet_ids
    security_groups  = var.security_group_ids
    assign_public_ip = var.assign_public_ip
  }

  dynamic "load_balancer" {
    for_each = var.target_group_arn == null ? [] : [1]
    content {
      target_group_arn = var.target_group_arn
      container_name   = var.name
      container_port   = var.container_port
    }
  }

  dynamic "service_registries" {
    for_each = var.service_registry_arn == null ? [] : [1]
    content {
      registry_arn = var.service_registry_arn
    }
  }

  lifecycle {
    ignore_changes = [task_definition, desired_count]
  }
}

resource "aws_appautoscaling_target" "this" {
  count              = local.autoscaled ? 1 : 0
  service_namespace  = "ecs"
  scalable_dimension = "ecs:service:DesiredCount"
  resource_id        = "service/${var.cluster_name}/${aws_ecs_service.this.name}"
  min_capacity       = local.effective_min
  max_capacity       = var.deploy ? var.max_count : 0
}

resource "aws_appautoscaling_policy" "cpu" {
  count              = var.autoscale_cpu_target == null ? 0 : 1
  name               = "${var.name}-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.this[0].service_namespace
  scalable_dimension = aws_appautoscaling_target.this[0].scalable_dimension
  resource_id        = aws_appautoscaling_target.this[0].resource_id

  target_tracking_scaling_policy_configuration {
    target_value       = var.autoscale_cpu_target
    scale_out_cooldown = 60
    scale_in_cooldown  = 600
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}

# Backlog per running task = queue depth / running tasks (published by the app, see plan C5).
resource "aws_appautoscaling_policy" "queue" {
  count              = var.autoscale_queue == null ? 0 : 1
  name               = "${var.name}-backlog"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.this[0].service_namespace
  scalable_dimension = aws_appautoscaling_target.this[0].scalable_dimension
  resource_id        = aws_appautoscaling_target.this[0].resource_id

  target_tracking_scaling_policy_configuration {
    target_value       = var.autoscale_backlog_per_task
    scale_out_cooldown = 60
    scale_in_cooldown  = 300

    customized_metric_specification {
      metrics {
        id          = "backlog"
        label       = "Backlog per task"
        expression  = "depth / FILL(running, 1)"
        return_data = true
      }
      metrics {
        id = "depth"
        metric_stat {
          stat = "Average"
          metric {
            namespace   = "Shikshag"
            metric_name = "QueueDepth"
            dimensions {
              name  = "Queue"
              value = var.autoscale_queue
            }
          }
        }
        return_data = false
      }
      metrics {
        id = "running"
        metric_stat {
          stat = "Average"
          metric {
            namespace   = "ECS/ContainerInsights"
            metric_name = "RunningTaskCount"
            dimensions {
              name  = "ClusterName"
              value = var.cluster_name
            }
            dimensions {
              name  = "ServiceName"
              value = aws_ecs_service.this.name
            }
          }
        }
        return_data = false
      }
    }
  }
}

output "service_name" { value = aws_ecs_service.this.name }
output "log_group_name" { value = aws_cloudwatch_log_group.this.name }
output "task_definition_arn" { value = aws_ecs_task_definition.this.arn }
