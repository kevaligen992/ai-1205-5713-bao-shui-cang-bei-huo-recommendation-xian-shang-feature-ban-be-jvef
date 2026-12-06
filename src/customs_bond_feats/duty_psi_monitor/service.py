"""Public service facade for PSI drift monitoring, temperature calibration, and OOD gating."""

from __future__ import annotations

from typing import Sequence

from customs_bond_feats.duty_psi_monitor.contracts import (
    CalibrationSummary,
    DistributionSummary,
    OODProfile,
    OODScoreResult,
)
from customs_bond_feats.duty_psi_monitor.psi_detector import (
    compute_psi_and_ks,
    evaluate_ood_sample,
    fit_ood_profile,
    fit_temperature_scaler,
)


class DutyPSIMonitorService:
    """Monitors tariff/turnover drift, calibrates model logits, and flags OOD anomalies."""

    def __init__(
        self,
        psi_warn: float = 0.1,
        psi_critical: float = 0.25,
        dist_threshold: float = 4.2,
        energy_threshold: float = -0.35,
    ) -> None:
        self._psi_warn = float(psi_warn)
        self._psi_critical = float(psi_critical)
        self._dist_threshold = float(dist_threshold)
        self._energy_threshold = float(energy_threshold)
        self._temperature = 1.0
        self._ood_profile = OODProfile(means=(), stds=(), sample_count=0)

    @property
    def temperature(self) -> float:
        return self._temperature

    @property
    def ood_profile(self) -> OODProfile:
        return self._ood_profile

    def calibrate_temperature(
        self,
        logits: Sequence[float],
        labels: Sequence[int],
    ) -> CalibrationSummary:
        """Fit scalar temperature on validation logits/labels and update active scaler."""
        summary = fit_temperature_scaler(logits, labels)
        self._temperature = summary.temperature
        return summary

    def fit_in_distribution_profile(self, feature_matrix: Sequence[Sequence[float]]) -> OODProfile:
        """Fit Welford diagonal Mahalanobis profile over clean in-distribution SKU vectors."""
        self._ood_profile = fit_ood_profile(feature_matrix)
        return self._ood_profile

    def evaluate_drift(
        self,
        reference_values: Sequence[float],
        serving_values: Sequence[float],
        feature_name: str,
        schema_hash: str,
        labels: Sequence[int] | None = None,
        scores: Sequence[float] | None = None,
    ) -> DistributionSummary:
        """Evaluate PSI, KS, and empty-positive-safe metrics on serving vs reference."""
        return compute_psi_and_ks(
            reference_values=reference_values,
            serving_values=serving_values,
            feature_name=feature_name,
            schema_hash=schema_hash,
            labels=labels,
            scores=scores,
            psi_warn=self._psi_warn,
            psi_critical=self._psi_critical,
        )

    def score_ood(
        self,
        sku_id: str,
        features: Sequence[float],
        raw_logit: float,
    ) -> OODScoreResult:
        """Score a single SKU for OOD rejection and calibrated confidence."""
        return evaluate_ood_sample(
            sku_id=sku_id,
            features=features,
            raw_logit=raw_logit,
            profile=self._ood_profile,
            temperature=self._temperature,
            dist_threshold=self._dist_threshold,
            energy_threshold=self._energy_threshold,
        )
