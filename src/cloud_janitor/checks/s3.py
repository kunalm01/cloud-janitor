"""Check for S3 multipart uploads that were started and never finished."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from botocore.exceptions import ClientError

from cloud_janitor import pricing
from cloud_janitor.aws import RegionClients, paginate
from cloud_janitor.models import Finding, ScanContext

# Errors that mean "this bucket cannot be inspected", such as a bucket policy that denies the
# caller or a bucket deleted mid-scan. The bucket is skipped and the scan carries on.
_SKIPPABLE = {"AccessDenied", "NoSuchBucket", "AllAccessDisabled", "PermanentRedirect"}


def _bucket_region(s3: Any, bucket: dict[str, Any]) -> str:
    """Region a bucket lives in. ListBuckets usually reports it; older endpoints do not."""
    if bucket.get("BucketRegion"):
        return bucket["BucketRegion"]
    location = s3.get_bucket_location(Bucket=bucket["Name"]).get("LocationConstraint")
    # Buckets in us-east-1 report no location, and the oldest eu-west-1 buckets report "EU".
    return {None: "us-east-1", "": "us-east-1", "EU": "eu-west-1"}.get(location, location)


def _stale_uploads(s3: Any, name: str, cutoff: Any) -> tuple[int, int, float, Any]:
    """Count, total bytes, cost, and oldest start time of uploads begun before `cutoff`."""
    count, size, cost, oldest = 0, 0, 0.0, None
    for upload in paginate(s3, "list_multipart_uploads", "Uploads", Bucket=name):
        if upload["Initiated"] > cutoff:
            continue
        parts = paginate(
            s3, "list_parts", "Parts", Bucket=name, Key=upload["Key"], UploadId=upload["UploadId"]
        )
        upload_size = sum(part.get("Size", 0) for part in parts)
        count += 1
        size += upload_size
        cost += pricing.s3_monthly(upload_size, upload.get("StorageClass", "STANDARD"))
        oldest = upload["Initiated"] if oldest is None else min(oldest, upload["Initiated"])
    return count, size, round(cost, 2), oldest


def incomplete_uploads(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """Buckets in this region holding multipart uploads older than `upload_age_days`.

    Parts of an unfinished upload are stored and billed like normal objects, but they never
    appear in object listings or the console. One finding is reported per bucket. Buckets the
    caller is not allowed to inspect are skipped.
    """
    s3 = clients("s3")
    cutoff = ctx.now - timedelta(days=ctx.upload_age_days)
    findings = []
    for bucket in paginate(s3, "list_buckets", "Buckets"):
        name = bucket["Name"]
        try:
            if _bucket_region(s3, bucket) != ctx.region:
                continue
            count, size, cost, oldest = _stale_uploads(s3, name, cutoff)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in _SKIPPABLE:
                continue
            raise
        if not count:
            continue
        gib = size / 1024**3
        findings.append(
            Finding(
                check="s3-incomplete-uploads",
                resource_type="S3 bucket",
                resource_id=name,
                region=ctx.region,
                monthly_cost=cost,
                reason=f"{count} unfinished upload{'s' if count != 1 else ''} holding "
                f"{gib:,.2f} GiB, oldest started {(ctx.now - oldest).days} days ago",
                action="Add a lifecycle rule that aborts incomplete uploads after 7 days",
                details={"uploads": count, "size_bytes": size},
            )
        )
    return findings
