from dataclasses import replace
from datetime import datetime, timedelta, timezone

from cloud_janitor.checks import elb
from tests.conftest import REGION


def _subnets(ec2):
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    return [
        ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{i}.0/24", AvailabilityZone=f"{REGION}{az}")[
            "Subnet"
        ]["SubnetId"]
        for i, az in enumerate("ab", start=1)
    ]


def _alb(aws, ec2, name="idle-alb"):
    lb = aws.client("elbv2", region_name=REGION).create_load_balancer(
        Name=name, Subnets=_subnets(ec2), Type="application"
    )["LoadBalancers"][0]
    return lb["LoadBalancerArn"]


def _classic(aws, name="legacy-elb"):
    aws.client("elb", region_name=REGION).create_load_balancer(
        LoadBalancerName=name,
        Listeners=[{"Protocol": "HTTP", "LoadBalancerPort": 80, "InstancePort": 80}],
        AvailabilityZones=[f"{REGION}a"],
    )
    return name


def test_flags_idle_application_and_classic_load_balancers(aws, ec2, clients, ctx):
    arn = _alb(aws, ec2)
    classic = _classic(aws)

    by_id = {f.resource_id: f for f in elb.idle_load_balancers(clients, ctx)}

    assert by_id[arn].resource_type == "Application LB"
    assert by_id[arn].monthly_cost == 16.43
    assert by_id[classic].resource_type == "Classic LB"
    assert by_id[classic].monthly_cost == 18.25


def test_ignores_load_balancer_with_requests(aws, ec2, clients, ctx):
    arn = _alb(aws, ec2)
    aws.client("cloudwatch", region_name=REGION).put_metric_data(
        Namespace="AWS/ApplicationELB",
        MetricData=[
            {
                "MetricName": "RequestCount",
                "Dimensions": [
                    {"Name": "LoadBalancer", "Value": arn.split(":loadbalancer/", 1)[1]}
                ],
                "Timestamp": datetime.now(timezone.utc),
                "Value": 42.0,
            }
        ],
    )

    soon = replace(ctx, now=datetime.now(timezone.utc) + timedelta(minutes=1))
    assert elb.idle_load_balancers(clients, soon) == []
