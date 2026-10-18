import json

import pytest
from botocore.exceptions import ClientError
from click.testing import CliRunner

from cloud_janitor import checks
from cloud_janitor.cli import ScanProgress, main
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
    result = _run("--format", "json", "--min-cost", "0")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["total_monthly_cost"] == 13.65
    assert len(payload["findings"]) == 2


def test_cli_csv_and_markdown(aws, waste):
    csv_out = _run("--format", "csv", "--min-cost", "0").output
    md_out = _run("--format", "markdown", "--min-cost", "0").output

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
    only_eip = json.loads(_run("-c", "eip-unassociated", "-f", "json", "--min-cost", "0").output)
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


def test_cli_all_regions_scans_every_enabled_region(aws):
    result = CliRunner().invoke(main, ["--all-regions", "-c", "eip-unassociated", "-f", "json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["findings"] == []


def test_cli_writes_report_to_file(aws, waste, tmp_path):
    out = tmp_path / "report.md"

    result = _run("-f", "markdown", "-o", str(out))

    assert result.exit_code == 0
    assert "$13.65/month" in out.read_text()


def test_cli_without_credentials_exits_with_a_clear_message(monkeypatch, tmp_path):
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

    result = _run()

    assert result.exit_code == 2
    assert "No AWS credentials found" in result.output


def test_cli_without_region_asks_for_one(aws, monkeypatch, tmp_path):
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))

    result = CliRunner().invoke(main, [])

    assert result.exit_code == 2
    assert "No region configured" in result.output


def test_cli_fails_when_every_check_fails(aws, monkeypatch):
    def denied(_clients, _ctx):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "Describe")

    for check_id in checks.CHECKS:
        monkeypatch.setitem(checks.CHECKS, check_id, denied)

    result = _run()

    assert result.exit_code == 2
    assert "Every check failed" in result.output
    assert "Nothing to clean up" not in result.output


def test_cli_partial_failure_does_not_claim_a_clean_account(aws, monkeypatch):
    def denied(_clients, _ctx):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "Describe")

    monkeypatch.setitem(checks.CHECKS, "nat-idle", denied)

    result = _run()

    assert result.exit_code == 0
    assert "Nothing to clean up" not in result.output
    assert "Some checks were skipped" in result.output
    assert "nat-idle" in result.output


@pytest.mark.parametrize("args", [["--idle-days", "0"], ["--fail-over", "-1"]])
def test_cli_rejects_invalid_thresholds(aws, args):
    assert _run(*args).exit_code == 2


def test_cli_lookback_window_is_configurable(aws, waste):
    payload = json.loads(_run("-d", "60", "--upload-age", "14", "-f", "json").output)

    assert payload["settings"]["idle_days"] == 60
    assert payload["settings"]["upload_age_days"] == 14
    assert payload["settings"]["regions"] == [REGION]


def test_cli_lookback_reaches_the_idle_checks(aws, ec2):
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnet = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.1.0/24")["Subnet"]["SubnetId"]
    alloc = ec2.allocate_address(Domain="vpc")["AllocationId"]
    ec2.create_nat_gateway(SubnetId=subnet, AllocationId=alloc)

    payload = json.loads(_run("-c", "nat-idle", "--idle-days", "30", "-f", "json").output)

    assert payload["findings"][0]["reason"] == "Sent no traffic in the last 30 days"


def test_table_and_markdown_state_the_thresholds(aws, waste):
    table = _run("-d", "45").output
    markdown = _run("-d", "45", "-f", "markdown").output

    assert "Idle means no traffic in 45 days" in table
    assert "Idle means no traffic in 45 days" in markdown


@pytest.mark.parametrize("days", ["0", "456"])
def test_cli_rejects_lookback_outside_cloudwatch_retention(aws, days):
    assert _run("-d", days).exit_code == 2


def test_scan_reports_every_check_starting_and_finishing(aws, waste):
    events = []

    scan(
        aws,
        [REGION, "eu-west-1"],
        ["ebs-unattached", "eip-unassociated"],
        ScanContext(region=""),
        on_progress=lambda region, check, found: events.append((region, check, found)),
    )

    for region in (REGION, "eu-west-1"):
        for check in ("ebs-unattached", "eip-unassociated"):
            assert (region, check, None) in events
    finished = {(r, c): n for r, c, n in events if n is not None}
    assert finished[(REGION, "ebs-unattached")] == 1
    assert finished[("eu-west-1", "ebs-unattached")] == 0
    assert len(finished) == 4


class _FakeStatus:
    def __init__(self):
        self.text = ""

    def update(self, text):
        self.text = text


def test_progress_line_names_the_running_check_and_counts():
    status = _FakeStatus()
    progress = ScanProgress(status, [REGION, "eu-west-1"], ["rds-idle", "nat-idle"])

    progress(REGION, "rds-idle", None)
    assert "Idle databases" in status.text
    assert REGION in status.text
    assert "0/4" in status.text

    progress(REGION, "rds-idle", 2)
    progress(REGION, "nat-idle", None)
    progress(REGION, "nat-idle", 1)

    assert "2/4" in status.text
    assert "1 region left" in status.text
    assert "3 findings so far" in status.text


def test_progress_line_with_one_finding_uses_singular():
    status = _FakeStatus()
    progress = ScanProgress(status, [REGION], ["eip-unassociated"])

    progress(REGION, "eip-unassociated", 1)

    assert "1 finding so far" in status.text
    assert "0 regions left" in status.text


def test_default_min_cost_hides_small_findings_but_keeps_them_in_totals(aws, waste):
    payload = json.loads(_run("-f", "json").output)

    assert [f["check"] for f in payload["findings"]] == ["ebs-unattached"]
    assert payload["hidden"] == {"count": 1, "monthly_cost": 3.65}
    assert payload["total_monthly_cost"] == 13.65
    assert payload["settings"]["min_cost"] == 5.0


def test_table_lists_only_big_findings_and_says_what_it_hid(aws, waste):
    output = _run().output

    assert "$13.65 a month" in output
    assert "Unused Elastic IPs" in output  # still in the cost breakdown
    assert "eipalloc-" not in output  # but not listed as a finding
    assert "1 smaller finding under $5.00/mo not listed, worth $3.65/mo together" in output
    assert "--min-cost 0" in output


def test_min_cost_zero_lists_everything(aws, waste):
    output = _run("--min-cost", "0").output

    assert "eipalloc-" in output
    assert "smaller finding" not in output


def test_min_cost_above_every_finding_says_so(aws, waste):
    output = _run("--min-cost", "100").output

    assert "None worth $100.00/mo or more." in output
    assert "2 smaller findings under $100.00/mo not listed, worth $13.65/mo" in output


def test_markdown_and_csv_respect_min_cost(aws, waste):
    md_out = _run("-f", "markdown").output
    csv_out = _run("-f", "csv").output

    assert "eipalloc-" not in md_out
    assert "1 smaller finding under $5.00/mo not listed" in md_out
    assert len(csv_out.strip().splitlines()) == 2


def test_fail_over_counts_hidden_findings(aws, waste):
    assert _run("--fail-over", "12", "-f", "json").exit_code == 1


def test_upcoming_charge_is_kept_by_its_projected_amount():
    from cloud_janitor.models import Finding
    from cloud_janitor.scanner import ScanResult

    warning = Finding(
        check="rds-extended-support",
        resource_type="RDS instance",
        resource_id="orders-db",
        region=REGION,
        monthly_cost=0.0,
        reason="leaves standard support soon",
        action="Upgrade",
        details={"projected_monthly": 146.0},
    )
    result = ScanResult(findings=[warning], min_cost=5.0)

    assert result.shown == [warning]
    assert warning.at_stake == 146.0


def test_upcoming_charge_shows_under_its_zero_cost(aws, monkeypatch):
    from cloud_janitor.models import Finding

    def warning(_clients, ctx):
        return [
            Finding(
                check="rds-extended-support",
                resource_type="RDS instance",
                resource_id="orders-db",
                region=ctx.region,
                monthly_cost=0.0,
                reason="leaves standard support soon",
                action="Upgrade",
                details={"projected_monthly": 146.0},
            )
        ]

    monkeypatch.setitem(checks.CHECKS, "rds-extended-support", warning)
    output = _run("-c", "rds-extended-support").output

    assert "orders-db" in output
    assert "$146.00 soon" in output
