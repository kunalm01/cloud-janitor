"""Renders a ScanResult as a terminal table, JSON, CSV, or Markdown."""

from __future__ import annotations

import csv
import io
import json
from collections import defaultdict

from rich import box
from rich.bar import Bar
from rich.console import Console
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from cloud_janitor.checks import LABELS
from cloud_janitor.models import Finding
from cloud_janitor.scanner import ScanResult

CSV_FIELDS = [
    "check",
    "resource_type",
    "resource_id",
    "name",
    "region",
    "monthly_cost",
    "reason",
    "action",
]


def _short_id(resource_id: str) -> str:
    """Shorten an ARN to the part after the resource type, which is what people recognise."""
    if resource_id.startswith("arn:") and "/" in resource_id:
        return resource_id.split("/", 1)[1]
    return resource_id


def _money(value: float) -> str:
    return f"${value:,.2f}"


def _by_check(result: ScanResult) -> dict[str, tuple[int, float]]:
    totals: dict[str, list[float]] = defaultdict(lambda: [0, 0.0])
    for f in result.findings:
        totals[f.check][0] += 1
        totals[f.check][1] += f.monthly_cost
    ranked = sorted(totals.items(), key=lambda item: -item[1][1])
    return {check: (int(count), round(cost, 2)) for check, (count, cost) in ranked}


def _cost_style(monthly: float) -> str:
    """Colour a cost by size so the expensive rows stand out at a glance."""
    if monthly >= 30:
        return "bold red"
    if monthly >= 10:
        return "bold yellow"
    return "bold"


def _cost_color(monthly: float) -> str:
    return _cost_style(monthly).replace("bold", "").strip() or "white"


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def thresholds(result: ScanResult) -> str:
    """One line stating the age and lookback limits this scan used."""
    ctx = result.context
    if ctx is None:
        return ""
    return (
        f"Idle means no traffic in {ctx.idle_days} days. Snapshots older than "
        f"{ctx.snapshot_age_days} days, instances stopped {ctx.stopped_days}+ days, "
        f"uploads older than {ctx.upload_age_days} days."
    )


def _settings(result: ScanResult) -> dict:
    ctx = result.context
    if ctx is None:
        return {}
    return {
        "idle_days": ctx.idle_days,
        "snapshot_age_days": ctx.snapshot_age_days,
        "stopped_days": ctx.stopped_days,
        "upload_age_days": ctx.upload_age_days,
        "min_cost": result.min_cost,
        "regions": result.regions,
        "checks": result.checks,
    }


def hidden_note(result: ScanResult) -> str:
    """One line on findings left out by --min-cost, or an empty string if none were."""
    hidden = result.hidden
    if not hidden:
        return ""
    cost = sum(f.monthly_cost for f in hidden)
    return (
        f"{_plural(len(hidden), 'smaller finding')} under {_money(result.min_cost)}/mo "
        f"not listed, worth {_money(cost)}/mo together. Show them with --min-cost 0."
    )


def _resource_cell(f: Finding) -> Text:
    """Human name first when there is one, then the type and the AWS id."""
    cell = Text()
    short_id = _short_id(f.resource_id)
    has_name = f.name and f.name != f.resource_id
    cell.append(f.name if has_name else short_id, style="bold")
    cell.append(f"\n{f.resource_type}", style="cyan")
    if has_name:
        cell.append(f"  {short_id}", style="dim")
    return cell


def _breakdown(result: ScanResult) -> Table:
    """One row per check with a bar sized by its share of the cost."""
    groups = _by_check(result)
    largest = max(cost for _, cost in groups.values())
    grid = Table.grid(padding=(0, 2))
    grid.add_column(no_wrap=True)
    grid.add_column(width=30)
    grid.add_column(justify="right", no_wrap=True)
    grid.add_column(justify="right", style="dim", no_wrap=True)
    for check, (count, cost) in groups.items():
        grid.add_row(
            LABELS[check],
            Bar(size=largest, begin=0, end=cost, width=30, color=_cost_color(cost)),
            Text(_money(cost), style=_cost_style(cost)),
            str(count),
        )
    return grid


def _cost_cell(f: Finding) -> Text:
    """The monthly cost, plus the coming charge underneath when one is projected."""
    cell = Text(_money(f.monthly_cost), style=_cost_style(f.monthly_cost))
    if f.at_stake > f.monthly_cost:
        cell.append(f"\n{_money(f.at_stake)} soon", style="yellow")
    return cell


def _findings(result: ScanResult) -> Table:
    table = Table(
        box=box.SIMPLE_HEAD,
        show_edge=False,
        header_style="bold dim",
        leading=1,
        pad_edge=False,
    )
    table.add_column("$/mo", justify="right", no_wrap=True)
    table.add_column("Resource", min_width=24)
    table.add_column("Region", style="dim", no_wrap=True)
    table.add_column("Why it was flagged", ratio=3)
    table.add_column("What to do", style="green", ratio=2)
    for f in result.shown:
        table.add_row(
            _cost_cell(f),
            _resource_cell(f),
            f.region,
            f.reason,
            f.action,
        )
    return table


def render_table(result: ScanResult, console: Console) -> None:
    """Answer first: the total, then where it goes, then every finding."""
    scope = (
        f"{_plural(len(result.regions), 'region')} scanned, "
        f"{_plural(len(result.checks), 'check')} run"
    )
    console.print()
    console.print(f"[bold]cloud-janitor[/]  [dim]{scope}[/]")
    if result.context is not None:
        console.print(f"[dim]{thresholds(result)}[/]")
    console.print()

    if not result.findings and result.errors:
        console.print("[bold]No findings[/] in the checks that ran. Some checks were skipped.")
    elif not result.findings:
        console.print("[bold green]✓ Nothing to clean up.[/] No idle or orphaned resources found.")
    else:
        console.print(
            f"[bold red]{_money(result.total_monthly)}[/][bold] a month[/] "
            f"[dim]({_money(result.total_monthly * 12)} a year)[/]"
        )
        console.print(f"spent on {_plural(len(result.findings), 'idle or orphaned resource')}")
        console.print()
        console.print(Rule("Where it goes", align="left", style="dim"))
        console.print(_breakdown(result))
        console.print()
        title = "Findings, most expensive first"
        if result.min_cost:
            title += f", {_money(result.min_cost)}/mo and up"
        console.print(Rule(title, align="left", style="dim"))
        if result.shown:
            console.print(_findings(result))
        else:
            console.print(f"[dim]None worth {_money(result.min_cost)}/mo or more.[/]")
        console.print()
        if result.hidden:
            console.print(f"[dim]{hidden_note(result)}[/]")
        console.print(
            "[dim]Export with --format markdown|csv|json. Fail a CI job with --fail-over <usd>.[/]"
        )

    if result.errors:
        console.print()
        console.print(Rule("Skipped", align="left", style="yellow"))
        for err in result.errors:
            console.print(f"[yellow]{err.check}[/] in {err.region}  [dim]{err.message}[/]")
    console.print()


def render_json(result: ScanResult) -> str:
    return json.dumps(
        {
            "total_monthly_cost": result.total_monthly,
            "settings": _settings(result),
            "findings": [f.to_dict() for f in result.shown],
            "hidden": {
                "count": len(result.hidden),
                "monthly_cost": round(sum(f.monthly_cost for f in result.hidden), 2),
            },
            "errors": [vars(e) for e in result.errors],
        },
        indent=2,
        default=str,
    )


def render_csv(result: ScanResult) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for f in result.shown:
        writer.writerow(f.to_dict())
    return buffer.getvalue()


def render_markdown(result: ScanResult) -> str:
    """Markdown suited to a GitHub issue, PR comment, or wiki page."""
    lines = [
        "## cloud-janitor report",
        "",
        f"**Estimated waste: {_money(result.total_monthly)}/month "
        f"({_money(result.total_monthly * 12)}/year)** across {len(result.findings)} resources.",
        "",
    ]
    if result.context is not None:
        lines += [f"_{thresholds(result)}_", ""]
    if result.shown:
        lines += [
            "| $/month | Type | Resource | Region | Why | Action |",
            "|---:|---|---|---|---|---|",
        ]
        for f in result.shown:
            resource = f"`{f.resource_id}`" + (f" ({f.name})" if f.name else "")
            lines.append(
                f"| {_money(f.monthly_cost)} | {f.resource_type} | {resource} | {f.region} "
                f"| {f.reason} | {f.action} |"
            )
    if result.hidden:
        lines += ["", f"_{hidden_note(result)}_"]
    if result.errors:
        lines += ["", "### Skipped checks", ""]
        lines += [f"- `{e.check}` in {e.region}: {e.message}" for e in result.errors]
    return "\n".join(lines) + "\n"
