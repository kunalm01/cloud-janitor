from dataclasses import replace
from datetime import timedelta

from cloud_janitor.checks import ebs
from tests.conftest import REGION


def _volume(ec2, size=100, volume_type="gp2", name=None):
    kwargs = {"AvailabilityZone": f"{REGION}a", "Size": size, "VolumeType": volume_type}
    if name:
        kwargs["TagSpecifications"] = [
            {"ResourceType": "volume", "Tags": [{"Key": "Name", "Value": name}]}
        ]
    return ec2.create_volume(**kwargs)["VolumeId"]


def _attached_volume(ec2, ami_id, size=100, volume_type="gp2"):
    instance = ec2.run_instances(ImageId=ami_id, MinCount=1, MaxCount=1)["Instances"][0]
    vol = _volume(ec2, size, volume_type)
    ec2.attach_volume(VolumeId=vol, InstanceId=instance["InstanceId"], Device="/dev/sdf")
    return vol


class TestUnattachedVolumes:
    def test_flags_available_volume_with_cost_and_name(self, ec2, clients, ctx):
        vol = _volume(ec2, size=500, volume_type="gp3", name="old-db-data")

        [finding] = ebs.unattached_volumes(clients, ctx)

        assert finding.resource_id == vol
        assert finding.name == "old-db-data"
        assert finding.monthly_cost == 40.0
        assert "500 GiB gp3" in finding.reason

    def test_ignores_attached_volume(self, ec2, clients, ctx, ami_id):
        _attached_volume(ec2, ami_id)
        assert ebs.unattached_volumes(clients, ctx) == []


class TestGp2Volumes:
    def test_reports_saving_from_moving_to_gp3(self, ec2, clients, ctx, ami_id):
        vol = _attached_volume(ec2, ami_id, size=1000)

        findings = [f for f in ebs.gp2_volumes(clients, ctx) if f.resource_id == vol]

        # gp2 1000 GiB = $100. gp3 1000 GiB = $80 plus 0 extra IOPS (3000 baseline matches).
        assert len(findings) == 1
        assert findings[0].monthly_cost == 20.0

    def test_large_gp2_includes_extra_gp3_iops(self, ec2, clients, ctx, ami_id):
        vol = _attached_volume(ec2, ami_id, size=2000)

        [finding] = [f for f in ebs.gp2_volumes(clients, ctx) if f.resource_id == vol]

        # gp2 baseline is 6000 IOPS; gp3 charges for 3000 above the free tier.
        assert finding.monthly_cost == round(200 - (160 + 3000 * 0.005), 2)

    def test_skips_gp3_and_unattached_volumes(self, ec2, clients, ctx, ami_id):
        gp3 = _attached_volume(ec2, ami_id, volume_type="gp3")
        loose = _volume(ec2, volume_type="gp2")

        ids = {f.resource_id for f in ebs.gp2_volumes(clients, ctx)}

        assert gp3 not in ids
        assert loose not in ids

    def test_skips_volumes_on_stopped_instances(self, ec2, clients, ctx, ami_id):
        instance = ec2.run_instances(ImageId=ami_id, MinCount=1, MaxCount=1)["Instances"][0]
        vol = _volume(ec2, size=500)
        ec2.attach_volume(VolumeId=vol, InstanceId=instance["InstanceId"], Device="/dev/sdf")
        ec2.stop_instances(InstanceIds=[instance["InstanceId"]])

        assert vol not in {f.resource_id for f in ebs.gp2_volumes(clients, ctx)}


class TestOrphanedSnapshots:
    def _orphan(self, ec2, size=50):
        vol = _volume(ec2, size=size)
        snap = ec2.create_snapshot(VolumeId=vol)["SnapshotId"]
        ec2.delete_volume(VolumeId=vol)
        return snap

    def test_flags_old_snapshot_of_deleted_volume(self, ec2, clients, ctx):
        snap = self._orphan(ec2, size=200)
        later = replace(ctx, now=ctx.now + timedelta(days=365))

        [finding] = [f for f in ebs.orphaned_snapshots(clients, later) if f.resource_id == snap]

        assert finding.monthly_cost == 10.0
        assert finding.details["age_days"] >= 364

    def test_ignores_recent_snapshot(self, ec2, clients, ctx):
        snap = self._orphan(ec2)
        assert snap not in {f.resource_id for f in ebs.orphaned_snapshots(clients, ctx)}

    def test_ignores_snapshot_whose_volume_still_exists(self, ec2, clients, ctx):
        vol = _volume(ec2)
        snap = ec2.create_snapshot(VolumeId=vol)["SnapshotId"]
        later = replace(ctx, now=ctx.now + timedelta(days=365))

        assert snap not in {f.resource_id for f in ebs.orphaned_snapshots(clients, later)}

    def test_ignores_snapshot_used_by_ami(self, ec2, clients, ctx):
        image_id = ec2.register_image(Name="golden-image", RootDeviceName="/dev/xvda")["ImageId"]
        image = ec2.describe_images(ImageIds=[image_id])["Images"][0]
        snap = image["BlockDeviceMappings"][0]["Ebs"]["SnapshotId"]
        later = replace(ctx, now=ctx.now + timedelta(days=365))

        assert snap not in {f.resource_id for f in ebs.orphaned_snapshots(clients, later)}
