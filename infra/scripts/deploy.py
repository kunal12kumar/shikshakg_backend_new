"""Release the backend to ECS: the same steps CI runs, usable from a laptop too.

    python infra/scripts/deploy.py --image <ecr-repo>:sha-<commit> [--no-snapshot] [--dry-run]

Order (stops at the first failure, before anything that matters is touched):

 1. RDS snapshot (a restore point before the schema changes)
 2. register a new revision of every service's task definition with the new image. The
    revision is a copy of the LATEST revision of that family, so configuration changed through
    Terraform (environment, secrets, sizes) flows into the release; only the image changes here
 3. run the `migrate` task (alembic upgrade head as the migrator role); a non-zero exit stops
    the release with the services untouched
 4. roll beat, then the worker, then the API (the order in docs/RUNBOOK.md: the new API may
    write events only the new workers know how to route)
 5. smoke test /health/ready on the public host

A service whose deployment fails rolls back by itself (ECS circuit breaker); this script then
exits non-zero. Rolling back by hand: run it again with the previous image tag.
"""

import argparse
import sys
import time
import urllib.error
import urllib.request
from typing import Any

import boto3
from botocore.exceptions import ClientError, WaiterError

REGION = "ap-south-1"
CLUSTER = "shikshag-production"
NAME = "shikshag-production"
# Rolled in this order. clamd runs a third-party image and is not part of a release.
ROLLING = ("beat", "worker-all", "api")
TASK_FIELDS = (
    "family",
    "taskRoleArn",
    "executionRoleArn",
    "networkMode",
    "containerDefinitions",
    "volumes",
    "requiresCompatibilities",
    "cpu",
    "memory",
    "runtimePlatform",
)


def say(message: str) -> None:
    print(f"[deploy] {message}", flush=True)


def new_revision(ecs: Any, family: str, image: str, *, dry_run: bool) -> str:
    """A copy of the latest revision of `family` with our containers pointed at `image`."""
    current = ecs.describe_task_definition(taskDefinition=family)["taskDefinition"]
    containers = current["containerDefinitions"]
    swapped = 0
    for container in containers:
        host = container["image"].split("/")[0]
        if host.endswith(".amazonaws.com"):  # our ECR repository; third-party images stay
            container["image"] = image
            swapped += 1
    if swapped == 0:
        raise SystemExit(f"{family}: no container uses our ECR repository; refusing to continue")
    spec = {k: current[k] for k in TASK_FIELDS if current.get(k) not in (None, [], "")}
    spec["containerDefinitions"] = containers
    if dry_run:
        say(f"dry run: would register a new revision of {family} (latest is {current['revision']})")
        return f"{family}:{current['revision']}"
    arn: str = ecs.register_task_definition(**spec)["taskDefinition"]["taskDefinitionArn"]
    say(f"registered {arn.rsplit('/', 1)[-1]}")
    return arn


def snapshot_database(rds: Any, tag: str, *, dry_run: bool) -> None:
    identifier = NAME
    snapshot = f"{identifier}-pre-{tag}"[:255]
    if dry_run:
        say(f"dry run: would snapshot {identifier} as {snapshot}")
        return
    try:
        rds.create_db_snapshot(DBInstanceIdentifier=identifier, DBSnapshotIdentifier=snapshot)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "DBSnapshotAlreadyExists":
            raise
        say(f"snapshot {snapshot} already exists (same commit deployed before)")
        return
    say(f"waiting for snapshot {snapshot}")
    rds.get_waiter("db_snapshot_available").wait(
        DBSnapshotIdentifier=snapshot, WaiterConfig={"Delay": 20, "MaxAttempts": 60}
    )


def run_migration(ecs: Any, migrate_arn: str, *, dry_run: bool) -> None:
    # Network settings are copied from the running API service: same subnets and (worker) group
    # would also do; the migrate task needs only the database, which both groups reach.
    worker = ecs.describe_services(cluster=CLUSTER, services=[f"{NAME}-worker-all"])["services"][0]
    network = worker["networkConfiguration"]
    if dry_run:
        say("dry run: would run the migrate task")
        return
    started = ecs.run_task(
        cluster=CLUSTER,
        taskDefinition=migrate_arn,
        launchType="FARGATE",
        networkConfiguration=network,
    )
    if started.get("failures"):
        raise SystemExit(f"could not start the migrate task: {started['failures']}")
    task_arn = started["tasks"][0]["taskArn"]
    say(f"migrating: {task_arn.rsplit('/', 1)[-1]}")
    ecs.get_waiter("tasks_stopped").wait(
        cluster=CLUSTER, tasks=[task_arn], WaiterConfig={"Delay": 6, "MaxAttempts": 100}
    )
    task = ecs.describe_tasks(cluster=CLUSTER, tasks=[task_arn])["tasks"][0]
    code = task["containers"][0].get("exitCode")
    if code != 0:
        raise SystemExit(
            f"migration failed (exit code {code}, {task.get('stoppedReason')}); "
            "services were not touched. Read /shikshag/shikshag-production-oneoff"
        )
    say("migration finished")


def roll_service(ecs: Any, family: str, arn: str, *, dry_run: bool) -> None:
    service = f"{NAME}-{family}"
    if dry_run:
        say(f"dry run: would roll {service} to {arn.rsplit('/', 1)[-1]}")
        return
    ecs.update_service(cluster=CLUSTER, service=service, taskDefinition=arn)
    say(f"rolling {service}")
    try:
        ecs.get_waiter("services_stable").wait(
            cluster=CLUSTER, services=[service], WaiterConfig={"Delay": 15, "MaxAttempts": 80}
        )
    except WaiterError as exc:
        raise SystemExit(f"{service} did not become stable: {exc}") from exc
    # The waiter returns when the task counts match; ECS marks the deployment COMPLETED (or
    # FAILED, after the circuit breaker rolls back) a little later, so poll for the verdict.
    deployment: dict[str, Any] = {}
    for _ in range(60):
        deployment = ecs.describe_services(cluster=CLUSTER, services=[service])["services"][0][
            "deployments"
        ][0]
        if deployment.get("rolloutState") != "IN_PROGRESS":
            break
        time.sleep(10)
    if deployment.get("rolloutState") != "COMPLETED":
        raise SystemExit(
            f"{service} rollout ended as {deployment.get('rolloutState')}: "
            f"{deployment.get('rolloutStateReason')} (ECS rolls back by itself)"
        )
    say(f"{service} is on {arn.rsplit('/', 1)[-1]}")


def smoke(host: str, *, dry_run: bool) -> None:
    url = f"https://{host}/health/ready"
    if dry_run:
        say(f"dry run: would check {url}")
        return
    last = "no answer"
    for _ in range(12):
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                body = response.read().decode()
                if response.status == 200 and '"status":"ok"' in body.replace(" ", ""):
                    say(f"smoke test passed: {body}")
                    return
                last = f"{response.status} {body}"
        except (urllib.error.URLError, TimeoutError) as exc:
            last = str(exc)
        time.sleep(10)
    raise SystemExit(f"smoke test failed: {last}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--image", required=True, help="full ECR image, e.g. <repo>:sha-<commit>")
    parser.add_argument("--host", default="api.shikshakg.com")
    parser.add_argument("--no-snapshot", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="read-only: change nothing")
    args = parser.parse_args()

    ecs = boto3.client("ecs", region_name=REGION)
    rds = boto3.client("rds", region_name=REGION)
    tag = args.image.rsplit(":", 1)[-1]

    if not args.no_snapshot:
        snapshot_database(rds, tag, dry_run=args.dry_run)
    migrate = new_revision(ecs, f"{NAME}-migrate", args.image, dry_run=args.dry_run)
    revisions = {
        family: new_revision(ecs, f"{NAME}-{family}", args.image, dry_run=args.dry_run)
        for family in ROLLING
    }
    run_migration(ecs, migrate, dry_run=args.dry_run)
    for family in ROLLING:
        roll_service(ecs, family, revisions[family], dry_run=args.dry_run)
    smoke(args.host, dry_run=args.dry_run)
    say("release complete")


if __name__ == "__main__":
    sys.exit(main())
