from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from cloud_janitor import catalog, pricing
from cloud_janitor.checks import rds
from cloud_janitor.models import ScanContext
from tests.conftest import REGION

STANDARD = "open-source-rds-standard-support"


@pytest.fixture
def rds_client(aws):
    return aws.client("rds", region_name=REGION)


def _db(rds_client, db_id, engine="postgres", version="11.22", **kwargs):
    params = {
        "DBInstanceIdentifier": db_id,
        "Engine": engine,
        "EngineVersion": version,
        "DBInstanceClass": "db.t3.micro",
        "AllocatedStorage": 20,
        **kwargs,
    }
    return rds_client.create_db_instance(**params)["DBInstance"]


def _stopped_db(rds_client, db_id, **kwargs):
    _db(rds_client, db_id, **kwargs)
    rds_client.stop_db_instance(DBInstanceIdentifier=db_id)


def _aurora_db(rds_client, db_id="aurora-1"):
    rds_client.create_db_cluster(
        DBClusterIdentifier=f"{db_id}-cluster",
        Engine="aurora-postgresql",
        MasterUsername="admin",
        MasterUserPassword="password123",
    )
    rds_client.create_db_instance(
        DBInstanceIdentifier=db_id,
        Engine="aurora-postgresql",
        DBInstanceClass="db.r6g.large",
        DBClusterIdentifier=f"{db_id}-cluster",
    )
    return db_id


def _by_id(findings):
    return {f.resource_id: f for f in findings}


class TestRdsStorageMonthly:
    @pytest.mark.parametrize(
        ("storage_type", "size", "iops", "throughput", "multi_az", "expected"),
        [
            ("gp2", 100, 0, 0, False, 11.5),
            ("gp2", 100, 0, 0, True, 23.0),
            ("gp3", 100, 3000, 125, False, 11.5),
            ("gp3", 100, 4000, 200, False, 11.5 + 1000 * 0.02 + 75 * 0.08),
            ("gp3", 400, 12000, 500, False, 46.0),
            ("gp3", 400, 13000, 600, True, (46.0 + 1000 * 0.02 + 100 * 0.08) * 2),
            ("io1", 100, 1000, 0, False, 12.5 + 100.0),
            ("io1", 100, 1000, 0, True, (12.5 + 100.0) * 2),
            ("mystery", 10, 0, 0, False, 1.15),
        ],
    )
    def test_storage_cost(self, storage_type, size, iops, throughput, multi_az, expected):
        cost = pricing.rds_storage_monthly(storage_type, size, iops, throughput, multi_az)
        assert cost == round(expected, 2)


class TestStoppedInstances:
    def test_flags_stopped_gp2_instance_with_storage_cost(self, rds_client, clients, ctx):
        _stopped_db(rds_client, "old-db", AllocatedStorage=100, StorageType="gp2")

        [finding] = rds.stopped_instances(clients, ctx)

        assert finding.resource_id == "old-db"
        assert finding.check == "rds-stopped"
        assert finding.monthly_cost == 11.5
        assert "100 GiB of gp2" in finding.reason
        assert "Multi-AZ" not in finding.reason
        assert finding.details["multi_az"] is False

    def test_multi_az_gp3_doubles_storage_cost(self, rds_client, clients, ctx):
        _stopped_db(rds_client, "ha-db", AllocatedStorage=100, StorageType="gp3", MultiAZ=True)

        [finding] = rds.stopped_instances(clients, ctx)

        assert finding.monthly_cost == pricing.rds_storage_monthly("gp3", 100, multi_az=True)
        assert finding.monthly_cost == 23.0
        assert "(Multi-AZ)" in finding.reason

    def test_io1_includes_provisioned_iops(self, rds_client, clients, ctx):
        _stopped_db(rds_client, "io-db", AllocatedStorage=100, StorageType="io1", Iops=1000)

        [finding] = rds.stopped_instances(clients, ctx)

        assert finding.monthly_cost == 112.5

    def test_ignores_running_instance(self, rds_client, clients, ctx):
        _db(rds_client, "busy-db")
        assert rds.stopped_instances(clients, ctx) == []

    def test_ignores_stopped_aurora_instance(self, rds_client, clients, ctx):
        db_id = _aurora_db(rds_client)
        rds_client.stop_db_instance(DBInstanceIdentifier=db_id)

        assert rds.stopped_instances(clients, ctx) == []


class TestOrphanedSnapshots:
    def _orphan(self, rds_client, size=200):
        _db(rds_client, "gone-db", AllocatedStorage=size)
        rds_client.create_db_snapshot(DBInstanceIdentifier="gone-db", DBSnapshotIdentifier="gone")
        rds_client.delete_db_instance(DBInstanceIdentifier="gone-db", SkipFinalSnapshot=True)
        return "gone"

    def test_flags_old_snapshot_of_deleted_instance(self, rds_client, clients, ctx):
        snap = self._orphan(rds_client, size=200)
        later = replace(ctx, now=ctx.now + timedelta(days=365))

        [finding] = rds.orphaned_snapshots(clients, later)

        assert finding.resource_id == snap
        assert finding.monthly_cost == round(200 * pricing.RDS_SNAPSHOT_GB_MONTH, 2)
        assert finding.details["age_days"] >= 364
        assert "gone-db no longer exists" in finding.reason

    def test_ignores_snapshot_whose_instance_exists(self, rds_client, clients, ctx):
        _db(rds_client, "live-db")
        rds_client.create_db_snapshot(DBInstanceIdentifier="live-db", DBSnapshotIdentifier="kept")
        later = replace(ctx, now=ctx.now + timedelta(days=365))

        assert rds.orphaned_snapshots(clients, later) == []

    def test_ignores_recent_snapshot(self, rds_client, clients, ctx):
        self._orphan(rds_client)
        assert rds.orphaned_snapshots(clients, ctx) == []


class TestIdleInstances:
    def _expected_cost(self, instance_class="db.t3.micro", multi_az=False, size=20):
        hourly = catalog.estimate_hourly(instance_class, multi_az)
        storage = pricing.rds_storage_monthly("gp2", size, multi_az=multi_az)
        return round(pricing.hourly_to_monthly(hourly) + storage, 2)

    def test_flags_instance_without_connections_at_estimated_price(self, rds_client, clients, ctx):
        _db(rds_client, "quiet-db")

        [finding] = rds.idle_instances(clients, ctx)

        assert finding.resource_id == "quiet-db"
        assert finding.check == "rds-idle"
        assert finding.details["price_source"] == catalog.ESTIMATE
        assert "Price is an estimate" in finding.reason
        assert "last 7 days" in finding.reason
        assert finding.monthly_cost == self._expected_cost()

    def test_multi_az_estimate_doubles_instance_and_storage(self, rds_client, clients, ctx):
        _db(rds_client, "ha-db", MultiAZ=True)

        [finding] = rds.idle_instances(clients, ctx)

        assert finding.monthly_cost == self._expected_cost(multi_az=True)
        assert finding.details["multi_az"] is True

    def test_uses_pricing_api_price_when_available(self, rds_client, clients, ctx, monkeypatch):
        monkeypatch.setattr(catalog, "rds_hourly_price", lambda *_: (0.5, catalog.PRICE_API))
        _db(rds_client, "quiet-db")

        [finding] = rds.idle_instances(clients, ctx)

        storage = pricing.rds_storage_monthly("gp2", 20)
        assert finding.monthly_cost == round(pricing.hourly_to_monthly(0.5) + storage, 2)
        assert finding.details["price_source"] == catalog.PRICE_API
        assert "estimate" not in finding.reason

    def test_ignores_instance_with_connections(self, aws, rds_client, clients):
        _db(rds_client, "busy-db")
        aws.client("cloudwatch", region_name=REGION).put_metric_data(
            Namespace="AWS/RDS",
            MetricData=[
                {
                    "MetricName": "DatabaseConnections",
                    "Dimensions": [{"Name": "DBInstanceIdentifier", "Value": "busy-db"}],
                    "Value": 3.0,
                }
            ],
        )
        ctx = ScanContext(region=REGION, now=datetime.now(timezone.utc) + timedelta(minutes=1))

        assert rds.idle_instances(clients, ctx) == []

    def test_ignores_stopped_instance(self, rds_client, clients, ctx):
        _stopped_db(rds_client, "parked-db")
        assert rds.idle_instances(clients, ctx) == []


class TestExtendedSupport:
    def _support_ends(self, lifecycle, ends, engine="postgres", major="11"):
        lifecycle[(engine, major)] = {STANDARD: (ends - timedelta(days=5 * 365), ends)}

    def test_past_end_bills_first_tier_rate_per_vcpu(self, rds_client, clients, ctx, lifecycle):
        self._support_ends(lifecycle, ctx.now - timedelta(days=100))
        _db(rds_client, "pg11")

        [finding] = rds.extended_support(clients, ctx)

        # db.t3.micro has 2 vCPUs.
        assert finding.monthly_cost == pricing.hourly_to_monthly(0.100 * 2) == 146.0
        assert finding.details["vcpus"] == 2
        assert finding.details["major_version"] == "11"
        assert "left standard support" in finding.reason
        assert "2 vCPU" in finding.reason

    def test_more_than_two_years_past_end_bills_second_tier(
        self, rds_client, clients, ctx, lifecycle
    ):
        self._support_ends(lifecycle, ctx.now - timedelta(days=2 * 365 + 30))
        _db(rds_client, "pg11")

        [finding] = rds.extended_support(clients, ctx)

        assert finding.monthly_cost == pricing.hourly_to_monthly(0.200 * 2) == 292.0

    def test_multi_az_doubles_charge(self, rds_client, clients, ctx, lifecycle):
        self._support_ends(lifecycle, ctx.now - timedelta(days=100))
        _db(rds_client, "pg11", MultiAZ=True)

        [finding] = rds.extended_support(clients, ctx)

        assert finding.monthly_cost == pricing.hourly_to_monthly(0.100 * 2 * 2)
        assert "4 vCPU" in finding.reason

    def test_upcoming_end_warns_with_projected_cost(self, rds_client, clients, ctx, lifecycle):
        ends = ctx.now + timedelta(days=90)
        self._support_ends(lifecycle, ends)
        _db(rds_client, "pg11")

        [finding] = rds.extended_support(clients, ctx)

        assert finding.monthly_cost == 0
        assert ends.date().isoformat() in finding.reason
        assert "$146.00/mo" in finding.reason
        assert finding.details["projected_monthly"] == 146.0

    def test_ignores_end_date_beyond_warning_window(self, rds_client, clients, ctx, lifecycle):
        self._support_ends(lifecycle, ctx.now + timedelta(days=rds.WARN_BEFORE_DAYS + 30))
        _db(rds_client, "pg11")

        assert rds.extended_support(clients, ctx) == []

    def test_ignores_version_without_lifecycle(self, rds_client, clients, ctx):
        _db(rds_client, "pg11")
        assert rds.extended_support(clients, ctx) == []

    def test_opted_out_instance_costs_nothing(
        self, rds_client, clients, ctx, lifecycle, monkeypatch
    ):
        self._support_ends(lifecycle, ctx.now - timedelta(days=100))
        _db(rds_client, "pg11")
        real_paginate = rds.paginate

        def opted_out(client, operation, key, **kwargs):
            for item in real_paginate(client, operation, key, **kwargs):
                if key == "DBInstances":
                    item = {
                        **item,
                        "EngineLifecycleSupport": "open-source-rds-extended-support-disabled",
                    }
                yield item

        monkeypatch.setattr(rds, "paginate", opted_out)

        [finding] = rds.extended_support(clients, ctx)

        assert finding.monthly_cost == 0
        assert finding.details["opted_out"] is True
        assert "upgrades it automatically" in finding.reason

    def test_ignores_engine_without_extended_support(self, rds_client, clients, ctx, lifecycle):
        self._support_ends(lifecycle, ctx.now - timedelta(days=100), "mariadb", "10.6")
        _db(rds_client, "maria", engine="mariadb", version="10.6.14")

        assert rds.extended_support(clients, ctx) == []

    @pytest.mark.parametrize(
        ("engine", "version", "major"),
        [
            ("postgres", "11.22", "11"),
            ("postgres", "9.6.24", "9.6"),
            ("aurora-postgresql", "13.7", "13"),
            ("mysql", "5.7.44", "5.7"),
            ("mysql", "8.0.35", "8.0"),
        ],
    )
    def test_major_version(self, engine, version, major):
        assert catalog.major_version(engine, version) == major

    def test_looks_up_lifecycle_by_parsed_major(self, rds_client, clients, ctx, lifecycle):
        self._support_ends(lifecycle, ctx.now - timedelta(days=100), "mysql", "5.7")
        _db(rds_client, "legacy", engine="mysql", version="5.7.44")

        [finding] = rds.extended_support(clients, ctx)

        assert finding.details["major_version"] == "5.7"
        assert "mysql 5.7" in finding.reason
