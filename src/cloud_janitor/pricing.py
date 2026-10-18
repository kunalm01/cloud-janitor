"""Static on-demand prices used to estimate the monthly cost of each finding.

Prices are us-east-1 list prices in USD. Other regions are usually within about 20% of these,
so the estimates are good enough to rank findings and size the opportunity. Calling the AWS
Pricing API would be exact but slow and would need extra permissions, which defeats the goal of
a quick read-only scan.
"""

from __future__ import annotations

HOURS_PER_MONTH = 730

# USD per GB-month of provisioned EBS storage, by volume type.
EBS_GB_MONTH = {
    "gp2": 0.10,
    "gp3": 0.08,
    "io1": 0.125,
    "io2": 0.125,
    "st1": 0.045,
    "sc1": 0.015,
    "standard": 0.05,
}

# USD per provisioned IOPS-month for volume types that bill IOPS separately.
EBS_IOPS_MONTH = {"io1": 0.065, "io2": 0.065}
GP3_FREE_IOPS = 3000
GP3_IOPS_MONTH = 0.005
GP3_FREE_THROUGHPUT_MBPS = 125
GP3_THROUGHPUT_MBPS_MONTH = 0.04

SNAPSHOT_GB_MONTH = {"standard": 0.05, "archive": 0.0125}

# Every public IPv4 address is billed hourly, attached or not.
PUBLIC_IPV4_HOUR = 0.005

# Load balancer base hourly charge, excluding capacity units.
LOAD_BALANCER_HOUR = {"application": 0.0225, "network": 0.0225, "gateway": 0.0125, "classic": 0.025}

NAT_GATEWAY_HOUR = 0.045

# RDS storage, USD per GB-month for a single-AZ instance. Multi-AZ doubles every RDS charge.
RDS_GB_MONTH = {"gp2": 0.115, "gp3": 0.115, "io1": 0.125, "io2": 0.125, "standard": 0.10}
RDS_IOPS_MONTH = {"io1": 0.10, "io2": 0.10}
RDS_GP3_IOPS_MONTH = 0.02
RDS_GP3_THROUGHPUT_MBPS_MONTH = 0.08
# Manual snapshots are billed as backup storage.
RDS_SNAPSHOT_GB_MONTH = 0.095

# S3 storage, USD per GB-month, by storage class.
S3_GB_MONTH = {
    "STANDARD": 0.023,
    "INTELLIGENT_TIERING": 0.023,
    "STANDARD_IA": 0.0125,
    "ONEZONE_IA": 0.01,
    "GLACIER_IR": 0.004,
    "GLACIER": 0.0036,
    "DEEP_ARCHIVE": 0.00099,
    "REDUCED_REDUNDANCY": 0.024,
}


def hourly_to_monthly(hourly: float) -> float:
    return round(hourly * HOURS_PER_MONTH, 2)


def ebs_volume_monthly(volume_type: str, size_gb: int, iops: int = 0, throughput: int = 0) -> float:
    """Estimate the monthly cost of an EBS volume, including billed IOPS and throughput."""
    cost = EBS_GB_MONTH.get(volume_type, EBS_GB_MONTH["gp2"]) * size_gb
    if volume_type in EBS_IOPS_MONTH:
        cost += EBS_IOPS_MONTH[volume_type] * iops
    elif volume_type == "gp3":
        cost += max(iops - GP3_FREE_IOPS, 0) * GP3_IOPS_MONTH
        cost += max(throughput - GP3_FREE_THROUGHPUT_MBPS, 0) * GP3_THROUGHPUT_MBPS_MONTH
    return round(cost, 2)


def rds_storage_monthly(
    storage_type: str,
    size_gb: int,
    iops: int = 0,
    throughput: int = 0,
    multi_az: bool = False,
) -> float:
    """Estimate the monthly cost of RDS instance storage, including billed IOPS and throughput.

    gp3 includes 3,000 IOPS and 125 MiB/s below 400 GB, and 12,000 IOPS and 500 MiB/s from
    400 GB up. Only the provisioned amount above that baseline is billed.
    """
    cost = RDS_GB_MONTH.get(storage_type, RDS_GB_MONTH["gp2"]) * size_gb
    if storage_type in RDS_IOPS_MONTH:
        cost += RDS_IOPS_MONTH[storage_type] * iops
    elif storage_type == "gp3":
        free_iops, free_throughput = (12000, 500) if size_gb >= 400 else (3000, 125)
        cost += max(iops - free_iops, 0) * RDS_GP3_IOPS_MONTH
        cost += max(throughput - free_throughput, 0) * RDS_GP3_THROUGHPUT_MBPS_MONTH
    return round(cost * (2 if multi_az else 1), 2)


def s3_monthly(size_bytes: int, storage_class: str = "STANDARD") -> float:
    """Estimate the monthly storage cost of `size_bytes` in an S3 storage class."""
    rate = S3_GB_MONTH.get(storage_class, S3_GB_MONTH["STANDARD"])
    return round(size_bytes / 1024**3 * rate, 2)


def snapshot_monthly(size_gb: int, tier: str = "standard") -> float:
    """Estimate snapshot storage cost.

    `size_gb` is the source volume size, which is an upper bound. AWS bills only the changed
    blocks, and that number is not exposed by DescribeSnapshots.
    """
    return round(SNAPSHOT_GB_MONTH.get(tier, SNAPSHOT_GB_MONTH["standard"]) * size_gb, 2)
