"""Data contracts for cross-version HS tariff bucket bridging and Welford normalization."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class TariffBracket:
    """Versioned tariff bucket boundary specification."""

    bucket_id: str
    label: str
    lower_rate: float
    upper_rate: float
    quantile_low: float
    quantile_high: float

    def width(self) -> float:
        return max(1e-12, self.upper_rate - self.lower_rate)


@dataclass(frozen=True, slots=True)
class TariffSample:
    """Single SKU tariff observation entering cross-version alignment."""

    sku_id: str
    hs_code: str
    duty_rate: float
    declared_value_cny: float
    source_version: str
    schema_hash: str


@dataclass(frozen=True, slots=True)
class WelfordRunningStats:
    """Numerically stable single-pass Welford online moments."""

    count: int
    mean: float
    m2: float
    min_val: float
    max_val: float
    eps: float = 1e-8

    @property
    def variance(self) -> float:
        if self.count <= 0:
            return 0.0
        return max(0.0, self.m2 / float(self.count))

    @property
    def safe_std(self) -> float:
        import math

        return math.sqrt(self.variance + self.eps)

    def normalize(self, value: float) -> float:
        if self.count <= 0:
            return 0.0
        return (value - self.mean) / self.safe_std


@dataclass(frozen=True, slots=True)
class AlignedTariffVector:
    """Cross-version aligned tariff probability distribution and normalized duty score."""

    sku_id: str
    hs_code: str
    source_version: str
    target_version: str
    schema_hash: str
    source_bucket_id: str
    target_bucket_ids: tuple[str, ...]
    target_distribution: tuple[float, ...]
    expected_tariff_quantile: float
    normalized_duty_z: float
    cache_hit: bool
    diagnostic_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BridgeCacheStats:
    """Inspection summary for schema-hash keyed tariff bridge cache."""

    active_schema_hash: str
    entries: int
    hits: int
    misses: int
    invalidations: int
