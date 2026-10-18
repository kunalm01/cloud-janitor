"""Checks for RDS DB instances and their manual snapshots.

Aurora storage belongs to the cluster and is billed by actual usage, which these APIs do not
report. So Aurora is left out of the storage-based checks (stopped instances and snapshots)
and its storage is not counted in the others.
"""

from __future__ import annotations

from datetime import timedelta

from cloud_janitor import catalog, pricing
from cloud_janitor.aws import RegionClients, metric_sum, paginate
from cloud_janitor.models import Finding, ScanContext

# Extended support is charged per vCPU-hour: one rate for the first two years after standard
# support ends, double from the third year. These are us-east-1 rates for RDS and Aurora
# MySQL and PostgreSQL.
EXTENDED_SUPPORT_VCPU_HOUR = (0.100, 0.200)
EXTENDED_SUPPORT_ENGINES = {"mysql", "postgres", "aurora-mysql", "aurora-postgresql"}
STANDARD_SUPPORT = {
    "mysql": "open-source-rds-standard-support",
    "postgres": "open-source-rds-standard-support",
    "aurora-mysql": "open-source-rds-standard-support",
    "aurora-postgresql": "open-source-rds-standard-support",
}
# How far ahead to warn that standard support is about to end.
WARN_BEFORE_DAYS = 180


def _is_aurora(engine: str) -> bool:
    return engine.startswith("aurora")


def stopped_instances(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """DB instances in the `stopped` state.

    A stopped instance pays no instance hours but still pays for its storage. AWS also starts
    it again automatically after seven days, so a forgotten stopped database comes back and
    bills in full until someone notices. RDS does not expose when an instance was stopped, so
    every stopped instance is reported.
    """
    findings = []
    for db in paginate(clients("rds"), "describe_db_instances", "DBInstances"):
        if db.get("DBInstanceStatus") != "stopped" or _is_aurora(db.get("Engine", "")):
            continue
        storage_type = db.get("StorageType", "gp2")
        size = db.get("AllocatedStorage", 0)
        multi_az = bool(db.get("MultiAZ"))
        cost = pricing.rds_storage_monthly(
            storage_type, size, db.get("Iops", 0), db.get("StorageThroughput", 0), multi_az
        )
        findings.append(
            Finding(
                check="rds-stopped",
                resource_type="RDS instance",
                resource_id=db["DBInstanceIdentifier"],
                region=ctx.region,
                monthly_cost=cost,
                reason=f"{db.get('Engine')} {db.get('DBInstanceClass')}, stopped. Still billed "
                f"for {size} GiB of {storage_type}"
                + (" (Multi-AZ)" if multi_az else "")
                + ", and AWS restarts it after 7 days",
                action="Take a final snapshot, then delete the instance",
                details={
                    "engine": db.get("Engine"),
                    "instance_class": db.get("DBInstanceClass"),
                    "size_gb": size,
                    "storage_type": storage_type,
                    "multi_az": multi_az,
                },
            )
        )
    return findings


def orphaned_snapshots(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """Manual DB snapshots older than `snapshot_age_days` whose source instance is deleted.

    Automated backups disappear with their instance; manual snapshots stay and bill until
    someone deletes them. The cost uses the allocated storage of the source instance, which is
    an upper bound on the backup storage actually billed.
    """
    rds = clients("rds")
    live = {
        db["DBInstanceIdentifier"] for db in paginate(rds, "describe_db_instances", "DBInstances")
    }
    cutoff = ctx.now - timedelta(days=ctx.snapshot_age_days)

    findings = []
    for snap in paginate(rds, "describe_db_snapshots", "DBSnapshots", SnapshotType="manual"):
        created = snap.get("SnapshotCreateTime")
        if created is None or created > cutoff or snap.get("Status") != "available":
            continue
        if snap.get("DBInstanceIdentifier") in live or _is_aurora(snap.get("Engine", "")):
            continue
        size = snap.get("AllocatedStorage", 0)
        age_days = (ctx.now - created).days
        findings.append(
            Finding(
                check="rds-snapshot-orphaned",
                resource_type="RDS snapshot",
                resource_id=snap["DBSnapshotIdentifier"],
                region=ctx.region,
                monthly_cost=round(size * pricing.RDS_SNAPSHOT_GB_MONTH, 2),
                reason=f"{age_days} days old. Database {snap.get('DBInstanceIdentifier')} "
                "no longer exists",
                action="Delete it, or export it to S3 if you must keep the data",
                details={"size_gb": size, "age_days": age_days, "engine": snap.get("Engine")},
            )
        )
    return findings


def _storage_monthly(db: dict) -> float:
    if _is_aurora(db.get("Engine", "")):
        return 0.0
    return pricing.rds_storage_monthly(
        db.get("StorageType", "gp2"),
        db.get("AllocatedStorage", 0),
        db.get("Iops", 0),
        db.get("StorageThroughput", 0),
        bool(db.get("MultiAZ")),
    )


def idle_instances(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """Running DB instances with zero connections over the last `idle_days` days.

    The cost is the instance price plus storage. The instance price comes from the AWS
    Pricing API; when that is unavailable a rough estimate is used and the finding says so.
    """
    cloudwatch = clients("cloudwatch")
    findings = []
    for db in paginate(clients("rds"), "describe_db_instances", "DBInstances"):
        if db.get("DBInstanceStatus") != "available":
            continue
        db_id = db["DBInstanceIdentifier"]
        connections = metric_sum(
            cloudwatch,
            "AWS/RDS",
            "DatabaseConnections",
            [{"Name": "DBInstanceIdentifier", "Value": db_id}],
            ctx,
        )
        if connections > 0:
            continue
        engine = db.get("Engine", "")
        instance_class = db.get("DBInstanceClass", "")
        if instance_class == "db.serverless":
            continue
        hourly, source = catalog.rds_hourly_price(
            clients,
            instance_class,
            engine,
            bool(db.get("MultiAZ")),
            db.get("LicenseModel", ""),
        )
        cost = round(pricing.hourly_to_monthly(hourly) + _storage_monthly(db), 2)
        estimated = " Price is an estimate." if source == catalog.ESTIMATE else ""
        findings.append(
            Finding(
                check="rds-idle",
                resource_type="RDS instance",
                resource_id=db_id,
                region=ctx.region,
                monthly_cost=cost,
                reason=f"{engine} {instance_class} had no connections in the last "
                f"{ctx.idle_days} days.{estimated}",
                action="Snapshot it and delete it, or stop it while you decide",
                details={
                    "engine": engine,
                    "instance_class": instance_class,
                    "multi_az": bool(db.get("MultiAZ")),
                    "price_source": source,
                },
            )
        )
    return findings


def extended_support(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """DB instances on a major version past, or close to, the end of standard support.

    Support dates come from AWS (DescribeDBMajorEngineVersions), so they stay current. Past
    the end date, AWS bills extended support per vCPU-hour on top of the instance; that charge
    is the finding's cost. Within `WARN_BEFORE_DAYS` of the end date the finding costs $0 now
    and states the charge that is coming. Instances opted out of extended support are reported
    with $0, because AWS upgrades them automatically instead of billing.
    """
    findings = []
    for db in paginate(clients("rds"), "describe_db_instances", "DBInstances"):
        engine = db.get("Engine", "")
        if engine not in EXTENDED_SUPPORT_ENGINES or db.get("DBInstanceStatus") == "deleting":
            continue
        major = catalog.major_version(engine, db.get("EngineVersion", ""))
        standard = catalog.support_lifecycle(clients, engine, major).get(STANDARD_SUPPORT[engine])
        if not standard:
            continue
        ends = standard[1]
        days_left = (ends - ctx.now).days
        if days_left > WARN_BEFORE_DAYS:
            continue

        instance_class = db.get("DBInstanceClass", "")
        cpus = catalog.vcpus(clients, instance_class)
        copies = 2 if db.get("MultiAZ") and not _is_aurora(engine) else 1
        opted_out = db.get("EngineLifecycleSupport", "").endswith("-disabled")
        years_in = max(0, -days_left) / 365
        rate = EXTENDED_SUPPORT_VCPU_HOUR[0 if years_in < 2 else 1]
        monthly = pricing.hourly_to_monthly(rate * cpus * copies) if cpus else 0.0
        label = f"{engine} {major}"
        on = ends.date().isoformat()

        if opted_out:
            cost = 0.0
            reason = f"{label} standard support {'ended' if days_left < 0 else 'ends'} {on}. "
            reason += "Opted out of extended support, so AWS upgrades it automatically"
        elif days_left < 0:
            cost = monthly
            reason = f"{label} left standard support on {on}. Billed extended support"
            reason += f" for {cpus * copies} vCPU" if cpus else " per ACU-hour"
        else:
            cost = 0.0
            reason = f"{label} leaves standard support on {on} ({days_left} days)"
            if cpus:
                reason += f". Extended support would add about ${monthly:,.2f}/mo"

        findings.append(
            Finding(
                check="rds-extended-support",
                resource_type="RDS instance",
                resource_id=db["DBInstanceIdentifier"],
                region=ctx.region,
                monthly_cost=cost,
                reason=reason,
                action="Upgrade to a supported major version, testing in staging first",
                details={
                    "engine": engine,
                    "major_version": major,
                    "standard_support_ends": on,
                    "vcpus": cpus,
                    "projected_monthly": monthly,
                    "opted_out": opted_out,
                    "price_source": catalog.ESTIMATE,
                },
            )
        )
    return findings
