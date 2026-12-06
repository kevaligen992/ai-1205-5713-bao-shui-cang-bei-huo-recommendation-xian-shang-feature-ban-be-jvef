"""Data contracts for batch-invariant bonded warehouse restock feature frame packing."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class SkuTurnoverSequencePoint:
    """Single daily inventory and sales telemetry point for one SKU."""

    ts: str
    daily_units_sold: float
    on_hand_qty: int
    in_transit_qty: int
    valid: bool = True


@dataclass(frozen=True, slots=True)
class SkuPackInput:
    """Upstream-aligned SKU inputs ready for final restock feature frame assembly."""

    sku_id: str
    seller_id: str
    port_code: str
    category_code: str
    hs_code: str
    schema_hash: str
    sequence: tuple[SkuTurnoverSequencePoint, ...]
    aligned_tariff_dist: tuple[float, ...]
    oof_clearance_hours: float
    normalized_duty_z: float
    imputed_clearance_hours: float
    imputed_turnover_rate: float
    blended_confidence: float
    fallback_tier: str
    is_ood: bool = False


@dataclass(frozen=True, slots=True)
class PackedFeatureFrame:
    """Batch-invariant model-ready feature frame with explicit padding mask."""

    sku_id: str
    schema_hash: str
    seq_len_valid: int
    seq_len_padded: int
    sequence_mask: tuple[int, ...]
    padded_sales_seq: tuple[float, ...]
    turnover_welford_mean: float
    turnover_welford_std: float
    masked_last_velocity: float
    days_of_supply: float
    feature_names: tuple[str, ...]
    feature_vector: tuple[float, ...]
    fallback_tier: str
    is_ood: bool
    cache_hit: bool
    diagnostic_codes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BatchPackOutput:
    """Batch container of packed feature frames with invariance verification digest."""

    batch_size: int
    max_seq_len: int
    schema_hash: str
    frames: tuple[PackedFeatureFrame, ...]
    batch_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_size": self.batch_size,
            "max_seq_len": self.max_seq_len,
            "schema_hash": self.schema_hash,
            "batch_digest": self.batch_digest,
            "frames": [frame.to_dict() for frame in self.frames],
        }


@dataclass(frozen=True, slots=True)
class PackerCacheStats:
    """Cache hit/miss and invalidation counters for feature frame packer."""

    active_schema_hash: str
    entries: int
    hits: int
    misses: int
    invalidations: int
