import json
from datetime import datetime, timezone

import boto3
import pytest
from botocore.stub import Stubber

from cloud_janitor import catalog
from cloud_janitor.aws import RegionClients
from tests.conftest import REGION


@pytest.fixture(autouse=True)
def lifecycle():
    """Leave catalog.support_lifecycle as the real function in this module."""
    return {}


@pytest.fixture
def clients():
    return RegionClients(boto3.session.Session(region_name=REGION), REGION)


@pytest.fixture
def stub():
    """Activates a Stubber on a read-only client and checks every stubbed call was made."""
    stubbers = []

    def attach(client):
        stubber = Stubber(client)
        stubber.activate()
        stubbers.append(stubber)
        return stubber

    yield attach
    for stubber in stubbers:
        stubber.assert_no_pending_responses()
        stubber.deactivate()


def _price_item(usd, unit="Hrs"):
    """One GetProducts PriceList entry, shaped like the real AmazonRDS response."""
    return json.dumps(
        {
            "product": {"productFamily": "Database Instance", "sku": "SKU1"},
            "terms": {
                "OnDemand": {
                    "SKU1.JRTCKXETXF": {
                        "priceDimensions": {
                            "SKU1.JRTCKXETXF.6YS6EN2CT7": {
                                "unit": unit,
                                "pricePerUnit": {"USD": usd},
                                "description": "RDS db.m5.large",
                            }
                        },
                        "sku": "SKU1",
                    }
                }
            },
        }
    )


def _get_products_params(**filters):
    """Expected GetProducts request; filter order follows catalog.rds_hourly_price."""
    base = {"productFamily": "Database Instance"}
    return {
        "ServiceCode": "AmazonRDS",
        "Filters": [
            {"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in {**base, **filters}.items()
        ],
        "MaxResults": 100,
    }


class TestRdsHourlyPrice:
    def test_parses_price_from_pricing_api(self, clients, stub):
        stubber = stub(clients.pricing())
        stubber.add_response(
            "get_products",
            {"PriceList": [_price_item("0.3420000000")], "FormatVersion": "aws_v1"},
            _get_products_params(
                instanceType="db.m5.large",
                databaseEngine="PostgreSQL",
                deploymentOption="Multi-AZ",
                regionCode=REGION,
            ),
        )

        result = catalog.rds_hourly_price(
            clients, "db.m5.large", "postgres", True, "postgresql-license"
        )

        assert result == (0.342, catalog.PRICE_API)

    def test_picks_cheapest_hourly_dimension(self, clients, stub):
        stub(clients.pricing()).add_response(
            "get_products",
            {"PriceList": [_price_item("0.50"), _price_item("0.40"), _price_item("9", "GB-Mo")]},
        )

        price, _ = catalog.rds_hourly_price(clients, "db.m5.large", "mysql", False, "")

        assert price == 0.40

    def test_aurora_is_single_az_even_when_multi_az(self, clients, stub):
        stub(clients.pricing()).add_response(
            "get_products",
            {"PriceList": [_price_item("0.26")]},
            _get_products_params(
                instanceType="db.r6g.large",
                databaseEngine="Aurora PostgreSQL",
                deploymentOption="Single-AZ",
                regionCode=REGION,
            ),
        )

        result = catalog.rds_hourly_price(clients, "db.r6g.large", "aurora-postgresql", True, "")

        assert result == (0.26, catalog.PRICE_API)

    @pytest.mark.parametrize(
        ("engine", "pricing_engine", "edition"),
        [("oracle-ee", "Oracle", "Enterprise"), ("sqlserver-se", "SQL Server", "Standard")],
    )
    def test_sends_edition_and_license_model(self, clients, stub, engine, pricing_engine, edition):
        stub(clients.pricing()).add_response(
            "get_products",
            {"PriceList": [_price_item("1.20")]},
            _get_products_params(
                instanceType="db.m5.xlarge",
                databaseEngine=pricing_engine,
                deploymentOption="Single-AZ",
                regionCode=REGION,
                databaseEdition=edition,
                licenseModel="License included",
            ),
        )

        result = catalog.rds_hourly_price(
            clients, "db.m5.xlarge", engine, False, "license-included"
        )

        assert result == (1.2, catalog.PRICE_API)

    def test_empty_price_list_falls_back_to_estimate(self, clients, stub):
        stub(clients.pricing()).add_response("get_products", {"PriceList": []})

        result = catalog.rds_hourly_price(clients, "db.t3.micro", "postgres", False, "")

        assert result == (catalog.estimate_hourly("db.t3.micro", False), catalog.ESTIMATE)

    def test_access_denied_falls_back_to_estimate(self, clients, stub):
        stub(clients.pricing()).add_client_error(
            "get_products", service_error_code="AccessDeniedException", http_status_code=400
        )

        result = catalog.rds_hourly_price(clients, "db.m5.large", "postgres", True, "")

        assert result == (catalog.estimate_hourly("db.m5.large", True), catalog.ESTIMATE)

    def test_aurora_estimate_is_not_doubled(self, clients, stub):
        stub(clients.pricing()).add_response("get_products", {"PriceList": []})

        price, source = catalog.rds_hourly_price(clients, "db.r6g.large", "aurora-mysql", True, "")

        assert price == catalog.estimate_hourly("db.r6g.large", False)
        assert source == catalog.ESTIMATE

    def test_unknown_engine_estimates_without_calling_api(self, clients, stub):
        stub(clients.pricing())  # Any call would fail with no stubbed response.

        result = catalog.rds_hourly_price(clients, "db.m5.large", "db2-se", False, "")

        assert result == (catalog.estimate_hourly("db.m5.large", False), catalog.ESTIMATE)

    def test_caches_result(self, clients, stub):
        stub(clients.pricing()).add_response("get_products", {"PriceList": [_price_item("0.2")]})

        first = catalog.rds_hourly_price(clients, "db.m5.large", "mysql", False, "")
        second = catalog.rds_hourly_price(clients, "db.m5.large", "mysql", False, "")

        assert first == second == (0.2, catalog.PRICE_API)


class TestVcpus:
    def test_reads_default_vcpus_from_ec2(self, clients, stub):
        stub(clients("ec2")).add_response(
            "describe_instance_types",
            {"InstanceTypes": [{"InstanceType": "r6g.2xlarge", "VCpuInfo": {"DefaultVCpus": 8}}]},
            {"InstanceTypes": ["r6g.2xlarge"]},
        )

        assert catalog.vcpus(clients, "db.r6g.2xlarge") == 8

    @pytest.mark.parametrize(
        ("instance_class", "expected"), [("db.x9.large", 2), ("db.x9.4xlarge", 16)]
    )
    def test_falls_back_to_size_on_error(self, clients, stub, instance_class, expected):
        stub(clients("ec2")).add_client_error(
            "describe_instance_types", service_error_code="InvalidInstanceType"
        )

        assert catalog.vcpus(clients, instance_class) == expected

    def test_falls_back_to_size_when_type_is_unknown(self, clients, stub):
        stub(clients("ec2")).add_response("describe_instance_types", {"InstanceTypes": []})

        assert catalog.vcpus(clients, "db.x9.xlarge") == 4

    def test_serverless_has_no_vcpus(self, clients, stub):
        stub(clients("ec2"))  # Any call would fail with no stubbed response.

        assert catalog.vcpus(clients, "db.serverless") is None

    def test_caches_result(self, clients, stub):
        stub(clients("ec2")).add_response(
            "describe_instance_types",
            {"InstanceTypes": [{"InstanceType": "m5.large", "VCpuInfo": {"DefaultVCpus": 2}}]},
        )

        assert catalog.vcpus(clients, "db.m5.large") == 2
        assert catalog.vcpus(clients, "db.m5.large") == 2


class TestSupportLifecycle:
    def test_returns_phases_by_name(self, clients, stub):
        std = (
            datetime(2018, 10, 18, tzinfo=timezone.utc),
            datetime(2024, 2, 29, tzinfo=timezone.utc),
        )
        ext = (std[1], datetime(2027, 3, 31, tzinfo=timezone.utc))
        stub(clients("rds")).add_response(
            "describe_db_major_engine_versions",
            {
                "DBMajorEngineVersions": [
                    {
                        "Engine": "postgres",
                        "MajorEngineVersion": "11",
                        "SupportedEngineLifecycles": [
                            {
                                "LifecycleSupportName": "open-source-rds-standard-support",
                                "LifecycleSupportStartDate": std[0],
                                "LifecycleSupportEndDate": std[1],
                            },
                            {
                                "LifecycleSupportName": "open-source-rds-extended-support",
                                "LifecycleSupportStartDate": ext[0],
                                "LifecycleSupportEndDate": ext[1],
                            },
                        ],
                    }
                ]
            },
            {"Engine": "postgres", "MajorEngineVersion": "11"},
        )

        phases = catalog.support_lifecycle(clients, "postgres", "11")

        assert phases == {
            "open-source-rds-standard-support": std,
            "open-source-rds-extended-support": ext,
        }

    def test_no_published_lifecycle_is_empty(self, clients, stub):
        stub(clients("rds")).add_response(
            "describe_db_major_engine_versions", {"DBMajorEngineVersions": []}
        )

        assert catalog.support_lifecycle(clients, "mysql", "8.4") == {}

    def test_caches_result(self, clients, stub):
        stub(clients("rds")).add_response(
            "describe_db_major_engine_versions", {"DBMajorEngineVersions": []}
        )

        catalog.support_lifecycle(clients, "mysql", "8.4")

        assert catalog.support_lifecycle(clients, "mysql", "8.4") == {}


class TestEstimateHourly:
    @pytest.mark.parametrize(
        ("instance_class", "multi_az", "expected"),
        [
            ("db.t3.micro", False, 0.017),
            ("db.r6g.2xlarge", False, 0.9),
            ("db.r6g.2xlarge", True, 1.8),
            ("db.m6i.16xlarge", False, 5.472),
            ("db.z1d.large", False, 0.171),
            ("db.z1d.xlarge", True, 0.684),
            ("not-a-class", False, 0.171),
        ],
    )
    def test_estimate(self, instance_class, multi_az, expected):
        assert catalog.estimate_hourly(instance_class, multi_az) == expected
