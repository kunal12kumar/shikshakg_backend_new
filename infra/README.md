# Infrastructure (Terraform)

> **Current plan: ONE lean stack, `environments/production`, running as `ENV=staging` until launch**
> (`app_env = "staging"` in its tfvars). Sized for low traffic, about **USD 180 to 220 a month**.
> `environments/staging` is kept as a second root for later and **should not be applied now**.
> See `docs/AWS_DEPLOYMENT_PLAN.md` section 27 for what was cut and how to grow back.

Everything for the AWS deployment in `docs/AWS_DEPLOYMENT_PLAN.md`. Region `ap-south-1`.

**AWS account 110796371195 is shared with another project** (an RDS instance `samarthya-prod-db`, a bucket `samarthya-media-prod`, the default VPC). Everything here is created under the `shikshag-` prefix in its own VPC, tagged `Project=shikshag`, and each root refuses to run in any other account (`allowed_account_ids`). Never run `terraform destroy` against anything except the environment you mean. Moving production to its own account before launch is recommended (AWS Organizations is free); the roots only need a new account id and a new state bucket.

```
bootstrap/            state bucket + lock table (run once, local state)
environments/staging  thin root: backend, sizes, tfvars
environments/production
modules/platform      the whole stack for one environment (both roots call it)
modules/{network,security,ecr,storage,iam,rds,redis,alb,edge,ecs-cluster,ecs-service,monitoring}
scripts/db_bootstrap.sql   extensions and the two database roles
```

Validated with `terraform validate`; `terraform plan` for the lean production stack shows **133 resources to add, 0 to change or destroy**. Nothing has been applied.

## Order of operations (use `environments/production`; every `staging` below is the same steps there)

Needs Terraform >= 1.9 and the AWS CLI with the default profile on account 110796371195.

1. **State backend, once:**
   ```bash
   cd infra/bootstrap && terraform init && terraform apply
   ```
2. **Edit `environments/staging/terraform.tfvars`** (the `TODO` lines: website and console hosts, Google client ids, alert e-mail, Resend sender domain).
3. **Certificate first.** The DNS zone is at Cloudflare, so ACM is validated by a CNAME you add there:
   ```bash
   cd infra/environments/staging && terraform init
   terraform apply -target=module.platform.module.edge
   terraform output -json platform | jq '.value.acm_validation_records'
   ```
   Add each record in Cloudflare as **DNS only (grey cloud)**. Then set `certificate_validated = true`.
4. **Everything else:** `terraform apply` (creates VPC, RDS, Redis, ECR, S3, ALB, ECS services with **zero tasks**, secrets, alarms). RDS Multi-AZ and the NAT gateways take about 10 to 20 minutes.
5. **Database roles and extensions** (once, as the master user):
   ```bash
   aws ecs run-task --cluster shikshag-staging --launch-type FARGATE --task-definition shikshag-staging-ops \
     --network-configuration "awsvpcConfiguration={subnets=[<private_subnet_ids>],securityGroups=[<worker_security_group_id>],assignPublicIp=DISABLED}"
   ```
   Read its log in `/shikshag/shikshag-staging-oneoff`; it prints the roles and extensions.

   **No NAT gateway in the lean stack** (`tasks_use_public_ips = true` in the outputs): run one-off tasks in the app subnets with `assignPublicIp=ENABLED` instead of `DISABLED`. The task still accepts nothing from the internet.
6. **Fill the secrets Terraform cannot know** (`terraform output` lists them under `external_secrets_to_fill`):
   ```bash
   aws secretsmanager put-secret-value --secret-id shikshag/staging/RESEND_API_KEY --secret-string '<value>'
   ```
   The generated ones (database URLs, Redis URL with TLS and AUTH, JWT key, metrics token) are already set.
7. **Push the first image** (after the code changes C1 to C4 in the plan exist) to the ECR URL in the outputs as `sha-<commit>`, run the `<name>-migrate` task definition once, then set `image_tag` to that tag and `deploy_services = true` and apply. From then on CI registers task definition revisions (Terraform ignores `task_definition` and `desired_count` on services so an apply never rolls a release back).
8. **DNS for the API:** in Cloudflare add `api-staging` (or `api`) as a **DNS-only CNAME** to `alb_dns_name`. Keep it grey: with the orange cloud Cloudflare becomes a second proxy and `TRUSTED_PROXY_HOPS` would have to be 2.

## Not built yet (on purpose)

- WAF web ACL (production, count mode first), scheduled pre-scaling before exams, ALB access-log bucket, GitHub Actions workflows. Each is a small module or file added after staging works.
- **Done in the app (plan section 4):** S3 storage (C1), Celery over TLS (C2), `sslmode` enforced on the deployed database URL (C3), queue and outbox metrics to CloudWatch (C5), and the shared question-set cache (C8). Still open: C9 to C14 and C18 to C20 (compression, uvicorn flags, relay batch, visibility timeout, rate-limit tuning, log sampling, and so on); several are already set as task-definition environment values.
- Task `ops` and `migrate` are one-off task definitions, not services.

## Things to know

- Terraform state contains the generated database, Redis and JWT secrets. The state bucket is private, encrypted, versioned and TLS-only; keep it that way and do not give wide access to it.
- `enable_execute_command` is on in staging only. Production gets a shell only through a deliberate change.
- Costs start when RDS, ElastiCache, the load balancer and the ClamAV service are created, even with zero app tasks. `monthly_budget_usd` creates a budget alert (250 in the lean stack).

## Going from staging to production at launch

1. Razorpay **live** keys and the webhook secret in Secrets Manager; set `razorpay_enabled = true` and `razorpay_key_id = "rzp_live_..."`.
2. Set `app_env = "production"` in `terraform.tfvars` and apply: the app then refuses test keys, hides the API docs and requires every launch gate.
3. Turn on `multi_az = true` for the database (see below) before taking real payments.

While `app_env = "staging"` the OpenAPI docs are reachable at `/docs` on the public API host. Harmless for a pre-launch app, but do not forget step 2.

## Growing the stack (each step is a value in `environments/production/main.tf`)

| When | Change | Added cost |
|---|---|---|
| Before real paying students | `rds.multi_az = true` | about +30 a month |
| Sign-in or API latency rises, CPU above 60 % | `api.cpu = 1024`, `api.max = 10` | about +45 |
| Slow AI or OCR jobs delay email and payments | split `workers` into `critical`, `default`, `ai`, `ingest` entries (the commented shape in `environments/staging/main.tf`) | about +60 |
| Database CPU credits run out or memory is tight | `rds.instance_class = "db.t4g.medium"`, then `db.m7g.large` | +25 then +100 |
| Redis memory above 65 % | `redis.node_type = "cache.t4g.small"`; add a replica with `node_count = 2` | +12 then +25 |
| Want tasks off the public internet | `nat_gateway_count = 1` | about +45 |
| Large scheduled exams (thousands at once) | follow the full design in plan sections 9 to 11, 19 and 20 and **load test first** | thousands, see plan |

## Releasing (CI/CD)

`.github/workflows/deploy.yml` ("Deploy to AWS") is the release pipeline; `infra/scripts/deploy.py` does the AWS part and also runs from a laptop (`--dry-run` changes nothing).

1. Make sure the commit passed CI (`ci.yml`: quality, tests, security, docker). The deploy refuses a commit whose checks are not green unless you tick `skip_ci_check`.
2. GitHub, Actions, "Deploy to AWS", Run workflow, on the branch or commit to release.
3. It builds the image once as `sha-<12 chars of the commit>` (ECR tags are immutable), snapshots the database, runs `alembic upgrade head` as a one-off task, then rolls the scheduler, the worker and the API in that order, and finally checks `https://api.shikshakg.com/health/ready`.

- **A failed migration stops the release before any service is touched.** A failed rollout is rolled back by ECS and fails the run.
- **Rollback:** run it again with `image_tag` set to the previous good tag (it must already be in ECR).
- **Configuration changes** (environment values, secrets, sizes) go through Terraform. The release copies the latest task-definition revision of each service and swaps only the image, so Terraform changes flow into the next release; after a Terraform change that should apply immediately, redeploy the current tag.
- **Access:** AWS is reached by OIDC only; the role `shikshag-production-github-deploy` trusts jobs of `kunal12kumar/shikshakg_backend_new` that run in the GitHub environment `production`. GitHub creates that environment on the first run; add required reviewers in Settings, Environments if a release should need approval.
- **GitHub only lists a manual workflow once its file is on the default branch (`main`).** Until the workflow file is there, the Run workflow button will not appear.
