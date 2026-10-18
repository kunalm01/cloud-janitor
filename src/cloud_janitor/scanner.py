"""Runs checks across regions and collects findings and per-check errors."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from cloud_janitor.aws import RegionClients
from cloud_janitor.checks import CHECKS
from cloud_janitor.models import Finding, ScanContext


@dataclass
class ScanError:
    """A check that could not run in a region, for example because of missing permissions."""

    check: str
    region: str
    message: str


@dataclass
class ScanResult:
    findings: list[Finding] = field(default_factory=list)
    errors: list[ScanError] = field(default_factory=list)
    regions: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    context: ScanContext | None = None

    @property
    def total_monthly(self) -> float:
        return round(sum(f.monthly_cost for f in self.findings), 2)


def _scan_region(
    session: boto3.session.Session, base: ScanContext, region: str, check_ids: list[str]
) -> ScanResult:
    clients = RegionClients(session, region)
    ctx = replace(base, region=region)
    result = ScanResult()
    for check_id in check_ids:
        try:
            result.findings.extend(CHECKS[check_id](clients, ctx))
        except ClientError as exc:
            error = exc.response.get("Error", {})
            message = f"{error.get('Code', 'Error')}: {error.get('Message', str(exc))}"
            result.errors.append(ScanError(check_id, region, message))
        except BotoCoreError as exc:
            result.errors.append(ScanError(check_id, region, str(exc)))
    return result


def scan(
    session: boto3.session.Session,
    regions: Iterable[str],
    check_ids: list[str],
    base: ScanContext,
    max_workers: int = 8,
    on_region_done: Callable[[str], None] | None = None,
) -> ScanResult:
    """Run `check_ids` in every region in parallel and merge the results.

    A failing check is recorded as a `ScanError` and the rest of the scan continues, so one
    missing permission never hides every other finding. Findings come back sorted by cost,
    highest first.
    """
    regions = list(regions)
    merged = ScanResult(regions=regions, checks=list(check_ids), context=base)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {r: pool.submit(_scan_region, session, base, r, check_ids) for r in regions}
        for region, future in futures.items():
            part = future.result()
            merged.findings.extend(part.findings)
            merged.errors.extend(part.errors)
            if on_region_done:
                on_region_done(region)
    merged.findings.sort(key=lambda f: (-f.monthly_cost, f.region, f.resource_id))
    return merged
