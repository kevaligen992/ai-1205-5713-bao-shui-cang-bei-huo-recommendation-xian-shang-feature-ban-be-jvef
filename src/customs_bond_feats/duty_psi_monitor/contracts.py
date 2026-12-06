"""Data contracts for PSI distribution drift monitoring, ECE calibration, and OOD gating."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class DistributionSummary:
    """PSI/KS drift and zero-positive-safe coverage report for a monitored feature."""

    feature_name: str
    schema_hash: str
    sample_count: int
    positive_count: int
    psi: float
    ks_stat: float
    positive_rate: float | None
    pr_auc: float | None
    coverage_rate: float
    status_code: str
    alert_level: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CalibrationSummary:
    """Temperature scaling calibration summary with ECE before/after and empty-positive safety."""

    temperature: float
    ece_before: float
    ece_after: float
    nll_before: float
    nll_after: float
    sample_count: int
    positive_count: int
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class OODProfile:
    """In-distribution Welford reference profile for diagonal Mahalanobis gating."""

    means: tuple[float, ...]
    stds: tuple[float, ...]
    sample_count: int


@dataclass(frozen=True, slots=True)
class OODScoreResult:
    """OOD distance, stable energy score, and calibrated confidence decision for one SKU."""

    sku_id: str
    mahalanobis_diag_dist: float
    energy_score: float
    raw_confidence: float
    calibrated_confidence: float
    is_ood: bool
    fallback_triggered: bool
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
