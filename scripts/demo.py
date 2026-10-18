"""Render docs/demo.svg: a real cloud-janitor scan of a simulated AWS account.

The account is built in memory with moto, so this needs no credentials and touches nothing
real. The scan clock is moved forward so age-based checks have something to report.

moto does not implement two read APIs, so the demo stands in for them: RDS engine support
dates use AWS's published MySQL 8.0 dates, and RDS prices fall back to the built-in estimate
as they would for a caller without pricing:GetProducts. S3 uploads are left out because moto
stamps every upload with a fixed date from 2010.

    pip install -e '.[dev]'
    python scripts/demo.py
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
    os.environ[key] = "demo"
os.environ.pop("AWS_PROFILE", None)

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402
from rich.console import Console  # noqa: E402

from cloud_janitor import catalog  # noqa: E402
from cloud_janitor.checks import CHECKS  # noqa: E402
from cloud_janitor.models import ScanContext  # noqa: E402
from cloud_janitor.report import render_table  # noqa: E402
from cloud_janitor.scanner import scan  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "docs" / "demo.svg"
REGIONS = ["us-east-1", "eu-west-1"]
SNAPSHOT_NOTE = "pre-migration backup"
SKIPPED_CHECKS = {"s3-incomplete-uploads"}
MYSQL_80_SUPPORT = {
    "open-source-rds-standard-support": (
        datetime(2018, 10, 23, tzinfo=timezone.utc),
        datetime(2026, 7, 31, tzinfo=timezone.utc),
    ),
    "open-source-rds-extended-support": (
        datetime(2026, 8, 1, tzinfo=timezone.utc),
        datetime(2029, 7, 31, tzinfo=timezone.utc),
    ),
}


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

    rds = session.client("rds", region_name="us-east-1")
    login = {"MasterUsername": "admin", "MasterUserPassword": "demo-password-only"}

    # The main database, still on MySQL 8.0 after standard support ended.
    rds.create_db_instance(
        DBInstanceIdentifier="orders-db",
        DBInstanceClass="db.r6g.xlarge",
        Engine="mysql",
        EngineVersion="8.0.40",
        AllocatedStorage=500,
        StorageType="gp3",
        **login,
    )
    # A reporting replica nobody has connected to since the dashboards moved.
    rds.create_db_instance(
        DBInstanceIdentifier="analytics-replica",
        DBInstanceClass="db.m6g.large",
        Engine="postgres",
        EngineVersion="16.4",
        AllocatedStorage=200,
        StorageType="gp3",
        **login,
    )
    # A QA database stopped between test cycles.
    rds.create_db_instance(
        DBInstanceIdentifier="qa-db",
        DBInstanceClass="db.t3.medium",
        Engine="mariadb",
        EngineVersion="10.11.8",
        AllocatedStorage=300,
        StorageType="gp2",
        **login,
    )
    rds.stop_db_instance(DBInstanceIdentifier="qa-db")
    # A final snapshot kept after the old CMS database was deleted.
    rds.create_db_instance(
        DBInstanceIdentifier="cms-legacy",
        DBInstanceClass="db.t3.large",
        Engine="postgres",
        AllocatedStorage=400,
        **login,
    )
    rds.create_db_snapshot(DBInstanceIdentifier="cms-legacy", DBSnapshotIdentifier="cms-final")
    rds.delete_db_instance(DBInstanceIdentifier="cms-legacy", SkipFinalSnapshot=True)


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
        # The main database is busy, so it must not look idle.
        session.client("cloudwatch", region_name="us-east-1").put_metric_data(
            Namespace="AWS/RDS",
            MetricData=[
                {
                    "MetricName": "DatabaseConnections",
                    "Dimensions": [{"Name": "DBInstanceIdentifier", "Value": "orders-db"}],
                    "Timestamp": base.now - timedelta(days=1),
                    "Value": 42.0,
                }
            ],
        )
        catalog.support_lifecycle = lambda _clients, engine, major: (
            MYSQL_80_SUPPORT if (engine, major) == ("mysql", "8.0") else {}
        )
        checks = [c for c in CHECKS if c not in SKIPPED_CHECKS]
        result = scan(session, REGIONS, checks, base)
        result.findings = only_demo_snapshots(result.findings, session)
        result.min_cost = 5.0  # the CLI default

    console = Console(
        record=True, width=132, force_terminal=True, color_system="truecolor", highlight=False
    )
    console.print(
        "[bold green]$[/] cloud-janitor -r us-east-1 -r eu-west-1 --exclude s3-incomplete-uploads"
    )
    render_table(result, console)
    OUT.parent.mkdir(exist_ok=True)
    console.save_svg(str(OUT), title="cloud-janitor")
    print(f"Wrote {OUT} ({len(result.findings)} findings, ${result.total_monthly}/month)")


if __name__ == "__main__":
    main()
