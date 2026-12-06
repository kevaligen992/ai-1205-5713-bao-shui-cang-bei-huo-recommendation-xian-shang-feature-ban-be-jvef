"""Unit tests for restock_feature_packer (batch invariance, Welford masked stats, cache invalidation)."""

from __future__ import annotations

import math
import unittest

from customs_bond_feats.restock_feature_packer import (
    RestockFeaturePackerService,
    SkuPackInput,
    SkuTurnoverSequencePoint,
)


def _make_sku(sku_id: str, sales: list[float], schema_hash: str = "h_v2") -> SkuPackInput:
    seq = tuple(
        SkuTurnoverSequencePoint(
            ts=f"2026-02-0{idx + 1}T00:00:00Z",
            daily_units_sold=val,
            on_hand_qty=200 - idx * 10,
            in_transit_qty=50,
            valid=True,
        )
        for idx, val in enumerate(sales)
    )
    return SkuPackInput(
        sku_id=sku_id,
        seller_id="SLR-1",
        port_code="HGH_BOND",
        category_code="cosmetics",
        hs_code="33049900",
        schema_hash=schema_hash,
        sequence=seq,
        aligned_tariff_dist=(0.0, 0.0, 0.0, 0.0, 0.2, 0.8, 0.0, 0.0),
        oof_clearance_hours=8.6,
        normalized_duty_z=0.5,
        imputed_clearance_hours=8.4,
        imputed_turnover_rate=0.24,
        blended_confidence=0.91,
        fallback_tier="OBSERVED_DIRECT",
        is_ood=False,
    )


class TestRestockFeaturePacker(unittest.TestCase):
    def test_batch_1_vs_batch_8_mixed_padding_invariant(self) -> None:
        """batch=1 vs batch=8 with mixed length 1..9 sequences yields identical feature vectors (<1e-6)."""
        packer = RestockFeaturePackerService(normalization_eps=1e-8)
        items = [
            _make_sku("SKU-1", [10.0]),
            _make_sku("SKU-2", [20.0, 24.0]),
            _make_sku("SKU-3", [30.0, 32.0, 34.0]),
            _make_sku("SKU-4", [15.0, 15.0, 15.0, 15.0]),
            _make_sku("SKU-5", [40.0, 42.0, 44.0, 46.0, 48.0]),
            _make_sku("SKU-6", [12.0, 14.0, 16.0, 18.0, 20.0, 22.0]),
            _make_sku("SKU-7", [50.0, 52.0, 54.0, 56.0, 58.0, 60.0, 62.0]),
            _make_sku("SKU-8", [8.0, 9.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0]),
        ]
        ok, max_diff = packer.verify_batch_invariance(items, atol=1e-6)
        self.assertTrue(ok)
        self.assertLess(max_diff, 1e-6)

        batch_out = packer.pack_batch(items)
        self.assertEqual(batch_out.batch_size, 8)
        self.assertEqual(batch_out.max_seq_len, 9)
        self.assertEqual(batch_out.frames[0].sequence_mask, (1, 0, 0, 0, 0, 0, 0, 0, 0))
        self.assertAlmostEqual(batch_out.frames[0].turnover_welford_mean, 10.0, places=8)

    def test_welford_large_offset_and_constant_sequence_in_packer(self) -> None:
        """padded sequences with 1e5 offset and constant values remain numerically stable."""
        packer = RestockFeaturePackerService(normalization_eps=1e-8)
        offset_sku = _make_sku("SKU-OFF", [100000.0 + 0.001 * i for i in range(1, 6)])
        const_sku = _make_sku("SKU-CONST", [25.0, 25.0, 25.0])
        batch = packer.pack_batch([offset_sku, const_sku])
        self.assertAlmostEqual(batch.frames[0].turnover_welford_mean, 100000.003, places=6)
        self.assertTrue(math.isfinite(batch.frames[0].turnover_welford_std))
        self.assertAlmostEqual(batch.frames[1].turnover_welford_std, 1e-4, places=8)

    def test_zero_valid_steps_degrades_gracefully_without_div_zero(self) -> None:
        packer = RestockFeaturePackerService()
        empty_sku = SkuPackInput(
            sku_id="SKU-EMPTY",
            seller_id="SLR-E",
            port_code="HGH_BOND",
            category_code="cosmetics",
            hs_code="33049900",
            schema_hash="h_v2",
            sequence=(SkuTurnoverSequencePoint("2026-02-01T00:00:00Z", float("nan"), 10, 0, valid=False),),
            aligned_tariff_dist=(0.125,) * 8,
            oof_clearance_hours=10.0,
            normalized_duty_z=0.0,
            imputed_clearance_hours=8.4,
            imputed_turnover_rate=0.2,
            blended_confidence=0.8,
            fallback_tier="PORT_CATEGORY_BASELINE",
            is_ood=False,
        )
        frame = packer.pack_single(empty_sku)
        self.assertEqual(frame.seq_len_valid, 0)
        self.assertIn("WARN_ZERO_VALID_TURNOVER_STEPS", frame.diagnostic_codes)
        self.assertTrue(all(math.isfinite(v) for v in frame.feature_vector))

    def test_empty_batch_handling(self) -> None:
        packer = RestockFeaturePackerService()
        out = packer.pack_batch([])
        self.assertEqual(out.batch_size, 0)
        self.assertEqual(out.frames, ())

    def test_schema_hash_cache_invalidation_clears_packed_frames(self) -> None:
        """schema hash upgrade invalidates packed feature cache entries."""
        packer = RestockFeaturePackerService()
        sku_v2 = _make_sku("SKU-CACHE", [10.0, 12.0], schema_hash="h_v2")
        f1 = packer.pack_single(sku_v2)
        f2 = packer.pack_single(sku_v2)
        self.assertFalse(f1.cache_hit)
        self.assertTrue(f2.cache_hit)

        packer.invalidate_cache("h_v3", reason="schema_upgrade")
        sku_v3 = _make_sku("SKU-CACHE", [10.0, 12.0], schema_hash="h_v3")
        f3 = packer.pack_single(sku_v3)
        self.assertFalse(f3.cache_hit)
        self.assertEqual(packer.cache_stats().invalidations, 1)

    def test_feature_vector_dimensions_and_names_align(self) -> None:
        packer = RestockFeaturePackerService()
        frame = packer.pack_single(_make_sku("SKU-DIM", [10.0, 15.0]))
        self.assertEqual(len(frame.feature_names), len(frame.feature_vector))
        self.assertEqual(len(frame.feature_vector), 18)


if __name__ == "__main__":
    unittest.main()
