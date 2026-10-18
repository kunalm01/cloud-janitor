"""Checks for EC2 instances."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from cloud_janitor import pricing
from cloud_janitor.aws import RegionClients, paginate
from cloud_janitor.models import Finding, ScanContext, name_tag

# EC2 records the stop time only inside a free-text reason, e.g.
# "User initiated (2024-03-01 10:15:42 GMT)".
_STOP_TIME = re.compile(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def stopped_since(reason: str) -> datetime | None:
    """Parse the stop time out of an instance's StateTransitionReason, if present."""
    match = _STOP_TIME.search(reason or "")
    if not match:
        return None
    return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def stopped_instances(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """Instances stopped for more than `stopped_days` days.

    A stopped instance has no compute charge, but its EBS volumes and any public IPv4 address
    on it are still billed. That ongoing charge is the cost reported here.
    """
    ec2 = clients("ec2")
    filters = [{"Name": "instance-state-name", "Values": ["stopped"]}]
    instances = [
        inst
        for reservation in paginate(ec2, "describe_instances", "Reservations", Filters=filters)
        for inst in reservation["Instances"]
    ]
    if not instances:
        return []

    volume_ids = [
        m["Ebs"]["VolumeId"]
        for inst in instances
        for m in inst.get("BlockDeviceMappings", [])
        if "Ebs" in m
    ]
    volumes = {}
    if volume_ids:
        by_id = [{"Name": "volume-id", "Values": volume_ids}]
        for vol in paginate(ec2, "describe_volumes", "Volumes", Filters=by_id):
            volumes[vol["VolumeId"]] = vol

    elastic_ips = {
        addr["InstanceId"]
        for addr in ec2.describe_addresses().get("Addresses", [])
        if addr.get("InstanceId")
    }

    findings = []
    for inst in instances:
        since = stopped_since(inst.get("StateTransitionReason", ""))
        if since is None or (ctx.now - since).days < ctx.stopped_days:
            continue

        storage_cost = 0.0
        total_gb = 0
        for mapping in inst.get("BlockDeviceMappings", []):
            vol = volumes.get(mapping.get("Ebs", {}).get("VolumeId"))
            if vol:
                total_gb += vol["Size"]
                storage_cost += pricing.ebs_volume_monthly(
                    vol["VolumeType"], vol["Size"], vol.get("Iops", 0), vol.get("Throughput", 0)
                )
        ip_cost = (
            pricing.hourly_to_monthly(pricing.PUBLIC_IPV4_HOUR)
            if inst["InstanceId"] in elastic_ips
            else 0.0
        )
        days = (ctx.now - since).days
        findings.append(
            Finding(
                check="ec2-stopped",
                resource_type="EC2 instance",
                resource_id=inst["InstanceId"],
                name=name_tag(inst.get("Tags")),
                region=ctx.region,
                monthly_cost=round(storage_cost + ip_cost, 2),
                reason=f"{inst['InstanceType']} stopped for {days} days. Still billed for "
                f"{total_gb} GiB of EBS" + (" and an Elastic IP" if ip_cost else ""),
                action="Create an AMI, then terminate it",
                details={"instance_type": inst["InstanceType"], "stopped_days": days},
            )
        )
    return findings
