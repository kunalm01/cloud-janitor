import boto3
import pytest
from moto import mock_aws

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
