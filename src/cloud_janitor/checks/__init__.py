"""Registry of every check cloud-janitor can run.

A check is a function `(clients, ctx) -> list[Finding]` that makes only read-only AWS calls.
To add one, write the function in a module here and add it to `CHECKS` with a short id.
"""

from __future__ import annotations

from collections.abc import Callable

from cloud_janitor.aws import RegionClients
from cloud_janitor.checks import ebs, ec2, elb, network, rds, s3
from cloud_janitor.models import Finding, ScanContext

Check = Callable[[RegionClients, ScanContext], list[Finding]]

CHECKS: dict[str, Check] = {
    "ebs-unattached": ebs.unattached_volumes,
    "ebs-gp2": ebs.gp2_volumes,
    "snapshot-orphaned": ebs.orphaned_snapshots,
    "ec2-stopped": ec2.stopped_instances,
    "eip-unassociated": network.unassociated_elastic_ips,
    "nat-idle": network.idle_nat_gateways,
    "elb-idle": elb.idle_load_balancers,
    "rds-idle": rds.idle_instances,
    "rds-stopped": rds.stopped_instances,
    "rds-extended-support": rds.extended_support,
    "rds-snapshot-orphaned": rds.orphaned_snapshots,
    "s3-incomplete-uploads": s3.incomplete_uploads,
}

DESCRIPTIONS: dict[str, str] = {
    "ebs-unattached": "EBS volumes not attached to any instance",
    "ebs-gp2": "gp2 volumes that would be cheaper as gp3",
    "snapshot-orphaned": "Old snapshots whose source volume no longer exists",
    "ec2-stopped": "Instances stopped for a long time that still pay for storage",
    "eip-unassociated": "Elastic IPs not associated with anything",
    "nat-idle": "NAT gateways that sent no traffic",
    "elb-idle": "Load balancers that received no traffic",
    "rds-idle": "RDS instances with no connections",
    "rds-stopped": "Stopped RDS instances that still pay for storage",
    "rds-extended-support": "RDS versions past or near the end of standard support",
    "rds-snapshot-orphaned": "Old manual RDS snapshots of deleted databases",
    "s3-incomplete-uploads": "Multipart uploads that were never finished",
}

# Short plural names used where findings are grouped, such as the report's cost breakdown.
LABELS: dict[str, str] = {
    "ebs-unattached": "Unattached volumes",
    "ebs-gp2": "gp2 to gp3 upgrades",
    "snapshot-orphaned": "Orphaned snapshots",
    "ec2-stopped": "Stopped instances",
    "eip-unassociated": "Unused Elastic IPs",
    "nat-idle": "Idle NAT gateways",
    "elb-idle": "Idle load balancers",
    "rds-idle": "Idle databases",
    "rds-stopped": "Stopped databases",
    "rds-extended-support": "RDS extended support",
    "rds-snapshot-orphaned": "Orphaned DB snapshots",
    "s3-incomplete-uploads": "Unfinished S3 uploads",
}
