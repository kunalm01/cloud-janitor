"""cloud-janitor must never change an AWS account. These tests hold it to that."""

import json
from pathlib import Path

import pytest

from cloud_janitor import checks
from cloud_janitor.aws import (
    ALLOWED_OPERATIONS,
    IAM_PREFIX,
    ReadOnlyViolation,
    enabled_regions,
)
from cloud_janitor.models import ScanContext
from cloud_janitor.scanner import scan
from tests.conftest import REGION

POLICY = Path(__file__).resolve().parent.parent / "iam-policy.json"


@pytest.mark.parametrize(
    ("service", "call"),
    [
        ("ec2", lambda c: c.delete_volume(VolumeId="vol-12345678")),
        ("ec2", lambda c: c.terminate_instances(InstanceIds=["i-12345678"])),
        ("ec2", lambda c: c.release_address(AllocationId="eipalloc-12345678")),
        ("ec2", lambda c: c.delete_snapshot(SnapshotId="snap-12345678")),
        ("ec2", lambda c: c.modify_volume(VolumeId="vol-12345678", VolumeType="gp3")),
        ("elbv2", lambda c: c.delete_load_balancer(LoadBalancerArn="arn:aws:x")),
        ("elb", lambda c: c.delete_load_balancer(LoadBalancerName="x")),
        ("cloudwatch", lambda c: c.put_metric_data(Namespace="x", MetricData=[])),
    ],
)
def test_write_operations_are_blocked_before_reaching_aws(clients, service, call):
    with pytest.raises(ReadOnlyViolation, match="only reads are allowed"):
        call(clients(service))


def test_blocked_delete_leaves_the_resource_in_place(aws, ec2, clients):
    vol = ec2.create_volume(AvailabilityZone=f"{REGION}a", Size=10)["VolumeId"]

    with pytest.raises(ReadOnlyViolation):
        clients("ec2").delete_volume(VolumeId=vol)

    assert ec2.describe_volumes(VolumeIds=[vol])["Volumes"][0]["State"] == "available"


def test_services_outside_the_allowlist_cannot_be_used(clients):
    with pytest.raises(ReadOnlyViolation, match="does not use the s3 API"):
        clients("s3")


def test_scanner_does_not_swallow_a_violation(aws, monkeypatch):
    def rogue(clients, _ctx):
        clients("ec2").delete_volume(VolumeId="vol-12345678")
        return []

    monkeypatch.setitem(checks.CHECKS, "ebs-unattached", rogue)
    with pytest.raises(ReadOnlyViolation):
        scan(aws, [REGION], ["ebs-unattached"], ScanContext(region=""))


def test_full_scan_calls_exactly_the_allowlisted_operations(aws, ec2, ami_id):
    """Every operation called is allowed, and every allowed operation is actually used."""
    ec2.create_volume(AvailabilityZone=f"{REGION}a", Size=10)
    ec2.run_instances(ImageId=ami_id, MinCount=1, MaxCount=1)
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnets = [
        ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{i}.0/24", AvailabilityZone=f"{REGION}{az}")[
            "Subnet"
        ]["SubnetId"]
        for i, az in enumerate("ab", start=1)
    ]
    ec2.create_nat_gateway(
        SubnetId=subnets[0], AllocationId=ec2.allocate_address(Domain="vpc")["AllocationId"]
    )
    aws.client("elbv2", region_name=REGION).create_load_balancer(Name="lb-a", Subnets=subnets)

    called: set[tuple[str, str]] = set()

    def record(model, **_):
        called.add((model.service_model.service_name, model.name))

    aws.events.register("before-call", record)
    enabled_regions(aws)
    scan(aws, [REGION], list(checks.CHECKS), ScanContext(region=""))

    allowed = {(s, op) for s, ops in ALLOWED_OPERATIONS.items() for op in ops}
    assert called == allowed


def test_iam_policy_matches_the_allowlist_exactly():
    statements = json.loads(POLICY.read_text())["Statement"]
    granted = {action for s in statements if s["Effect"] == "Allow" for action in s["Action"]}
    expected = {f"{IAM_PREFIX[s]}:{op}" for s, ops in ALLOWED_OPERATIONS.items() for op in ops}

    assert granted == expected
    assert all(s["Effect"] == "Allow" for s in statements)
