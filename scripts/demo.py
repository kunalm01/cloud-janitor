"""Render docs/demo.svg: a real cloud-janitor scan of a simulated AWS account.

The account is built in memory with moto, so this needs no credentials and touches nothing
real. The scan clock is moved forward so age-based checks have something to report.

    pip install -e '.[dev]'
    python scripts/demo.py
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
    os.environ[key] = "demo"
os.environ.pop("AWS_PROFILE", None)

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402
from rich.console import Console  # noqa: E402

from cloud_janitor.checks import CHECKS  # noqa: E402
from cloud_janitor.models import ScanContext  # noqa: E402
from cloud_janitor.report import render_table  # noqa: E402
from cloud_janitor.scanner import scan  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "docs" / "demo.svg"
REGIONS = ["us-east-1", "eu-west-1"]
SNAPSHOT_NOTE = "pre-migration backup"


def _tags(resource_type: str, name: str) -> list[dict]:
    return [{"ResourceType": resource_type, "Tags": [{"Key": "Name", "Value": name}]}]


def _instance(ec2, ami: str, name: str, instance_type: str, **kwargs) -> str:
    return ec2.run_instances(
        ImageId=ami,
        MinCount=1,
        MaxCount=1,
        InstanceType=instance_type,
        TagSpecifications=_tags("instance", name),
        **kwargs,
    )["Instances"][0]["InstanceId"]


def _subnet(ec2, vpc: str, cidr: str, az: str) -> str:
    return ec2.create_subnet(VpcId=vpc, CidrBlock=cidr, AvailabilityZone=az)["Subnet"]["SubnetId"]


def build_account(session: boto3.session.Session) -> None:
    """Create the kind of leftovers most long-lived AWS accounts collect."""
    use1 = session.client("ec2", region_name="us-east-1")
    euw1 = session.client("ec2", region_name="eu-west-1")
    ami = use1.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]

    # Volumes left behind after their instances were terminated.
    use1.create_volume(
        AvailabilityZone="us-east-1a",
        Size=500,
        VolumeType="gp3",
        TagSpecifications=_tags("volume", "old-elasticsearch-data"),
    )
    euw1.create_volume(
        AvailabilityZone="eu-west-1a",
        Size=200,
        VolumeType="io2",
        Iops=1000,
        TagSpecifications=_tags("volume", "perf-test-scratch"),
    )

    # A production server whose data volume is still gp2.
    web = _instance(use1, ami, "web-prod-1", "m5.xlarge")
    data = use1.create_volume(
        AvailabilityZone="us-east-1a",
        Size=1000,
        VolumeType="gp2",
        TagSpecifications=_tags("volume", "web-prod-1-data"),
    )["VolumeId"]
    use1.attach_volume(VolumeId=data, InstanceId=web, Device="/dev/sdf")

    # A build server stopped "temporarily", still holding a big disk and an Elastic IP.
    root = {"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 300, "VolumeType": "gp2"}}
    jenkins = _instance(use1, ami, "jenkins-legacy", "c5.2xlarge", BlockDeviceMappings=[root])
    alloc = use1.allocate_address(Domain="vpc")["AllocationId"]
    use1.associate_address(AllocationId=alloc, InstanceId=jenkins)
    use1.stop_instances(InstanceIds=[jenkins])

    # Backups of a database volume that was deleted long ago.
    for _ in range(2):
        vol = use1.create_volume(AvailabilityZone="us-east-1a", Size=750)["VolumeId"]
        use1.create_snapshot(VolumeId=vol, Description=SNAPSHOT_NOTE)
        use1.delete_volume(VolumeId=vol)

    # Elastic IPs nobody released.
    use1.allocate_address(Domain="vpc")
    euw1.allocate_address(Domain="vpc")

    # A staging VPC that no longer runs anything, with its NAT gateway and ALB still up.
    vpc = euw1.create_vpc(CidrBlock="10.20.0.0/16")["Vpc"]["VpcId"]
    subnet_a = _subnet(euw1, vpc, "10.20.1.0/24", "eu-west-1a")
    subnet_b = _subnet(euw1, vpc, "10.20.2.0/24", "eu-west-1b")
    nat_eip = euw1.allocate_address(Domain="vpc")["AllocationId"]
    euw1.create_nat_gateway(
        SubnetId=subnet_a,
        AllocationId=nat_eip,
        TagSpecifications=_tags("natgateway", "staging-nat"),
    )
    session.client("elbv2", region_name="eu-west-1").create_load_balancer(
        Name="staging-api-alb", Subnets=[subnet_a, subnet_b], Type="application"
    )

    # A classic load balancer for a service retired years ago.
    session.client("elb", region_name="us-east-1").create_load_balancer(
        LoadBalancerName="legacy-checkout",
        Listeners=[{"Protocol": "HTTP", "LoadBalancerPort": 80, "InstancePort": 8080}],
        AvailabilityZones=["us-east-1a"],
    )


def only_demo_snapshots(findings, session):
    """Drop snapshots that moto pre-creates for its sample AMIs, keeping only ours."""
    ours = set()
    for region in REGIONS:
        ec2 = session.client("ec2", region_name=region)
        filters = [{"Name": "description", "Values": [SNAPSHOT_NOTE]}]
        ours |= {s["SnapshotId"] for s in ec2.describe_snapshots(Filters=filters)["Snapshots"]}
    return [f for f in findings if f.check != "snapshot-orphaned" or f.resource_id in ours]


def main() -> None:
    with mock_aws():
        session = boto3.session.Session(region_name="us-east-1")
        build_account(session)
        base = ScanContext(region="")
        base = replace(base, now=base.now + timedelta(days=210))
        result = scan(session, REGIONS, list(CHECKS), base)
        result.findings = only_demo_snapshots(result.findings, session)

    console = Console(
        record=True, width=132, force_terminal=True, color_system="truecolor", highlight=False
    )
    console.print("[bold green]$[/] cloud-janitor --region us-east-1 --region eu-west-1")
    render_table(result, console)
    OUT.parent.mkdir(exist_ok=True)
    console.save_svg(str(OUT), title="cloud-janitor")
    print(f"Wrote {OUT} ({len(result.findings)} findings, ${result.total_monthly}/month)")


if __name__ == "__main__":
    main()
