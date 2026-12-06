"""Unit tests for tariff_bin_bridge (cross-version bucket bridge, Welford stats, schema cache)."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal

from customs_bond_feats.tariff_bin_bridge import (
    TariffBinBridgeService,
    TariffBracket,
    TariffSample,
)


def _v1_brackets() -> tuple[TariffBracket, ...]:
    return (
        TariffBracket("v1_b0", "zero", 0.0, 0.05, 0.0, 0.2),
        TariffBracket("v1_b1", "low", 0.05, 0.1, 0.2, 0.4),
        TariffBracket("v1_b2", "std", 0.1, 0.18, 0.4, 0.65),
        TariffBracket("v1_b3", "mid", 0.18, 0.28, 0.65, 0.85),
        TariffBracket("v1_b4", "high", 0.28, 0.5, 0.85, 1.0),
    )


def _v2_brackets() -> tuple[TariffBracket, ...]:
    return (
        TariffBracket("v2_b0", "zero_band", 0.0, 0.03, 0.0, 0.12),
        TariffBracket("v2_b1", "maternal", 0.03, 0.07, 0.12, 0.26),
        TariffBracket("v2_b2", "cbec_91", 0.07, 0.105, 0.26, 0.42),
        TariffBracket("v2_b3", "cbec_119", 0.105, 0.14, 0.42, 0.58),
        TariffBracket("v2_b4", "health", 0.14, 0.2, 0.58, 0.72),
        TariffBracket("v2_b5", "skin", 0.2, 0.26, 0.72, 0.84),
        TariffBracket("v2_b6", "cosmetics", 0.26, 0.35, 0.84, 0.94),
        TariffBracket("v2_b7", "luxury", 0.35, 0.5, 0.94, 1.0),
    )


class TestTariffBinBridge(unittest.TestCase):
    def test_v1_to_v2_probability_mass_conservation(self) -> None:
        svc = TariffBinBridgeService()
        svc.fit_duty_stats([0.091, 0.119, 0.231, 0.265])
        aligned = svc.align_sample(
            TariffSample("SKU-1", "33049900", 0.231, 320.0, "v1", "hash_v2"),
            source_brackets=_v1_brackets(),
            target_brackets=_v2_brackets(),
            target_version="v2",
        )
        self.assertEqual(len(aligned.target_distribution), 8)
        self.assertAlmostEqual(sum(aligned.target_distribution), 1.0, places=10)
        self.assertEqual(aligned.source_bucket_id, "v1_b3")
        self.assertGreater(aligned.target_distribution[5], 0.5)

    def test_histogram_projection_conserves_total_mass(self) -> None:
        v1_hist = [0.15, 0.25, 0.35, 0.20, 0.05]
        v2_hist = TariffBinBridgeService.bridge_histogram(v1_hist, _v1_brackets(), _v2_brackets())
        self.assertEqual(len(v2_hist), 8)
        self.assertAlmostEqual(sum(v2_hist), sum(v1_hist), places=12)

    def test_welford_large_offset_anti_catastrophic_cancellation(self) -> None:
        """Welford matches exact Decimal oracle on 1e5 offset where naive E[x^2]-E[x]^2 loses precision."""
        values = [100000.0 + 0.001 * i for i in range(1, 21)]
        svc = TariffBinBridgeService(normalization_eps=1e-8)
        stats = svc.fit_duty_stats(values, eps=1e-8)

        dec_vals = [Decimal("100000") + Decimal("0.001") * Decimal(i) for i in range(1, 21)]
        dec_mean = sum(dec_vals) / Decimal(len(dec_vals))
        dec_var = sum((v - dec_mean) ** 2 for v in dec_vals) / Decimal(len(dec_vals))
        oracle_std = math.sqrt(float(dec_var) + 1e-8)

        self.assertAlmostEqual(stats.mean, float(dec_mean), places=9)
        self.assertAlmostEqual(stats.safe_std, oracle_std, places=9)
        self.assertTrue(math.isfinite(stats.normalize(values[0])))

    def test_welford_zero_variance_constant_feature_safe(self) -> None:
        """zero-variance constant inputs keep eps inside sqrt(var + eps) without NaN or div-by-zero."""
        svc = TariffBinBridgeService(normalization_eps=1e-8)
        stats = svc.fit_duty_stats([0.119, 0.119, 0.119, 0.119], eps=1e-8)
        self.assertEqual(stats.variance, 0.0)
        self.assertAlmostEqual(stats.safe_std, 1e-4, places=10)
        self.assertEqual(stats.normalize(0.119), 0.0)

    def test_extreme_and_non_finite_duty_rates_clamped(self) -> None:
        svc = TariffBinBridgeService()
        svc.fit_duty_stats([0.1, 0.2])
        low_res = svc.align_sample(
            TariffSample("SKU-LOW", "0101", -0.05, 50.0, "v1", "h1"),
            _v1_brackets(),
            _v2_brackets(),
            "v2",
        )
        self.assertEqual(low_res.diagnostic_code, "CLAMPED_LOW_DUTY")
        nan_res = svc.align_sample(
            TariffSample("SKU-NAN", "0101", float("nan"), 50.0, "v1", "h1"),
            _v1_brackets(),
            _v2_brackets(),
            "v2",
        )
        self.assertEqual(nan_res.diagnostic_code, "ERR_NON_FINITE_DUTY_RATE")
        self.assertAlmostEqual(sum(nan_res.target_distribution), 1.0, places=10)

    def test_schema_hash_cache_invalidation(self) -> None:
        """changing schema_hash invalidates cached tariff bucket alignments."""
        svc = TariffBinBridgeService()
        svc.fit_duty_stats([0.119, 0.231])
        s1 = TariffSample("SKU-A", "3304", 0.231, 300.0, "v1", "hash_old")
        first = svc.align_sample(s1, _v1_brackets(), _v2_brackets(), "v2")
        second = svc.align_sample(s1, _v1_brackets(), _v2_brackets(), "v2")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        svc.invalidate_cache("hash_new", reason="upgrade_v21")
        s2 = TariffSample("SKU-A", "3304", 0.231, 300.0, "v1", "hash_new")
        third = svc.align_sample(s2, _v1_brackets(), _v2_brackets(), "v2")
        self.assertFalse(third.cache_hit)
        self.assertEqual(svc.cache_stats().invalidations, 1)


if __name__ == "__main__":
    unittest.main()
