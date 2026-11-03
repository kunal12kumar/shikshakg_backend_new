"""Publishing metric values: to CloudWatch when deployed, to the log otherwise."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import boto3
from botocore.config import Config

from app.core.config import Settings
from app.core.logging import get_logger

log = get_logger(__name__)

_PUT_METRIC_DATA_LIMIT = 1000  # items per call; far above what one tick sends


@dataclass(frozen=True, slots=True)
class Metric:
    name: str
    value: float
    unit: str = "None"  # a CloudWatch unit: Count, Seconds, None
    dimensions: dict[str, str] = field(default_factory=dict)


class MetricsPublisher(Protocol):
    def publish(self, metrics: Sequence[Metric]) -> None: ...


class LogPublisher:
    """Local development and tests: the values go to the log, nothing is sent."""

    def publish(self, metrics: Sequence[Metric]) -> None:
        log.info(
            "metrics.snapshot",
            **{_label(m): m.value for m in metrics},
        )


class CloudWatchPublisher:
    """`PutMetricData` with the ECS task role (needs `cloudwatch:PutMetricData` for the
    namespace). Synchronous: call it from a worker thread, not the event loop."""

    def __init__(self, namespace: str, *, region: str, client: Any | None = None) -> None:
        self._namespace = namespace
        self._client = client or boto3.client(
            "cloudwatch",
            region_name=region,
            config=Config(
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=3,
                read_timeout=10,
            ),
        )

    def publish(self, metrics: Sequence[Metric]) -> None:
        for start in range(0, len(metrics), _PUT_METRIC_DATA_LIMIT):
            batch = metrics[start : start + _PUT_METRIC_DATA_LIMIT]
            self._client.put_metric_data(
                Namespace=self._namespace,
                MetricData=[
                    {
                        "MetricName": m.name,
                        "Value": m.value,
                        "Unit": m.unit,
                        "Dimensions": [{"Name": k, "Value": v} for k, v in m.dimensions.items()],
                    }
                    for m in batch
                ],
            )


def create_metrics_publisher(settings: Settings) -> MetricsPublisher:
    if settings.CLOUDWATCH_METRICS_ENABLED:
        return CloudWatchPublisher(settings.CLOUDWATCH_NAMESPACE, region=settings.AWS_REGION)
    return LogPublisher()


def _label(metric: Metric) -> str:
    suffix = "".join(f"_{v}" for v in metric.dimensions.values())
    return f"{metric.name}{suffix}"
