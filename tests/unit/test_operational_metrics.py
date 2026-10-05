"""CloudWatch metric publishing, Celery TLS options and the deployed-config rules for TLS."""

import ssl
from collections.abc import Iterator

import boto3
import pytest
from moto import mock_aws
from pydantic import ValidationError

from app.platform.metrics import CloudWatchPublisher, LogPublisher, Metric, create_metrics_publisher
from app.workers.celery_app import broker_ssl_options
from tests.conftest import SAFE_DEPLOYED, make_settings

REGION = "ap-south-1"


@pytest.fixture
def cloudwatch(monkeypatch: pytest.MonkeyPatch) -> Iterator[object]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        yield boto3.client("cloudwatch", region_name=REGION)


def test_metrics_reach_cloudwatch_with_their_dimensions(cloudwatch: object) -> None:
    publisher = CloudWatchPublisher("Shikshag", region=REGION)
    publisher.publish(
        [
            Metric("QueueDepth", 42, "Count", {"Queue": "critical"}),
            Metric("QueueDepth", 7, "Count", {"Queue": "ai"}),
            Metric("BeatHeartbeat", 1, "Count"),
        ]
    )
    listed = cloudwatch.list_metrics(Namespace="Shikshag")["Metrics"]  # type: ignore[attr-defined]
    seen = {
        (m["MetricName"], tuple((d["Name"], d["Value"]) for d in m["Dimensions"])) for m in listed
    }
    assert seen == {
        ("QueueDepth", (("Queue", "critical"),)),
        ("QueueDepth", (("Queue", "ai"),)),
        ("BeatHeartbeat", ()),
    }


def test_the_settings_choose_the_publisher() -> None:
    assert isinstance(create_metrics_publisher(make_settings()), LogPublisher)
    on = make_settings(CLOUDWATCH_METRICS_ENABLED=True, CLOUDWATCH_NAMESPACE="Shikshag")
    assert isinstance(create_metrics_publisher(on), CloudWatchPublisher)


def test_the_log_publisher_sends_nothing_and_does_not_fail() -> None:
    LogPublisher().publish([Metric("QueueDepth", 1, "Count", {"Queue": "ai"})])


def test_a_tls_broker_is_verified_and_a_plain_one_is_left_alone() -> None:
    assert broker_ssl_options("rediss://:token@cache.example:6379/0") == {
        "ssl_cert_reqs": ssl.CERT_REQUIRED
    }
    assert broker_ssl_options("redis://localhost:6390/0") is None


def test_a_deployment_must_encrypt_the_database_connection() -> None:
    plain = "postgresql+psycopg://u:p@db.example:5432/shikshag"
    with pytest.raises(ValidationError, match="sslmode"):
        make_settings(ENV="production", **{**SAFE_DEPLOYED, "DATABASE_URL": plain})
    with pytest.raises(ValidationError, match="sslmode"):
        make_settings(
            ENV="production", **{**SAFE_DEPLOYED, "DATABASE_URL": plain + "?sslmode=disable"}
        )
    for mode in ("require", "verify-ca", "verify-full"):
        make_settings(ENV="staging", **{**SAFE_DEPLOYED, "DATABASE_URL": f"{plain}?sslmode={mode}"})


def test_a_deployment_must_encrypt_the_redis_connection() -> None:
    with pytest.raises(ValidationError, match="rediss://"):
        make_settings(
            ENV="production", **{**SAFE_DEPLOYED, "REDIS_URL": "redis://cache.example:6379/0"}
        )


def test_local_development_needs_neither() -> None:
    settings = make_settings(ENV="local")
    assert "sslmode" not in settings.DATABASE_URL.get_secret_value()


def test_the_metrics_task_is_scheduled_every_minute_on_the_critical_queue() -> None:
    from app.workers.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["system-publish-metrics"]
    assert (entry["task"], entry["schedule"]) == ("system.publish_metrics", 60.0)
    assert celery_app.conf.task_routes["system.publish_metrics"] == {"queue": "critical"}
    assert celery_app.conf.task_routes["system.*"] == {"queue": "default"}
