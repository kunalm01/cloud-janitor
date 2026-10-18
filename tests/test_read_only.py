"""cloud-janitor must never change an AWS account. These tests hold it to that."""

import json
from pathlib import Path

import pytest

from cloud_janitor import checks
from cloud_janitor.aws import (
    ALLOWED_OPERATIONS,
    ReadOnlyViolation,
    enabled_regions,
    iam_actions,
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
    with pytest.raises(ReadOnlyViolation, match="does not use the sqs API"):
        clients("sqs")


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
    aws.client("rds", region_name=REGION).create_db_instance(
        DBInstanceIdentifier="idle-db",
        DBInstanceClass="db.t3.micro",
        Engine="postgres",
        AllocatedStorage=20,
        MasterUsername="admin",
        MasterUserPassword="not-a-real-password",
    )
    s3 = aws.client("s3", region_name=REGION)
    s3.create_bucket(Bucket="uploads-bucket")
    upload = s3.create_multipart_upload(Bucket="uploads-bucket", Key="big.bin")["UploadId"]
    s3.upload_part(
        Bucket="uploads-bucket", Key="big.bin", UploadId=upload, PartNumber=1, Body=b"x" * 1024
    )

    called: set[tuple[str, str]] = set()

    def record(model, **_):
        called.add((model.service_model.service_name, model.name))

    aws.events.register("before-call", record)
    enabled_regions(aws)
    scan(aws, [REGION], list(checks.CHECKS), ScanContext(region=""))

    # moto has no lifecycle API, and instance types are only looked up for an RDS version
    # near end of support. tests/test_catalog.py exercises both against stubbed responses.
    covered_elsewhere = {("rds", "DescribeDBMajorEngineVersions"), ("ec2", "DescribeInstanceTypes")}
    allowed = {(s, op) for s, ops in ALLOWED_OPERATIONS.items() for op in ops}
    assert called == allowed - covered_elsewhere


def test_iam_policy_matches_the_allowlist_exactly():
    statements = json.loads(POLICY.read_text())["Statement"]
    granted = {action for s in statements if s["Effect"] == "Allow" for action in s["Action"]}
    assert granted == iam_actions()
    assert all(s["Effect"] == "Allow" for s in statements)
