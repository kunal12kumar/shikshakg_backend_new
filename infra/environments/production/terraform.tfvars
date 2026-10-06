# Production. No secrets in this file. Items marked TODO are assumptions to confirm.

api_domain              = "api.shikshakg.com" # DNS-only CNAME at Cloudflare (grey cloud)
frontend_url            = "https://shikshakg.com"
cors_origins            = ["https://shikshakg.com", "https://www.shikshakg.com", "https://admin.shikshakg.com"]
google_client_ids       = ["286601844032-nkngtmqb70mfpfth8lj98tn5fhd4h4mk.apps.googleusercontent.com", "247596680587-60e7kiuob3gdb4ngul2lmklq9sa7a0pt.apps.googleusercontent.com"]
notification_from_email = "no-reply@shikshakg.com" # domain verified in Resend

alert_emails       = ["kunal@shikshakg.com"]
monthly_budget_usd = 250

app_env = "production" # live Razorpay keys, API docs off, every launch rule enforced

certificate_validated = true # ACM certificate issued 2026-10-05
deploy_services       = true # image is in ECR and migrations have run
image_tag             = "sha-93ed5f25cd0e"

razorpay_enabled = true # keys come from the owner; the secrets are filled in Secrets Manager, never here
push_enabled     = true # FCM service account stored in Secrets Manager

github_repo                 = "kunal12kumar/shikshakg_backend_new" # from the git remote
create_github_oidc_provider = true                                 # no GitHub OIDC provider exists in the account yet; this stack creates it
