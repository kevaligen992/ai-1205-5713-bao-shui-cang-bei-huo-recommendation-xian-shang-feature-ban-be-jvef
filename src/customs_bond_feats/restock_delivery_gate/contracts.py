"""Data contracts for cutting-edge restock delivery gating and frame reproduction."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from customs_bond_feats.restock_feature_packer.contracts import PackedFeatureFrame

# Delivery status codes surfaced by the gate.
DELIVERED = "DELIVERED_READY"
BLOCKED_BASELINE_MISSING = "BLOCKED_BASELINE_MISSING"
BLOCKED_CALIBER_MISMATCH = "BLOCKED_CALIBER_MISMATCH"
BLOCKED_NO_SCHEMA = "BLOCKED_NO_EFFECTIVE_SCHEMA"
BLOCKED_FRAME_INCONSISTENT = "BLOCKED_FRAME_TERMS_MIXED"


@dataclass(frozen=True, slots=True)
class DeliveryItem:
    """One restock packing item submitted for a single delivery batch."""

    sku_id: str
    seller_id: str
    port_code: str
    category_code: str
    hs_code: str
    duty_rate: float
    declared_value_cny: float
    source_version: str
    sequence: tuple[dict[str, Any], ...]
    observed_clearance_hours: float | None
    observed_turnover_rate: float | None
    observed_observations: int
    raw_logit: float
    event_ts: str


@dataclass(frozen=True, slots=True)
class DeliveryDecision:
    """Per-SKU deliverability verdict bound to a single tariff + baseline caliber."""

    sku_id: str
    batch_id: str
    deliverable: bool
    status_code: str
    schema_version: str
    schema_hash: str
    baseline_schema_hash: str
    tariff_source_version: str
    frame_digest: str
    fallback_tier: str
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
    frame: PackedFeatureFrame | None = None

    def to_dict(self, include_frame: bool = False) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("frame", None)
        if include_frame and self.frame is not None:
            payload["frame"] = self.frame.to_dict()
        return payload


@dataclass(frozen=True, slots=True)
class DeliveryBatchResult:
    """Batch-level delivery outcome guaranteeing a single shared caliber."""

    batch_id: str
    as_of_ts: str
    schema_version: str
    schema_hash: str
    total_items: int
    delivered_count: int
    blocked_count: int
    decisions: tuple[DeliveryDecision, ...]
    batch_digest: str

    def to_dict(self, include_frames: bool = False) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "as_of_ts": self.as_of_ts,
            "schema_version": self.schema_version,
            "schema_hash": self.schema_hash,
            "total_items": self.total_items,
            "delivered_count": self.delivered_count,
            "blocked_count": self.blocked_count,
            "batch_digest": self.batch_digest,
            "decisions": [d.to_dict(include_frame=include_frames) for d in self.decisions],
        }


@dataclass(frozen=True, slots=True)
class DeliveryReplayResult:
    """Reproduction verdict for a previously delivered frame."""

    delivery_id: str
    sku_id: str
    batch_id: str
    schema_version: str
    schema_hash: str
    expected_frame_digest: str
    reproduced_frame_digest: str
    reproducible: bool
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
