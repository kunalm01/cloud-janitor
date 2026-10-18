"""Data types shared by every check, the scanner, and the reporters."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass(frozen=True)
class Finding:
    """One resource that costs money and looks unused.

    `monthly_cost` is an estimate in USD based on on-demand list prices. It is meant for
    ranking and rough sizing, not for reconciling against a bill.
    """

    check: str
    resource_type: str
    resource_id: str
    region: str
    monthly_cost: float
    reason: str
    action: str
    name: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def at_stake(self) -> float:
        """What this finding is worth a month: its cost now, or a charge that is coming.

        A warning about a future charge costs nothing today but carries the projected amount
        in `details["projected_monthly"]`; filtering and ranking by size use this value.
        """
        return max(self.monthly_cost, float(self.details.get("projected_monthly") or 0))


@dataclass(frozen=True)
class ScanContext:
    """Settings a check needs besides the AWS client.

    `now` is passed in so age-based rules are deterministic in tests.
    """

    region: str
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    snapshot_age_days: int = 180
    stopped_days: int = 30
    idle_days: int = 7
    upload_age_days: int = 7


def name_tag(tags: list[dict[str, str]] | None) -> str:
    """Return the value of the `Name` tag, or an empty string when there is none."""
    for tag in tags or []:
        if tag.get("Key") == "Name":
            return tag.get("Value", "")
    return ""
