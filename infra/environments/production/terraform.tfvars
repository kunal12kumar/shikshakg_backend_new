# Production. No secrets in this file. Items marked TODO are assumptions to confirm.

api_domain              = "api.shikshakg.com"                                                                   # DNS-only CNAME at Cloudflare (grey cloud)
frontend_url            = "https://shikshakg.com"                                                               # TODO confirm the production website host
cors_origins            = ["https://shikshakg.com", "https://www.shikshakg.com", "https://admin.shikshakg.com"] # TODO confirm
google_client_ids       = []                                                                                    # TODO the two Google OAuth client IDs
notification_from_email = "no-reply@shikshakg.com"                                                              # TODO must be a domain verified in Resend

alert_emails       = [] # TODO who receives CloudWatch alarms
monthly_budget_usd = 250

app_env = "staging" # change to "production" at launch (needs live Razorpay keys)

certificate_validated = false
deploy_services       = false
image_tag             = "bootstrap"

razorpay_enabled = false # true once Razorpay test keys exist; live keys are required when app_env = production
razorpay_key_id  = ""    # TODO rzp_live_... key id
push_enabled     = false

github_repo                 = ""    # TODO owner/repo
create_github_oidc_provider = false # the staging stack already created it (one per account)
