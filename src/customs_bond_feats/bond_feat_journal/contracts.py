"""Data contracts for feature schema journal, run reconciliation, and OOD quarantine."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class JournalEvent:
    """Immutable audit log entry for schema transitions and cache invalidations."""

    event_id: str
    event_type: str
    schema_version: str
    schema_hash: str
    module_name: str
    detail: str
    payload_digest: str
    status: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class RunManifest:
    """End-to-end pipeline run reconciliation manifest."""

    run_id: str
    schema_version: str
    schema_hash: str
    total_skus: int
    packed_skus: int
    fallback_skus: int
    ood_rejected_skus: int
    leakage_blocked_count: int
    zero_positive_buckets: int
    cache_invalidations: int
    batch_invariance_max_diff: float
    manifest_digest: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class QuarantineItem:
    """Quarantined SKU or telemetry record flagged during feature verification."""

    sku_id: str
    reason_code: str
    raw_summary: str
    schema_hash: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class DeliveredFrameRecord:
    """Immutable snapshot of one delivered feature frame enabling post-restart replay."""

    delivery_id: str
    batch_id: str
    sku_id: str
    schema_version: str
    schema_hash: str
    baseline_schema_hash: str
    tariff_source_version: str
    input_digest: str
    frame_digest: str
    status_code: str
    input_json: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BatchDeliveryManifest:
    """Per-batch delivery manifest recording the shared caliber that produced it."""

    batch_id: str
    schema_version: str
    schema_hash: str
    as_of_ts: str
    total_items: int
    delivered_count: int
    blocked_count: int
    batch_digest: str
    decision_json: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

