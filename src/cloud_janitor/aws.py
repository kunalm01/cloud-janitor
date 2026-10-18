"""Read-only boto3 clients, pagination, and CloudWatch sums.

Every AWS client in cloud-janitor comes from `read_only_client`. Each one carries a guard that
rejects any operation missing from `ALLOWED_OPERATIONS` before the request is signed or sent.
Writes are impossible by construction: a mistake in a check fails loudly instead of changing
an account. A new check that needs another API must add it here and to `iam-policy.json`.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import boto3
from botocore.config import Config

# The complete set of AWS operations cloud-janitor may call, by boto3 service name.
ALLOWED_OPERATIONS: dict[str, frozenset[str]] = {
    "ec2": frozenset(
        {
            "DescribeRegions",
            "DescribeVolumes",
            "DescribeSnapshots",
            "DescribeImages",
            "DescribeInstances",
            "DescribeAddresses",
            "DescribeNatGateways",
        }
    ),
    "elb": frozenset({"DescribeLoadBalancers"}),
    "elbv2": frozenset({"DescribeLoadBalancers"}),
    "cloudwatch": frozenset({"GetMetricStatistics"}),
}

# IAM action prefix for each boto3 service name, used to keep iam-policy.json in sync.
IAM_PREFIX = {
    "ec2": "ec2",
    "elb": "elasticloadbalancing",
    "elbv2": "elasticloadbalancing",
    "cloudwatch": "cloudwatch",
}

# Adaptive retries back off on throttling, which large accounts hit when scanning many regions.
_CLIENT_CONFIG = Config(retries={"mode": "adaptive", "max_attempts": 10})


class ReadOnlyViolation(RuntimeError):
    """Code tried to call an AWS operation outside the read-only allowlist.

    This always means a bug in cloud-janitor. It is raised before the request leaves the
    machine, so nothing reaches AWS.
    """


def read_only_client(session: boto3.session.Session, service: str, region: str) -> Any:
    """Create a boto3 client that can only call the operations allowed for `service`."""
    if service not in ALLOWED_OPERATIONS:
        raise ReadOnlyViolation(f"cloud-janitor does not use the {service} API")
    allowed = ALLOWED_OPERATIONS[service]
    client = session.client(service, region_name=region, config=_CLIENT_CONFIG)

    def guard(model: Any, **_: Any) -> None:
        if model.name not in allowed:
            raise ReadOnlyViolation(f"Blocked {service}:{model.name}; only reads are allowed")

    client.meta.events.register("before-call", guard)
    return client


class RegionClients:
    """Creates read-only clients for one region on first use and reuses them afterwards."""

    def __init__(self, session: boto3.session.Session, region: str) -> None:
        self.session = session
        self.region = region
        self._cache: dict[str, Any] = {}

    def __call__(self, service: str) -> Any:
        if service not in self._cache:
            self._cache[service] = read_only_client(self.session, service, self.region)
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
    ec2 = read_only_client(session, "ec2", session.region_name or "us-east-1")
    regions = ec2.describe_regions(AllRegions=False)["Regions"]
    return sorted(r["RegionName"] for r in regions)
