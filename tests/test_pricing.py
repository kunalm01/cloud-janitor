import pytest

from cloud_janitor import pricing


def test_hourly_to_monthly_uses_730_hours():
    assert pricing.hourly_to_monthly(0.005) == 3.65
    assert pricing.hourly_to_monthly(pricing.NAT_GATEWAY_HOUR) == 32.85


@pytest.mark.parametrize(
    ("volume_type", "size", "iops", "throughput", "expected"),
    [
        ("gp2", 100, 0, 0, 10.0),
        ("gp3", 100, 3000, 125, 8.0),
        ("gp3", 100, 4000, 250, 8.0 + 1000 * 0.005 + 125 * 0.04),
        ("io2", 100, 1000, 0, 12.5 + 65.0),
        ("sc1", 1000, 0, 0, 15.0),
    ],
)
def test_ebs_volume_monthly(volume_type, size, iops, throughput, expected):
    assert pricing.ebs_volume_monthly(volume_type, size, iops, throughput) == round(expected, 2)


def test_unknown_volume_type_falls_back_to_gp2_price():
    assert pricing.ebs_volume_monthly("mystery", 10) == 1.0


def test_snapshot_monthly_by_tier():
    assert pricing.snapshot_monthly(100) == 5.0
    assert pricing.snapshot_monthly(100, "archive") == 1.25
