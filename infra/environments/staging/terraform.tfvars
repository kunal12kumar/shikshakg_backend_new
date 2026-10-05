# Staging. No secrets in this file. Items marked TODO are assumptions to confirm.

api_domain              = "api-staging.shikshakg.com"                                              # DNS-only CNAME at Cloudflare
frontend_url            = "https://staging.shikshakg.com"                                          # TODO confirm the staging website host
cors_origins            = ["https://staging.shikshakg.com", "https://admin-staging.shikshakg.com"] # TODO confirm
google_client_ids       = []                                                                       # TODO the two Google OAuth client IDs
notification_from_email = "no-reply@shikshakg.com"                                                 # TODO must be a domain verified in Resend

alert_emails       = [] # TODO who receives CloudWatch alarms
monthly_budget_usd = 400

# Flip in order, see infra/README.md:
certificate_validated = false       # true after the ACM CNAME exists at Cloudflare
deploy_services       = false       # true after the first image is pushed to ECR
image_tag             = "bootstrap" # CI deploys sha-<commit> tags

razorpay_enabled = false # needs valid test keys first (launch checklist 1.1)
push_enabled     = false

github_repo = "" # TODO owner/repo to enable the GitHub OIDC deploy role
