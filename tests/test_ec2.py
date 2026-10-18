from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from cloud_janitor.checks import ec2 as ec2_check

UTC = timezone.utc


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("User initiated (2024-03-01 10:15:42 GMT)", datetime(2024, 3, 1, 10, 15, 42, tzinfo=UTC)),
        (
            "Server.ScheduledStop (2023-12-31 23:59:59 UTC)",
            datetime(2023, 12, 31, 23, 59, 59, tzinfo=UTC),
        ),
        ("", None),
        ("Client.UserInitiatedShutdown", None),
    ],
)
def test_stopped_since_parses_transition_reason(reason, expected):
    assert ec2_check.stopped_since(reason) == expected


def _stopped_instance(ec2, ami_id, with_eip=False):
    instance_id = ec2.run_instances(
        ImageId=ami_id, MinCount=1, MaxCount=1, InstanceType="m5.large"
    )["Instances"][0]["InstanceId"]
    if with_eip:
        alloc = ec2.allocate_address(Domain="vpc")["AllocationId"]
        ec2.associate_address(AllocationId=alloc, InstanceId=instance_id)
    ec2.stop_instances(InstanceIds=[instance_id])
    return instance_id


def test_flags_long_stopped_instance_with_storage_cost(ec2, clients, ctx, ami_id):
    instance_id = _stopped_instance(ec2, ami_id)
    later = replace(ctx, now=ctx.now + timedelta(days=60))

    [finding] = ec2_check.stopped_instances(clients, later)

    assert finding.resource_id == instance_id
    assert finding.monthly_cost > 0
    assert finding.reason.startswith("m5.large stopped for")
    assert finding.details["stopped_days"] >= 59


def test_elastic_ip_on_stopped_instance_adds_to_cost(ec2, clients, ctx, ami_id):
    plain = _stopped_instance(ec2, ami_id)
    with_ip = _stopped_instance(ec2, ami_id, with_eip=True)
    later = replace(ctx, now=ctx.now + timedelta(days=60))

    by_id = {f.resource_id: f for f in ec2_check.stopped_instances(clients, later)}

    assert round(by_id[with_ip].monthly_cost - by_id[plain].monthly_cost, 2) == 3.65
    assert "Elastic IP" in by_id[with_ip].reason


def test_ignores_recently_stopped_and_running_instances(ec2, clients, ctx, ami_id):
    _stopped_instance(ec2, ami_id)
    ec2.run_instances(ImageId=ami_id, MinCount=1, MaxCount=1)

    assert ec2_check.stopped_instances(clients, ctx) == []
