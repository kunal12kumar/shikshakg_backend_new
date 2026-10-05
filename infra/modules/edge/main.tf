terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = ">= 5.80, < 6.0" }
  }
}

# The DNS zone lives at Cloudflare, so the certificate is validated by a CNAME that someone adds
# there. Apply this module on its own first (see infra/README.md), add the record(s) printed in
# `validation_records`, then apply the rest.

variable "domain_name" { type = string }
variable "wait_for_validation" {
  type        = bool
  default     = false
  description = "false on the first apply (record not added yet); true afterwards"
}

resource "aws_acm_certificate" "this" {
  domain_name       = var.domain_name
  validation_method = "DNS"
  lifecycle { create_before_destroy = true }
}

resource "aws_acm_certificate_validation" "this" {
  count           = var.wait_for_validation ? 1 : 0
  certificate_arn = aws_acm_certificate.this.arn
  timeouts { create = "30m" }
}

output "certificate_arn" { value = aws_acm_certificate.this.arn }

output "validation_records" {
  description = "Add these as DNS-only CNAME records in Cloudflare"
  value = [for o in aws_acm_certificate.this.domain_validation_options : {
    name  = o.resource_record_name
    type  = o.resource_record_type
    value = o.resource_record_value
  }]
}
