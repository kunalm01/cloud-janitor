"""Facts about RDS that come from AWS at scan time: instance prices, vCPUs, and support dates.

Each lookup asks AWS first and caches the answer for the rest of the scan. When AWS cannot
answer, for example because the caller lacks `pricing:GetProducts`, price and vCPU lookups fall
back to a rough estimate and say so, so a finding is never dropped for want of a price.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any, TypeVar

from botocore.exceptions import ClientError

from cloud_janitor.aws import RegionClients

T = TypeVar("T")

PRICE_API = "pricing-api"
ESTIMATE = "estimate"

_lock = threading.Lock()
_cache: dict[tuple, Any] = {}


def _cached(key: tuple, compute: Callable[[], T]) -> T:
    with _lock:
        if key in _cache:
            return _cache[key]
    value = compute()
    with _lock:
        _cache.setdefault(key, value)
    return value


# RDS engine name to the Pricing API's databaseEngine and databaseEdition values.
_PRICING_ENGINE = {
    "mysql": ("MySQL", None),
    "postgres": ("PostgreSQL", None),
    "mariadb": ("MariaDB", None),
    "aurora-mysql": ("Aurora MySQL", None),
    "aurora-postgresql": ("Aurora PostgreSQL", None),
    "oracle-ee": ("Oracle", "Enterprise"),
    "oracle-se2": ("Oracle", "Standard Two"),
    "sqlserver-ee": ("SQL Server", "Enterprise"),
    "sqlserver-se": ("SQL Server", "Standard"),
    "sqlserver-ex": ("SQL Server", "Express"),
    "sqlserver-web": ("SQL Server", "Web"),
}
_LICENSE = {
    "license-included": "License included",
    "bring-your-own-license": "Bring your own license",
}

# Rough single-AZ MySQL/PostgreSQL prices for the `large` size of common families, in USD per
# hour (us-east-1). RDS prices scale linearly with size inside a family, so other sizes follow
# from _SIZE_FACTOR. Used only when the Pricing API cannot be reached.
_LARGE_HOURLY = {
    "t3": 0.136,
    "t4g": 0.129,
    "m5": 0.171,
    "m6g": 0.152,
    "m6i": 0.171,
    "m7g": 0.168,
    "r5": 0.25,
    "r6g": 0.225,
    "r6i": 0.25,
    "r7g": 0.239,
}
_SIZE_FACTOR = {
    "micro": 0.125,
    "small": 0.25,
    "medium": 0.5,
    "large": 1,
    "xlarge": 2,
}


def _size_factor(size: str) -> float:
    """Multiple of a `large` instance, e.g. 2xlarge -> 4, 16xlarge -> 32."""
    if size in _SIZE_FACTOR:
        return _SIZE_FACTOR[size]
    match = re.fullmatch(r"(\d+)xlarge", size)
    return int(match.group(1)) * 2 if match else 1


def _split_class(instance_class: str) -> tuple[str, str]:
    """`db.r6g.2xlarge` -> (`r6g`, `2xlarge`)."""
    parts = instance_class.split(".")
    return (parts[1], parts[2]) if len(parts) == 3 else ("", "")


def estimate_hourly(instance_class: str, multi_az: bool) -> float:
    family, size = _split_class(instance_class)
    hourly = _LARGE_HOURLY.get(family, _LARGE_HOURLY["m5"]) * _size_factor(size)
    return round(hourly * (2 if multi_az else 1), 4)


def _hourly_from_price_list(price_list: list[str]) -> float | None:
    """Cheapest hourly on-demand price in a GetProducts response, or None if there is none."""
    prices = []
    for item in price_list:
        product = json.loads(item)
        for term in product.get("terms", {}).get("OnDemand", {}).values():
            for dimension in term.get("priceDimensions", {}).values():
                usd = float(dimension.get("pricePerUnit", {}).get("USD", 0) or 0)
                if dimension.get("unit") in ("Hrs", "Hours") and usd > 0:
                    prices.append(usd)
    return min(prices) if prices else None


def rds_hourly_price(
    clients: RegionClients, instance_class: str, engine: str, multi_az: bool, license_model: str
) -> tuple[float, str]:
    """On-demand hourly price of a DB instance and where the number came from.

    Aurora instances have one price whatever their availability setup, so Multi-AZ applies
    only to other engines. Returns (price, "pricing-api") or (estimate, "estimate").
    """
    is_aurora = engine.startswith("aurora")
    deployment = "Multi-AZ" if multi_az and not is_aurora else "Single-AZ"

    def lookup() -> tuple[float, str]:
        pricing_engine, edition = _PRICING_ENGINE.get(engine, (None, None))
        if pricing_engine:
            filters = {
                "productFamily": "Database Instance",
                "instanceType": instance_class,
                "databaseEngine": pricing_engine,
                "deploymentOption": deployment,
                "regionCode": clients.region,
            }
            if edition:
                filters["databaseEdition"] = edition
            if license_model in _LICENSE:
                filters["licenseModel"] = _LICENSE[license_model]
            try:
                response = clients.pricing().get_products(
                    ServiceCode="AmazonRDS",
                    Filters=[
                        {"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in filters.items()
                    ],
                    MaxResults=100,
                )
                hourly = _hourly_from_price_list(response.get("PriceList", []))
                if hourly is not None:
                    return hourly, PRICE_API
            except ClientError:
                pass
        return estimate_hourly(instance_class, multi_az and not is_aurora), ESTIMATE

    key = (
        "price",
        id(clients.session),
        clients.region,
        instance_class,
        engine,
        deployment,
        license_model,
    )
    return _cached(key, lookup)


def vcpus(clients: RegionClients, instance_class: str) -> int | None:
    """Default vCPU count of a DB instance class, or None for Aurora Serverless.

    DB classes share hardware with the EC2 type of the same name, so EC2 is asked first. If it
    does not know the type, the count is estimated from the size (a `large` has 2 vCPUs).
    """
    if instance_class == "db.serverless":
        return None
    family, size = _split_class(instance_class)

    def lookup() -> int:
        try:
            types = clients("ec2").describe_instance_types(InstanceTypes=[f"{family}.{size}"])
            return types["InstanceTypes"][0]["VCpuInfo"]["DefaultVCpus"]
        except (ClientError, IndexError, KeyError):
            return max(2, int(2 * _size_factor(size)))

    return _cached(("vcpus", id(clients.session), clients.region, instance_class), lookup)


def major_version(engine: str, version: str) -> str:
    """Major version as RDS lifecycle data names it: `8.0.35` -> `8.0`, `13.7` -> `13`."""
    parts = version.split(".")
    if engine in ("postgres", "aurora-postgresql"):
        return ".".join(parts[:2]) if parts[0] == "9" else parts[0]
    return ".".join(parts[:2])


def support_lifecycle(
    clients: RegionClients, engine: str, major: str
) -> dict[str, tuple[datetime, datetime]]:
    """Support phases of an engine major version, e.g. standard and extended support dates.

    Keys are AWS lifecycle names such as `open-source-rds-standard-support`. An empty dict
    means AWS publishes no lifecycle for that version.
    """

    def lookup() -> dict[str, tuple[datetime, datetime]]:
        response = clients("rds").describe_db_major_engine_versions(
            Engine=engine, MajorEngineVersion=major
        )
        phases = {}
        for entry in response.get("DBMajorEngineVersions", []):
            for phase in entry.get("SupportedEngineLifecycles", []):
                phases[phase["LifecycleSupportName"]] = (
                    phase["LifecycleSupportStartDate"],
                    phase["LifecycleSupportEndDate"],
                )
        return phases

    return _cached(("lifecycle", id(clients.session), clients.region, engine, major), lookup)
