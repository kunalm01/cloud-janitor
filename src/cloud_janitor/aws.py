"""Thin helpers around boto3: per-region client cache, pagination, and CloudWatch sums."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import boto3


class RegionClients:
    """Creates boto3 clients for one region on first use and reuses them afterwards."""

    def __init__(self, session: boto3.session.Session, region: str) -> None:
        self.session = session
        self.region = region
        self._cache: dict[str, Any] = {}

    def __call__(self, service: str) -> Any:
        if service not in self._cache:
            self._cache[service] = self.session.client(service, region_name=self.region)
        return self._cache[service]


def paginate(client: Any, operation: str, key: str, **kwargs: Any) -> Iterator[dict[str, Any]]:
    """Yield every item under `key` across all pages of a paginated AWS operation."""
    for page in client.get_paginator(operation).paginate(**kwargs):
        yield from page.get(key, [])


def metric_sum(
    cloudwatch: Any,
    namespace: str,
    metric: str,
    dimensions: list[dict[str, str]],
    ctx: Any,
) -> float:
    """Total of a CloudWatch metric over the last `ctx.idle_days` days.

    AWS publishes no datapoints for a resource that saw no traffic, so an empty response
    sums to zero and the resource counts as idle.
    """
    response = cloudwatch.get_metric_statistics(
        Namespace=namespace,
        MetricName=metric,
        Dimensions=dimensions,
        StartTime=ctx.now - timedelta(days=ctx.idle_days),
        EndTime=ctx.now,
        Period=86400,
        Statistics=["Sum"],
    )
    return sum(point.get("Sum", 0.0) for point in response.get("Datapoints", []))


def enabled_regions(session: boto3.session.Session) -> list[str]:
    """Regions this account has enabled, sorted by name."""
    ec2 = session.client("ec2", region_name=session.region_name or "us-east-1")
    regions = ec2.describe_regions(AllRegions=False)["Regions"]
    return sorted(r["RegionName"] for r in regions)
