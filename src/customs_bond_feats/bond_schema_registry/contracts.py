"""Explicit data contracts for customs bond feature schema registry."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from customs_bond_feats.core.bond_sqlite import canonical_digest, parse_utc_timestamp


@dataclass(frozen=True, slots=True)
class EffectiveWindow:
    """Half-open UTC effective window [start_ts, end_ts) for a schema version."""

    start_ts: str
    end_ts: str

    def validate(self) -> None:
        start_dt = parse_utc_timestamp(self.start_ts)
        end_dt = parse_utc_timestamp(self.end_ts)
        if start_dt >= end_dt:
            raise ValueError(
                f"Invalid half-open window [{self.start_ts}, {self.end_ts}): start must precede end"
            )

    def contains(self, instant_ts: str) -> bool:
        """Return True iff instant_ts lies inside half-open [start_ts, end_ts)."""
        instant = parse_utc_timestamp(instant_ts)
        start_dt = parse_utc_timestamp(self.start_ts)
        end_dt = parse_utc_timestamp(self.end_ts)
        return start_dt <= instant < end_dt

    def overlaps(self, other: "EffectiveWindow") -> bool:
        """Detect overlap between two half-open intervals [s1, e1) and [s2, e2)."""
        s1 = parse_utc_timestamp(self.start_ts)
        e1 = parse_utc_timestamp(self.end_ts)
        s2 = parse_utc_timestamp(other.start_ts)
        e2 = parse_utc_timestamp(other.end_ts)
        return max(s1, s2) < min(e1, e2)


@dataclass(frozen=True, slots=True)
class TariffBucketSpec:
    """Single HS tariff bracket definition within a schema version."""

    bucket_id: str
    label: str
    lower_rate: float
    upper_rate: float
    quantile_low: float
    quantile_high: float

    def validate(self) -> None:
        if self.lower_rate >= self.upper_rate:
            raise ValueError(f"Bucket {self.bucket_id}: lower_rate must be < upper_rate")
        if not (0.0 <= self.quantile_low < self.quantile_high <= 1.0):
            raise ValueError(f"Bucket {self.bucket_id}: invalid quantile bounds")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SchemaVersionRecord:
    """Immutable snapshot of a registered feature contract version."""

    schema_version: str
    schema_hash: str
    state_version: int
    effective_window: EffectiveWindow
    buckets: tuple[TariffBucketSpec, ...]
    feature_columns: tuple[str, ...]
    normalization_eps: float
    status: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "schema_hash": self.schema_hash,
            "state_version": self.state_version,
            "effective_window": {
                "start_ts": self.effective_window.start_ts,
                "end_ts": self.effective_window.end_ts,
            },
            "buckets": [bucket.to_dict() for bucket in self.buckets],
            "feature_columns": list(self.feature_columns),
            "normalization_eps": self.normalization_eps,
            "status": self.status,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class SchemaUpgradeRequest:
    """Optimistic schema version upgrade request."""

    target_version: str
    expected_state_version: int
    effective_start: str
    effective_end: str
    buckets: tuple[TariffBucketSpec, ...]
    feature_columns: tuple[str, ...]
    normalization_eps: float = 1e-8
    reason: str = "tariff_contract_upgrade"
    allow_replace_version: bool = False


@dataclass(frozen=True, slots=True)
class SchemaUpgradeReceipt:
    """Structured result of a schema upgrade commit or conflict rejection."""

    upgraded: bool
    previous_version: str
    previous_hash: str
    new_version: str
    new_hash: str
    new_state_version: int
    overlap_conflicts: tuple[str, ...] = field(default_factory=tuple)
    invalidated_modules: tuple[str, ...] = field(default_factory=tuple)
    error_code: str = "OK"
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SchemaLifecycleReceipt:
    """Structured result of a pre-registration, activation, or rollback lifecycle change."""

    committed: bool
    action: str
    previous_version: str
    previous_hash: str
    new_version: str
    new_hash: str
    state_version: int
    new_status: str
    invalidated_modules: tuple[str, ...] = field(default_factory=tuple)
    error_code: str = "OK"
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SchemaRollbackRequest:
    """Optimistic request to restore a previously registered version as the serving head."""

    target_version: str
    expected_state_version: int
    reason: str = "schema_rollback"


def compute_schema_hash(
    schema_version: str,
    buckets: tuple[TariffBucketSpec, ...],
    feature_columns: tuple[str, ...],
    normalization_eps: float,
) -> str:
    """Compute canonical SHA-256 schema fingerprint used for downstream cache keys."""
    canonical_payload = {
        "schema_version": schema_version,
        "normalization_eps": round(float(normalization_eps), 15),
        "feature_columns": list(feature_columns),
        "buckets": [
            {
                "bucket_id": b.bucket_id,
                "label": b.label,
                "lower_rate": round(float(b.lower_rate), 10),
                "upper_rate": round(float(b.upper_rate), 10),
                "quantile_low": round(float(b.quantile_low), 10),
                "quantile_high": round(float(b.quantile_high), 10),
            }
            for b in buckets
        ],
    }
    return canonical_digest(canonical_payload)[:16]
