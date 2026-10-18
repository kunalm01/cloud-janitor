import json

import pytest
from botocore.exceptions import ClientError
from click.testing import CliRunner

from cloud_janitor import checks
from cloud_janitor.cli import main
from cloud_janitor.models import ScanContext
from cloud_janitor.scanner import scan
from tests.conftest import REGION


@pytest.fixture
def waste(ec2):
    """One unattached 100 GiB gp2 volume ($10) and one loose Elastic IP ($3.65)."""
    ec2.create_volume(AvailabilityZone=f"{REGION}a", Size=100, VolumeType="gp2")
    ec2.allocate_address(Domain="vpc")


def test_scan_sorts_by_cost_and_totals(aws, waste):
    result = scan(aws, [REGION], list(checks.CHECKS), ScanContext(region=""))

    assert [f.check for f in result.findings] == ["ebs-unattached", "eip-unassociated"]
    assert result.total_monthly == 13.65
    assert result.errors == []


def test_scan_covers_every_requested_region(aws, ec2):
    aws.client("ec2", region_name="eu-west-1").allocate_address(Domain="vpc")
    ec2.allocate_address(Domain="vpc")

    result = scan(aws, [REGION, "eu-west-1"], ["eip-unassociated"], ScanContext(region=""))

    assert sorted(f.region for f in result.findings) == ["eu-west-1", REGION]


def test_failing_check_is_reported_and_scan_continues(aws, waste, monkeypatch):
    def denied(_clients, _ctx):
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "not allowed"}}, "DescribeNatGateways"
        )

    monkeypatch.setitem(checks.CHECKS, "nat-idle", denied)
    result = scan(aws, [REGION], list(checks.CHECKS), ScanContext(region=""))

    assert len(result.findings) == 2
    assert [(e.check, e.message) for e in result.errors] == [
        ("nat-idle", "AccessDenied: not allowed")
    ]


def _run(*args):
    return CliRunner().invoke(main, ["--region", REGION, *args])


def test_cli_json_output(aws, waste):
    result = _run("--format", "json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["total_monthly_cost"] == 13.65
    assert len(payload["findings"]) == 2


def test_cli_csv_and_markdown(aws, waste):
    csv_out = _run("--format", "csv").output
    md_out = _run("--format", "markdown").output

    assert csv_out.splitlines()[0].startswith("check,resource_type,resource_id")
    assert len(csv_out.strip().splitlines()) == 3
    assert "**Estimated waste: $13.65/month ($163.80/year)**" in md_out


def test_cli_table_output(aws, waste):
    result = _run()

    assert result.exit_code == 0
    assert "$13.65 a month" in result.output
    assert "Unattached volumes" in result.output
    assert "Unused Elastic IPs" in result.output


def test_cli_fail_over_sets_exit_code(aws, waste):
    assert _run("--fail-over", "10", "-f", "json").exit_code == 1
    assert _run("--fail-over", "100", "-f", "json").exit_code == 0


def test_cli_check_and_exclude_filters(aws, waste):
    only_eip = json.loads(_run("-c", "eip-unassociated", "-f", "json").output)
    no_eip = json.loads(_run("--exclude", "eip-unassociated", "-f", "json").output)

    assert {f["check"] for f in only_eip["findings"]} == {"eip-unassociated"}
    assert {f["check"] for f in no_eip["findings"]} == {"ebs-unattached"}


def test_cli_rejects_excluding_everything(aws):
    args = [a for c in checks.CHECKS for a in ("--exclude", c)]
    result = _run(*args)

    assert result.exit_code == 2
    assert "nothing to run" in result.output


def test_cli_clean_account(aws):
    result = _run()

    assert result.exit_code == 0
    assert "Nothing to clean up" in result.output


def test_cli_list_checks():
    result = CliRunner().invoke(main, ["--list-checks"])

    assert result.exit_code == 0
    assert all(check in result.output for check in checks.CHECKS)
