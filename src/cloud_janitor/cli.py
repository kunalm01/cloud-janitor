"""Command-line entry point."""

from __future__ import annotations

import sys
import threading
from typing import Any

import boto3
import click
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from rich.console import Console

from cloud_janitor import __version__, report
from cloud_janitor.aws import enabled_regions
from cloud_janitor.checks import CHECKS, DESCRIPTIONS, LABELS
from cloud_janitor.models import ScanContext
from cloud_janitor.scanner import scan

FORMATS = ["table", "json", "csv", "markdown"]


class ScanProgress:
    """Live status line: which check is running, where, and how far the scan has got.

    Pass an instance to `scan(on_progress=...)`. It is called from worker threads, so updates
    are serialised with a lock. `status` is anything with an `update(text)` method, such as a
    rich Status.
    """

    BAR_WIDTH = 12

    def __init__(self, status: Any, regions: list[str], check_ids: list[str]) -> None:
        self.status = status
        self.total = len(regions) * len(check_ids)
        self.done = 0
        self.found = 0
        self.current = (regions[0], check_ids[0]) if regions and check_ids else ("", "")
        self._left = {region: len(check_ids) for region in regions}
        self._lock = threading.Lock()

    def __call__(self, region: str, check_id: str, findings: int | None) -> None:
        with self._lock:
            if findings is None:
                self.current = (region, check_id)
            else:
                self.done += 1
                self.found += findings
                self._left[region] -= 1
            self.status.update(self.text())

    @property
    def regions_left(self) -> int:
        return sum(1 for left in self._left.values() if left)

    def text(self) -> str:
        region, check_id = self.current
        filled = round(self.BAR_WIDTH * self.done / self.total) if self.total else 0
        bar = "━" * filled + "[dim]" + "━" * (self.BAR_WIDTH - filled) + "[/]"
        regions = f"{self.regions_left} region{'' if self.regions_left == 1 else 's'} left"
        findings = f"{self.found} finding{'' if self.found == 1 else 's'} so far"
        return (
            f"[bold]{LABELS.get(check_id, check_id)}[/] in [cyan]{region}[/]  "
            f"[red]{bar}[/] {self.done}/{self.total}  [dim]{regions} · {findings}[/]"
        )


def _list_checks(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    if not value or ctx.resilient_parsing:
        return
    for check_id, description in DESCRIPTIONS.items():
        click.echo(f"{check_id:<20} {description}")
    ctx.exit()


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--profile", help="AWS named profile to use.")
@click.option(
    "-r",
    "--region",
    "regions",
    multiple=True,
    help="Region to scan. Repeat for several. Defaults to the profile's region.",
)
@click.option("--all-regions", is_flag=True, help="Scan every region enabled in the account.")
@click.option(
    "-c",
    "--check",
    "checks",
    multiple=True,
    type=click.Choice(list(CHECKS)),
    help="Run only this check. Repeat for several. Defaults to all.",
)
@click.option(
    "--exclude",
    multiple=True,
    type=click.Choice(list(CHECKS)),
    help="Skip this check. Repeat for several.",
)
@click.option(
    "-f",
    "--format",
    "fmt",
    type=click.Choice(FORMATS),
    default="table",
    show_default=True,
    help="Output format.",
)
@click.option("-o", "--output", type=click.File("w"), help="Write the report to a file.")
@click.option(
    "--snapshot-age",
    default=180,
    type=click.IntRange(min=0),
    show_default=True,
    metavar="DAYS",
    help="Flag EBS and RDS snapshots older than this.",
)
@click.option(
    "--stopped-days",
    default=30,
    type=click.IntRange(min=0),
    show_default=True,
    metavar="DAYS",
    help="Flag EC2 instances stopped for longer than this.",
)
@click.option(
    "-d",
    "--idle-days",
    default=7,
    type=click.IntRange(min=1, max=455),
    show_default=True,
    metavar="DAYS",
    help="Lookback window for idle checks: a NAT gateway, load balancer or database with no "
    "traffic in this many days is idle. Use 30 or 60 for a stricter test (max 455).",
)
@click.option(
    "--upload-age",
    default=7,
    type=click.IntRange(min=0),
    show_default=True,
    metavar="DAYS",
    help="Flag S3 multipart uploads started more than this long ago.",
)
@click.option(
    "--min-cost",
    default=5.0,
    type=click.FloatRange(min=0),
    show_default=True,
    metavar="USD",
    help="List only findings worth at least this much a month. Smaller ones still count in "
    "the totals. Use 0 to list everything.",
)
@click.option(
    "--fail-over",
    type=click.FloatRange(min=0),
    metavar="USD",
    help="Exit with code 1 if estimated monthly waste is above this amount.",
)
@click.option(
    "--list-checks",
    is_flag=True,
    expose_value=False,
    is_eager=True,
    callback=_list_checks,
    help="List available checks and exit.",
)
@click.version_option(__version__, prog_name="cloud-janitor")
def main(
    profile,
    regions,
    all_regions,
    checks,
    exclude,
    fmt,
    output,
    snapshot_age,
    stopped_days,
    idle_days,
    upload_age,
    min_cost,
    fail_over,
):
    """Find AWS resources you are paying for but not using.

    Makes only read-only API calls. Nothing is modified or deleted.
    """
    err = Console(stderr=True, highlight=False)
    check_ids = [c for c in (checks or CHECKS) if c not in exclude]
    if not check_ids:
        raise click.UsageError("Every check was excluded; nothing to run.")

    try:
        session = boto3.session.Session(profile_name=profile)
        if session.get_credentials() is None:
            raise NoCredentialsError()
        if all_regions:
            target_regions = enabled_regions(session)
        elif regions:
            target_regions = list(regions)
        elif session.region_name:
            target_regions = [session.region_name]
        else:
            raise click.UsageError("No region configured. Pass --region or --all-regions.")

        base = ScanContext(
            region="",
            snapshot_age_days=snapshot_age,
            stopped_days=stopped_days,
            idle_days=idle_days,
            upload_age_days=upload_age,
        )
        with err.status(f"Starting scan of {len(target_regions)} region(s)...") as status:
            progress = ScanProgress(status, target_regions, check_ids)
            result = scan(session, target_regions, check_ids, base, on_progress=progress)
        result.min_cost = min_cost
    except NoCredentialsError:
        err.print("[red]No AWS credentials found.[/] Run `aws configure` or set AWS_PROFILE.")
        sys.exit(2)
    except (ClientError, BotoCoreError) as exc:
        err.print(f"[red]AWS error:[/] {exc}")
        sys.exit(2)

    if result.errors and len(result.errors) == len(target_regions) * len(check_ids):
        err.print("[red]Every check failed, so there is nothing to report.[/]")
        for scan_error in result.errors[:5]:
            err.print(f"  {scan_error.check} in {scan_error.region}: {scan_error.message}")
        err.print("Check your credentials, region names, and permissions (see iam-policy.json).")
        sys.exit(2)

    if fmt == "table":
        console = Console(file=output, highlight=False, width=140 if output else None)
        report.render_table(result, console)
    else:
        renderer = {
            "json": report.render_json,
            "csv": report.render_csv,
            "markdown": report.render_markdown,
        }[fmt]
        click.echo(renderer(result), file=output, nl=False)

    if fail_over is not None and result.total_monthly > fail_over:
        err.print(
            f"[red]Estimated waste ${result.total_monthly:,.2f}/month is over the "
            f"${fail_over:,.2f} limit.[/]"
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
