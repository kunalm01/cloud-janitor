"""Checks for EBS volumes and snapshots."""

from __future__ import annotations

from datetime import timedelta

from cloud_janitor import pricing
from cloud_janitor.aws import RegionClients, paginate
from cloud_janitor.models import Finding, ScanContext, name_tag


def unattached_volumes(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """Volumes in the `available` state are attached to nothing but are billed in full."""
    findings = []
    filters = [{"Name": "status", "Values": ["available"]}]
    for vol in paginate(clients("ec2"), "describe_volumes", "Volumes", Filters=filters):
        cost = pricing.ebs_volume_monthly(
            vol["VolumeType"], vol["Size"], vol.get("Iops", 0), vol.get("Throughput", 0)
        )
        age_days = (ctx.now - vol["CreateTime"]).days
        findings.append(
            Finding(
                check="ebs-unattached",
                resource_type="EBS volume",
                resource_id=vol["VolumeId"],
                name=name_tag(vol.get("Tags")),
                region=ctx.region,
                monthly_cost=cost,
                reason=f"{vol['Size']} GiB {vol['VolumeType']}, attached to nothing. "
                f"Created {age_days} days ago",
                action="Snapshot it if the data matters, then delete it",
                details={"size_gb": vol["Size"], "volume_type": vol["VolumeType"]},
            )
        )
    return findings


def gp2_volumes(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """gp3 costs 20% less per GiB than gp2 and gives at least the same baseline performance.

    The saving is the gp2 price minus the gp3 price, including any extra gp3 IOPS needed to
    match the gp2 baseline of 3 IOPS per GiB. Only volumes attached to running or pending
    instances are considered. Unattached volumes and volumes on stopped instances are already
    reported in full by `ebs-unattached` and `ec2-stopped`, so they are not counted twice.
    """
    ec2 = clients("ec2")
    active = {"Name": "instance-state-name", "Values": ["pending", "running"]}
    active_instances = {
        inst["InstanceId"]
        for reservation in paginate(ec2, "describe_instances", "Reservations", Filters=[active])
        for inst in reservation["Instances"]
    }
    findings = []
    filters = [
        {"Name": "volume-type", "Values": ["gp2"]},
        {"Name": "status", "Values": ["in-use"]},
    ]
    for vol in paginate(ec2, "describe_volumes", "Volumes", Filters=filters):
        if not any(a.get("InstanceId") in active_instances for a in vol.get("Attachments", [])):
            continue
        size = vol["Size"]
        gp2_iops = min(max(size * 3, 100), 16000)
        gp2_cost = pricing.ebs_volume_monthly("gp2", size)
        gp3_cost = pricing.ebs_volume_monthly("gp3", size, iops=gp2_iops)
        saving = round(gp2_cost - gp3_cost, 2)
        if saving <= 0:
            continue
        findings.append(
            Finding(
                check="ebs-gp2",
                resource_type="EBS volume",
                resource_id=vol["VolumeId"],
                name=name_tag(vol.get("Tags")),
                region=ctx.region,
                monthly_cost=saving,
                reason=f"{size} GiB gp2. The same volume as gp3 costs "
                f"${gp3_cost:.2f}/mo instead of ${gp2_cost:.2f}/mo",
                action="Change the type to gp3 (no downtime)",
                details={"size_gb": size, "gp2_cost": gp2_cost, "gp3_cost": gp3_cost},
            )
        )
    return findings


def orphaned_snapshots(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """Snapshots older than `snapshot_age_days` whose source volume has been deleted.

    Snapshots still referenced by a registered AMI are skipped, because deleting them would
    break that image.
    """
    ec2 = clients("ec2")
    live_volumes = {v["VolumeId"] for v in paginate(ec2, "describe_volumes", "Volumes")}
    ami_snapshots = {
        mapping["Ebs"]["SnapshotId"]
        for image in paginate(ec2, "describe_images", "Images", Owners=["self"])
        for mapping in image.get("BlockDeviceMappings", [])
        if "Ebs" in mapping and "SnapshotId" in mapping["Ebs"]
    }
    cutoff = ctx.now - timedelta(days=ctx.snapshot_age_days)

    findings = []
    for snap in paginate(ec2, "describe_snapshots", "Snapshots", OwnerIds=["self"]):
        if snap["StartTime"] > cutoff:
            continue
        if snap.get("VolumeId") in live_volumes or snap["SnapshotId"] in ami_snapshots:
            continue
        tier = snap.get("StorageTier", "standard")
        age_days = (ctx.now - snap["StartTime"]).days
        findings.append(
            Finding(
                check="snapshot-orphaned",
                resource_type="EBS snapshot",
                resource_id=snap["SnapshotId"],
                name=name_tag(snap.get("Tags")),
                region=ctx.region,
                monthly_cost=pricing.snapshot_monthly(snap["VolumeSize"], tier),
                reason=f"{age_days} days old. Its volume is deleted and no AMI uses it",
                action="Delete it, or archive it if you must keep it",
                details={
                    "size_gb": snap["VolumeSize"],
                    "tier": tier,
                    "age_days": age_days,
                    "volume_id": snap.get("VolumeId"),
                },
            )
        )
    return findings
