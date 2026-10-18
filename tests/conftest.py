import boto3
import pytest
from moto import mock_aws

from cloud_janitor import catalog
from cloud_janitor.aws import RegionClients
from cloud_janitor.models import ScanContext

REGION = "us-east-1"


@pytest.fixture(autouse=True)
def aws_env(monkeypatch):
    """Fake credentials so no test can ever reach a real AWS account."""
    for key, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SESSION_TOKEN": "testing",
        "AWS_DEFAULT_REGION": REGION,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture(autouse=True)
def fresh_catalog():
    """Each test starts with an empty lookup cache."""
    catalog._cache.clear()
    yield
    catalog._cache.clear()


@pytest.fixture(autouse=True)
def lifecycle(monkeypatch):
    """moto does not implement DescribeDBMajorEngineVersions, so support dates are faked.

    Tests add entries with `lifecycle[(engine, major)] = {phase: (start, end)}`. Versions with
    no entry have no published lifecycle. tests/test_catalog.py overrides this fixture to test
    the real lookup against stubbed AWS responses.
    """
    dates: dict = {}
    monkeypatch.setattr(
        catalog, "support_lifecycle", lambda _clients, engine, major: dates.get((engine, major), {})
    )
    return dates


@pytest.fixture
def aws():
    with mock_aws():
        yield boto3.session.Session(region_name=REGION)


@pytest.fixture
def clients(aws):
    return RegionClients(aws, REGION)


@pytest.fixture
def ctx():
    return ScanContext(region=REGION)


@pytest.fixture
def ec2(aws):
    return aws.client("ec2", region_name=REGION)


@pytest.fixture
def ami_id(ec2):
    return ec2.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
