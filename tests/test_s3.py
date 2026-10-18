from dataclasses import replace
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError

from cloud_janitor import pricing
from cloud_janitor.aws import RegionClients
from cloud_janitor.checks import s3
from cloud_janitor.models import ScanContext
from tests.conftest import REGION

PART = b"x" * (5 * 1024 * 1024)  # S3's minimum size for a non-final part.


def _bucket(aws, name, region=REGION):
    client = aws.client("s3", region_name=region)
    if region == "us-east-1":
        client.create_bucket(Bucket=name)
    else:
        client.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": region})
    return client


def _upload(client, bucket, key="big.bin", parts=1):
    upload_id = client.create_multipart_upload(Bucket=bucket, Key=key)["UploadId"]
    for number in range(1, parts + 1):
        client.upload_part(Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=number, Body=PART)
    return upload_id


def _initiated(client, bucket):
    return client.list_multipart_uploads(Bucket=bucket)["Uploads"][0]["Initiated"]


def _client_error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "ListMultipartUploads")


class TestIncompleteUploads:
    def test_flags_bucket_with_stale_upload(self, aws, clients, ctx):
        client = _bucket(aws, "logs-bucket")
        _upload(client, "logs-bucket", parts=2)

        [finding] = s3.incomplete_uploads(clients, ctx)

        size = 2 * len(PART)
        assert finding.resource_id == "logs-bucket"
        assert finding.check == "s3-incomplete-uploads"
        assert finding.region == REGION
        assert finding.details == {"uploads": 1, "size_bytes": size}
        assert finding.monthly_cost == pricing.s3_monthly(size)
        assert "1 unfinished upload holding" in finding.reason

    def test_reports_one_finding_per_bucket(self, aws, clients, ctx):
        client = _bucket(aws, "logs-bucket")
        _upload(client, "logs-bucket", key="a.bin")
        _upload(client, "logs-bucket", key="b.bin")

        [finding] = s3.incomplete_uploads(clients, ctx)

        assert finding.details == {"uploads": 2, "size_bytes": 2 * len(PART)}
        assert "2 unfinished uploads" in finding.reason

    def test_ignores_recent_upload(self, aws, clients, ctx):
        client = _bucket(aws, "logs-bucket")
        _upload(client, "logs-bucket")
        # moto reports a fixed Initiated time, so the scan clock is moved next to it.
        soon = replace(ctx, now=_initiated(client, "logs-bucket") + timedelta(days=1))

        assert s3.incomplete_uploads(clients, soon) == []

    def test_ignores_bucket_without_uploads(self, aws, clients, ctx):
        _bucket(aws, "empty-bucket")
        assert s3.incomplete_uploads(clients, ctx) == []

    def test_bucket_in_other_region_is_reported_only_there(self, aws, clients, ctx):
        client = _bucket(aws, "eu-bucket", region="eu-west-1")
        _upload(client, "eu-bucket")

        assert s3.incomplete_uploads(clients, ctx) == []

        eu_findings = s3.incomplete_uploads(
            RegionClients(aws, "eu-west-1"), ScanContext(region="eu-west-1")
        )
        assert [f.resource_id for f in eu_findings] == ["eu-bucket"]
        assert eu_findings[0].region == "eu-west-1"

    def test_skips_bucket_that_denies_access(self, aws, clients, ctx, monkeypatch):
        for name in ("locked-bucket", "open-bucket"):
            _upload(_bucket(aws, name), name)
        real = s3._stale_uploads

        def deny_locked(client, name, cutoff):
            if name == "locked-bucket":
                raise _client_error("AccessDenied")
            return real(client, name, cutoff)

        monkeypatch.setattr(s3, "_stale_uploads", deny_locked)

        findings = s3.incomplete_uploads(clients, ctx)

        assert [f.resource_id for f in findings] == ["open-bucket"]

    def test_unexpected_error_propagates(self, aws, clients, ctx, monkeypatch):
        _upload(_bucket(aws, "logs-bucket"), "logs-bucket")

        def fail(*_):
            raise _client_error("InternalError")

        monkeypatch.setattr(s3, "_stale_uploads", fail)

        with pytest.raises(ClientError, match="InternalError"):
            s3.incomplete_uploads(clients, ctx)


class _FakeS3:
    """Answers GetBucketLocation with a fixed LocationConstraint."""

    def __init__(self, location):
        self.location = location
        self.calls = 0

    def get_bucket_location(self, Bucket):  # noqa: N803 (boto3 parameter name)
        self.calls += 1
        return {"LocationConstraint": self.location}


class TestBucketRegion:
    @pytest.mark.parametrize(
        ("location", "region"),
        [
            (None, "us-east-1"),
            ("", "us-east-1"),
            ("EU", "eu-west-1"),
            ("ap-south-1", "ap-south-1"),
        ],
    )
    def test_maps_location_constraint(self, location, region):
        assert s3._bucket_region(_FakeS3(location), {"Name": "b"}) == region

    def test_prefers_bucket_region_from_listing(self):
        fake = _FakeS3("EU")

        assert s3._bucket_region(fake, {"Name": "b", "BucketRegion": "sa-east-1"}) == "sa-east-1"
        assert fake.calls == 0
