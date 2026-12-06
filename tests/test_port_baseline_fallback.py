"""Unit tests for port_baseline_fallback (hierarchical imputation, half-open windows, cache invalidation)."""

from __future__ import annotations

import unittest

from customs_bond_feats.port_baseline_fallback import (
    FallbackQuery,
    PortBaselineFallbackService,
)


def _sample_baselines() -> list[dict[str, object]]:
    return [
        {
            "port_code": "HGH_BOND",
            "category_code": "cosmetics",
            "schema_version": "v2",
            "effective_window_start": "2026-01-01T00:00:00Z",
            "effective_window_end": "2027-01-01T00:00:00Z",
            "sample_count": 400,
            "median_clearance_hours": 8.4,
            "p90_clearance_hours": 16.0,
            "baseline_turnover_rate": 0.24,
            "baseline_duty_rate": 0.231,
            "confidence_weight": 0.92,
        },
        {
            "port_code": "HGH_BOND",
            "category_code": "milk_powder",
            "schema_version": "v2",
            "effective_window_start": "2026-01-01T00:00:00Z",
            "effective_window_end": "2027-01-01T00:00:00Z",
            "sample_count": 200,
            "median_clearance_hours": 11.6,
            "p90_clearance_hours": 20.5,
            "baseline_turnover_rate": 0.29,
            "baseline_duty_rate": 0.091,
            "confidence_weight": 0.89,
        },
    ]


class TestPortBaselineFallback(unittest.TestCase):
    def test_cold_start_uses_port_category_baseline(self) -> None:
        svc = PortBaselineFallbackService(shrinkage_k=4.0, min_direct_observations=3)
        svc.load_baselines(_sample_baselines(), schema_hash="h_v2")
        res = svc.impute(
            FallbackQuery(
                sku_id="SKU-COLD",
                port_code="HGH_BOND",
                category_code="cosmetics",
                event_ts="2026-02-05T10:00:00Z",
                schema_hash="h_v2",
                observed_clearance_hours=None,
                observed_turnover_rate=None,
                observed_duty_rate=None,
                observed_observations=0,
            )
        )
        self.assertEqual(res.fallback_tier, "PORT_CATEGORY_BASELINE")
        self.assertAlmostEqual(res.imputed_clearance_hours, 8.4, places=6)
        self.assertIn("COLD_START", res.reason_code)

    def test_port_global_and_network_prior_cascade(self) -> None:
        svc = PortBaselineFallbackService()
        svc.load_baselines(_sample_baselines(), schema_hash="h_v2")
        port_global = svc.impute(
            FallbackQuery(
                sku_id="SKU-NEWCAT",
                port_code="HGH_BOND",
                category_code="supplements",
                event_ts="2026-02-05T10:00:00Z",
                schema_hash="h_v2",
                observed_clearance_hours=None,
                observed_turnover_rate=None,
                observed_duty_rate=None,
                observed_observations=0,
            )
        )
        self.assertEqual(port_global.fallback_tier, "PORT_GLOBAL_BASELINE")
        expected_weighted = (8.4 * 400 + 11.6 * 200) / 600.0
        self.assertAlmostEqual(port_global.imputed_clearance_hours, expected_weighted, places=4)

        net_prior = svc.impute(
            FallbackQuery(
                sku_id="SKU-UNKNOWN",
                port_code="XMN_BOND",
                category_code="pet_food",
                event_ts="2026-02-05T10:00:00Z",
                schema_hash="h_v2",
                observed_clearance_hours=None,
                observed_turnover_rate=None,
                observed_duty_rate=None,
                observed_observations=0,
            )
        )
        self.assertEqual(net_prior.fallback_tier, "NETWORK_PRIOR_SAFE")

    def test_ood_forces_baseline_ignoring_corrupt_observed_hours(self) -> None:
        """OOD-flagged SKUs discard corrupted direct telemetry and use port baseline."""
        svc = PortBaselineFallbackService()
        svc.load_baselines(_sample_baselines(), schema_hash="h_v2")
        res = svc.impute(
            FallbackQuery(
                sku_id="SKU-OOD",
                port_code="HGH_BOND",
                category_code="cosmetics",
                event_ts="2026-02-05T10:00:00Z",
                schema_hash="h_v2",
                observed_clearance_hours=240.0,
                observed_turnover_rate=0.99,
                observed_duty_rate=0.49,
                observed_observations=5,
                is_ood=True,
            )
        )
        self.assertEqual(res.fallback_tier, "PORT_CATEGORY_BASELINE")
        self.assertAlmostEqual(res.imputed_clearance_hours, 8.4, places=6)
        self.assertTrue(res.reason_code.startswith("OOD_FORCE_"))

    def test_half_open_window_boundary_excludes_expired_baseline(self) -> None:
        """exact end_ts instant is excluded from half-open [start, end) baseline window."""
        svc = PortBaselineFallbackService()
        svc.load_baselines(_sample_baselines(), schema_hash="h_v2")
        at_end = svc.impute(
            FallbackQuery(
                sku_id="SKU-BOUND",
                port_code="HGH_BOND",
                category_code="cosmetics",
                event_ts="2027-01-01T00:00:00Z",
                schema_hash="h_v2",
                observed_clearance_hours=None,
                observed_turnover_rate=None,
                observed_duty_rate=None,
                observed_observations=0,
            )
        )
        self.assertEqual(at_end.fallback_tier, "NETWORK_PRIOR_SAFE")

    def test_shrinkage_blends_observed_with_baseline(self) -> None:
        svc = PortBaselineFallbackService(shrinkage_k=4.0, min_direct_observations=3)
        svc.load_baselines(_sample_baselines(), schema_hash="h_v2")
        res = svc.impute(
            FallbackQuery(
                sku_id="SKU-DIR",
                port_code="HGH_BOND",
                category_code="cosmetics",
                event_ts="2026-02-05T10:00:00Z",
                schema_hash="h_v2",
                observed_clearance_hours=12.4,
                observed_turnover_rate=0.30,
                observed_duty_rate=0.231,
                observed_observations=4,
                is_ood=False,
            )
        )
        self.assertEqual(res.fallback_tier, "OBSERVED_DIRECT")
        self.assertAlmostEqual(res.imputed_clearance_hours, 0.5 * 12.4 + 0.5 * 8.4, places=6)

    def test_schema_hash_upgrade_invalidates_port_cache(self) -> None:
        """rebind/invalidate clears cached port baseline lookup entries."""
        svc = PortBaselineFallbackService()
        svc.load_baselines(_sample_baselines(), schema_hash="h_v2")
        q = FallbackQuery(
            sku_id="SKU-C",
            port_code="HGH_BOND",
            category_code="cosmetics",
            event_ts="2026-02-05T10:00:00Z",
            schema_hash="h_v2",
            observed_clearance_hours=None,
            observed_turnover_rate=None,
            observed_duty_rate=None,
            observed_observations=0,
        )
        r1 = svc.impute(q)
        r2 = svc.impute(q)
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)

        svc.rebind_schema_hash("h_v3")
        q3 = FallbackQuery(
            sku_id="SKU-C",
            port_code="HGH_BOND",
            category_code="cosmetics",
            event_ts="2026-02-05T10:00:00Z",
            schema_hash="h_v3",
            observed_clearance_hours=None,
            observed_turnover_rate=None,
            observed_duty_rate=None,
            observed_observations=0,
        )
        r3 = svc.impute(q3)
        self.assertFalse(r3.cache_hit)
        self.assertGreaterEqual(svc.cache_stats().invalidations, 1)


if __name__ == "__main__":
    unittest.main()
