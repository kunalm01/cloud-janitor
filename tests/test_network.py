from dataclasses import replace
from datetime import datetime, timedelta, timezone

from cloud_janitor.checks import network
from tests.conftest import REGION


def test_flags_unassociated_elastic_ip(ec2, clients, ctx):
    alloc = ec2.allocate_address(Domain="vpc")["AllocationId"]

    [finding] = network.unassociated_elastic_ips(clients, ctx)

    assert finding.resource_id == alloc
    assert finding.monthly_cost == 3.65


def test_ignores_associated_elastic_ip(ec2, clients, ctx, ami_id):
    instance_id = ec2.run_instances(ImageId=ami_id, MinCount=1, MaxCount=1)["Instances"][0][
        "InstanceId"
    ]
    alloc = ec2.allocate_address(Domain="vpc")["AllocationId"]
    ec2.associate_address(AllocationId=alloc, InstanceId=instance_id)

    assert network.unassociated_elastic_ips(clients, ctx) == []


def _nat_gateway(ec2):
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    subnet = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.1.0/24")["Subnet"]["SubnetId"]
    alloc = ec2.allocate_address(Domain="vpc")["AllocationId"]
    return ec2.create_nat_gateway(SubnetId=subnet, AllocationId=alloc)["NatGateway"]["NatGatewayId"]


def test_flags_nat_gateway_without_traffic(ec2, clients, ctx):
    nat_id = _nat_gateway(ec2)

    [finding] = network.idle_nat_gateways(clients, ctx)

    assert finding.resource_id == nat_id
    assert finding.monthly_cost == 32.85


def test_ignores_nat_gateway_with_traffic(aws, ec2, clients, ctx):
    nat_id = _nat_gateway(ec2)
    aws.client("cloudwatch", region_name=REGION).put_metric_data(
        Namespace="AWS/NATGateway",
        MetricData=[
            {
                "MetricName": "BytesOutToDestination",
                "Dimensions": [{"Name": "NatGatewayId", "Value": nat_id}],
                "Timestamp": datetime.now(timezone.utc),
                "Value": 1024.0,
            }
        ],
    )

    soon = replace(ctx, now=datetime.now(timezone.utc) + timedelta(minutes=1))
    assert network.idle_nat_gateways(clients, soon) == []
