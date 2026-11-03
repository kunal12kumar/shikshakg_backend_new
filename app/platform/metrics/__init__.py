"""Operational metrics published for dashboards, alarms and autoscaling (queue depth, outbox lag).

Separate from the Prometheus `/metrics` endpoint, which describes one process. These describe the
whole system and are emitted by one scheduled task, so they land in CloudWatch where ECS
autoscaling and alarms can read them.
"""

from app.platform.metrics.publisher import (
    CloudWatchPublisher,
    LogPublisher,
    Metric,
    MetricsPublisher,
    create_metrics_publisher,
)

__all__ = [
    "CloudWatchPublisher",
    "LogPublisher",
    "Metric",
    "MetricsPublisher",
    "create_metrics_publisher",
]
