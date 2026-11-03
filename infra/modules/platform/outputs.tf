output "acm_validation_records" {
  description = "Add as DNS-only CNAME records in Cloudflare, then set certificate_validated = true"
  value       = module.edge.validation_records
}

output "alb_dns_name" {
  description = "Point the API hostname at this with a DNS-only CNAME in Cloudflare"
  value       = module.alb.dns_name
}

output "api_domain" { value = var.api_domain }
output "ecr_repository_url" { value = module.ecr.repository_url }
output "uploads_bucket" { value = module.storage.bucket_name }
output "cluster_name" { value = module.cluster.cluster_name }
output "github_deploy_role_arn" { value = module.iam.github_deploy_role_arn }
output "tasks_use_public_ips" { value = module.network.uses_public_ips }
output "private_subnet_ids" { value = module.network.app_subnet_ids }
output "worker_security_group_id" { value = module.security.worker_sg_id }
output "nat_public_ips" { value = module.network.nat_public_ips }
output "migrate_task_definition" { value = aws_ecs_task_definition.migrate.family }
output "ops_task_definition" { value = aws_ecs_task_definition.ops.family }
output "rds_host" { value = module.rds.host }
output "alerts_topic_arn" { value = module.monitoring.alerts_topic_arn }
output "external_secrets_to_fill" {
  description = "Secrets whose value you must set with aws secretsmanager put-secret-value"
  value       = [for k in local.external_secret_names : "${local.aws_prefix}/${k}"]
}
