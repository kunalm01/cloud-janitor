"""Runs checks across regions and collects findings and per-check errors."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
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
    # Findings worth less than this a month are counted in totals but not listed.
    min_cost: float = 0.0

    @property
    def total_monthly(self) -> float:
        """Estimated monthly cost of every finding, listed or not."""
        return round(sum(f.monthly_cost for f in self.findings), 2)

    @property
    def shown(self) -> list[Finding]:
        """Findings worth at least `min_cost` a month, in cost order."""
        return [f for f in self.findings if f.at_stake >= self.min_cost]

    @property
    def hidden(self) -> list[Finding]:
        """Findings below `min_cost`, left out of listings to keep the focus on big savings."""
        return [f for f in self.findings if f.at_stake < self.min_cost]


# Called as `on_progress(region, check_id, findings)`: once when a check starts, with
# `findings` set to None, and once when it ends, with the number of findings it produced.
# Calls come from worker threads, so the callback must be thread-safe.
Progress = Callable[[str, str, "int | None"], None]


def _scan_region(
    session: boto3.session.Session,
    base: ScanContext,
    region: str,
    check_ids: list[str],
    on_progress: Progress | None,
) -> ScanResult:
    clients = RegionClients(session, region)
    ctx = replace(base, region=region)
    result = ScanResult()
    for check_id in check_ids:
        if on_progress:
            on_progress(region, check_id, None)
        found = 0
        try:
            findings = CHECKS[check_id](clients, ctx)
            found = len(findings)
            result.findings.extend(findings)
        except ClientError as exc:
            error = exc.response.get("Error", {})
            message = f"{error.get('Code', 'Error')}: {error.get('Message', str(exc))}"
            result.errors.append(ScanError(check_id, region, message))
        except BotoCoreError as exc:
            result.errors.append(ScanError(check_id, region, str(exc)))
        if on_progress:
            on_progress(region, check_id, found)
    return result


def scan(
    session: boto3.session.Session,
    regions: Iterable[str],
    check_ids: list[str],
    base: ScanContext,
    max_workers: int = 8,
    on_progress: Progress | None = None,
) -> ScanResult:
    """Run `check_ids` in every region in parallel and merge the results.

    A failing check is recorded as a `ScanError` and the rest of the scan continues, so one
    missing permission never hides every other finding. Findings come back sorted by what
    they are worth (`Finding.at_stake`), highest first. Pass `on_progress` to follow the scan
    check by check.
    """
    regions = list(regions)
    merged = ScanResult(regions=regions, checks=list(check_ids), context=base)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            pool.submit(_scan_region, session, base, region, check_ids, on_progress)
            for region in regions
        ]
        for future in as_completed(futures):
            part = future.result()
            merged.findings.extend(part.findings)
            merged.errors.extend(part.errors)
    merged.findings.sort(key=lambda f: (-f.at_stake, f.region, f.resource_id))
    return merged
