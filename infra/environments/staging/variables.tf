variable "api_domain" { type = string }
variable "certificate_validated" {
  type    = bool
  default = false
}
variable "frontend_url" { type = string }
variable "cors_origins" { type = list(string) }
variable "google_client_ids" {
  type    = list(string)
  default = []
}
variable "notification_from_email" { type = string }
variable "image_tag" {
  type    = string
  default = "bootstrap"
}
variable "deploy_services" {
  type    = bool
  default = false
}
variable "razorpay_enabled" {
  type    = bool
  default = false
}
variable "razorpay_key_id" {
  type    = string
  default = ""
}
variable "push_enabled" {
  type    = bool
  default = false
}
variable "alert_emails" { type = list(string) }
variable "monthly_budget_usd" {
  type    = number
  default = 0
}
variable "github_repo" {
  type    = string
  default = ""
}
variable "create_github_oidc_provider" {
  type    = bool
  default = true
}
