"""Data contracts for strict point-in-time Out-of-Fold customs clearance encoding."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ClearanceEvent:
    """Single customs declaration and release telemetry event."""

    event_id: str
    seller_id: str
    port_code: str
    category_code: str
    declare_ts: str
    release_ts: str | None
    clearance_hours: float | None
    inspected: bool
    fold_id: int
    split: str = "train"


@dataclass(frozen=True, slots=True)
class OOFFeatureRow:
    """Leakage-free clearance SLA and inspection features for one declaration."""

    event_id: str
    seller_id: str
    port_code: str
    category_code: str
    split: str
    fold_id: int
    oof_port_cat_mean_hours: float
    oof_seller_inspect_rate: float
    history_count: int
    seller_history_count: int
    blocked_future_releases: int
    blocked_same_fold: int
    blocked_non_train: int
    fallback_used: bool
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class LeakageAuditReport:
    """Audit summary proving zero future-release or train-test leakage."""

    total_events: int
    encoded_rows: int
    valid_history_links: int
    blocked_future_releases: int
    blocked_same_fold: int
    blocked_non_train: int
    invariant_passed: bool
    violations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
