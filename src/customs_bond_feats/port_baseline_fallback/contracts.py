"""Data contracts for hierarchical customs port-category baseline fallback."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class PortCategoryBaseline:
    """Clearance SLA and turnover prior for a bonded port and product category."""

    port_code: str
    category_code: str
    schema_version: str
    schema_hash: str
    effective_window_start: str
    effective_window_end: str
    sample_count: int
    median_clearance_hours: float
    p90_clearance_hours: float
    baseline_turnover_rate: float
    baseline_duty_rate: float
    confidence_weight: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class FallbackQuery:
    """Input telemetry for hierarchical port-category baseline imputation."""

    sku_id: str
    port_code: str
    category_code: str
    event_ts: str
    schema_hash: str
    observed_clearance_hours: float | None
    observed_turnover_rate: float | None
    observed_duty_rate: float | None
    observed_observations: int
    is_ood: bool = False


@dataclass(frozen=True, slots=True)
class FallbackImputationResult:
    """Imputed clearance SLA, turnover, and duty priors with tier and cache provenance."""

    sku_id: str
    port_code: str
    category_code: str
    schema_hash: str
    fallback_tier: str
    imputed_clearance_hours: float
    imputed_turnover_rate: float
    imputed_duty_rate: float
    blended_confidence: float
    cache_hit: bool
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PortFallbackCacheStats:
    """Cache and schema-invalidation metrics for port baseline lookup."""

    active_schema_hash: str
    indexed_baselines: int
    cache_entries: int
    hits: int
    misses: int
    invalidations: int
