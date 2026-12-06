"""Unit tests for bond_schema_registry (half-open effective windows and WAL optimistic locks)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from customs_bond_feats.bond_schema_registry import (
    BondSchemaRegistryService,
    EffectiveWindow,
    SchemaUpgradeRequest,
    TariffBucketSpec,
    compute_schema_hash,
)
from customs_bond_feats.core.bond_sqlite import BondSQLiteStore


def _sample_buckets(prefix: str, count: int = 5) -> tuple[TariffBucketSpec, ...]:
    step_rate = 0.5 / float(count)
    step_q = 1.0 / float(count)
    return tuple(
        TariffBucketSpec(
            bucket_id=f"{prefix}_b{i}",
            label=f"tier_{i}",
            lower_rate=round(i * step_rate, 6),
            upper_rate=round((i + 1) * step_rate, 6),
            quantile_low=round(i * step_q, 6),
            quantile_high=round((i + 1) * step_q, 6),
        )
        for i in range(count)
    )


class TestBondSchemaRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        db_path = Path(self._tmp.name) / "registry_test.db"
        self.store = BondSQLiteStore(db_path=db_path)
        self.service = BondSchemaRegistryService(store=self.store)
        self.cols = ("turnover_welford_mean", "oof_clearance_hours", "normalized_duty_z")
        self.service.bootstrap_from_dicts(
            [
                {
                    "schema_version": "v1",
                    "state_version": 1,
                    "effective_start": "2025-01-01T00:00:00Z",
                    "effective_end": "2026-01-01T00:00:00Z",
                    "status": "retired",
                    "buckets": [b.to_dict() for b in _sample_buckets("v1", 5)],
                    "feature_columns": list(self.cols),
                },
                {
                    "schema_version": "v2",
                    "state_version": 2,
                    "effective_start": "2026-01-01T00:00:00Z",
                    "effective_end": "2027-01-01T00:00:00Z",
                    "status": "active",
                    "buckets": [b.to_dict() for b in _sample_buckets("v2", 8)],
                    "feature_columns": list(self.cols),
                },
            ]
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_journal_mode_and_bootstrap_idempotent(self) -> None:
        self.assertEqual(self.store.current_journal_mode(), "wal")
        self.service.bootstrap_from_dicts(
            [
                {
                    "schema_version": "v99",
                    "state_version": 99,
                    "effective_start": "2030-01-01T00:00:00Z",
                    "effective_end": "2031-01-01T00:00:00Z",
                    "status": "active",
                    "buckets": [b.to_dict() for b in _sample_buckets("v99", 8)],
                    "feature_columns": list(self.cols),
                }
            ]
        )
        versions = self.service.list_versions()
        self.assertEqual([v.schema_version for v in versions], ["v1", "v2"])

    def test_half_open_boundary_adjacent_switchover(self) -> None:
        """half-open [start, end) resolves exact boundary instant without ambiguity."""
        at_switch = self.service.resolve_version_at("2026-01-01T00:00:00Z")
        self.assertEqual(at_switch.schema_version, "v2")
        before_switch = self.service.resolve_version_at("2025-12-31T23:59:59Z")
        self.assertEqual(before_switch.schema_version, "v1")
        tz_equiv = self.service.resolve_version_at("2026-01-01T08:00:00+08:00")
        self.assertEqual(tz_equiv.schema_version, "v2")

    def test_overlapping_effective_window_rejected(self) -> None:
        """overlapping effective window upgrade is rejected with conflict list."""
        active = self.service.get_active_schema()
        receipt = self.service.upgrade_schema(
            SchemaUpgradeRequest(
                target_version="v2_overlap",
                expected_state_version=active.state_version,
                effective_start="2026-06-01T00:00:00Z",
                effective_end="2027-06-01T00:00:00Z",
                buckets=_sample_buckets("ov", 8),
                feature_columns=self.cols,
            )
        )
        self.assertFalse(receipt.upgraded)
        self.assertEqual(receipt.error_code, "ERR_EFFECTIVE_WINDOW_OVERLAP")
        self.assertIn("v2", receipt.overlap_conflicts)
        self.assertEqual(self.service.get_active_schema().schema_version, "v2")

    def test_optimistic_stale_state_version_rejected(self) -> None:
        """stale expected_state_version submission cannot overwrite newer committed schema."""
        receipt_ok = self.service.upgrade_schema(
            SchemaUpgradeRequest(
                target_version="v3",
                expected_state_version=2,
                effective_start="2027-01-01T00:00:00Z",
                effective_end="2028-01-01T00:00:00Z",
                buckets=_sample_buckets("v3", 8),
                feature_columns=self.cols,
            )
        )
        self.assertTrue(receipt_ok.upgraded)
        self.assertEqual(receipt_ok.new_state_version, 3)

        stale_receipt = self.service.upgrade_schema(
            SchemaUpgradeRequest(
                target_version="v2_stale_writer",
                expected_state_version=2,
                effective_start="2028-01-01T00:00:00Z",
                effective_end="2029-01-01T00:00:00Z",
                buckets=_sample_buckets("st", 8),
                feature_columns=self.cols,
            )
        )
        self.assertFalse(stale_receipt.upgraded)
        self.assertEqual(stale_receipt.error_code, "ERR_STALE_SCHEMA_VERSION")
        self.assertEqual(self.service.get_active_schema().schema_version, "v3")

    def test_upgrade_triggers_invalidation_hooks(self) -> None:
        observed: list[tuple[str, str, str]] = []
        self.service.register_invalidation_hook(
            "downstream_a",
            lambda new_h, new_v, reason: observed.append((new_h, new_v, reason)) or "downstream_a:ok",
        )
        receipt = self.service.upgrade_schema(
            SchemaUpgradeRequest(
                target_version="v3",
                expected_state_version=2,
                effective_start="2027-01-01T00:00:00Z",
                effective_end="2028-01-01T00:00:00Z",
                buckets=_sample_buckets("v3", 8),
                feature_columns=self.cols,
                reason="hs_midyear",
            )
        )
        self.assertTrue(receipt.upgraded)
        self.assertEqual(receipt.invalidated_modules, ("downstream_a:ok",))
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0][1], "v3")

    def test_schema_hash_sensitivity_and_window_validation(self) -> None:
        h1 = compute_schema_hash("v2", _sample_buckets("v2", 8), self.cols, 1e-8)
        h2 = compute_schema_hash("v2", _sample_buckets("v2", 8), self.cols, 1e-6)
        self.assertNotEqual(h1, h2)
        with self.assertRaises(ValueError):
            EffectiveWindow("2026-05-01T00:00:00Z", "2026-05-01T00:00:00Z").validate()

    def test_pre_register_keeps_head_and_defers_activation(self) -> None:
        receipt = self.service.pre_register_schema(
            SchemaUpgradeRequest(
                target_version="v3",
                expected_state_version=2,
                effective_start="2027-01-01T00:00:00Z",
                effective_end="2028-01-01T00:00:00Z",
                buckets=_sample_buckets("v3", 8),
                feature_columns=self.cols,
            )
        )
        self.assertTrue(receipt.committed)
        self.assertEqual(receipt.new_status, "pending")
        self.assertEqual(receipt.state_version, 2)
        self.assertEqual(self.service.get_active_schema().schema_version, "v2")
        # pending version is excluded from point-in-time resolution inside its window.
        with self.assertRaises(LookupError):
            self.service.resolve_version_at("2027-06-01T00:00:00Z")

    def test_activate_promotes_pending_version_under_optimistic_lock(self) -> None:
        pre = self.service.pre_register_schema(
            SchemaUpgradeRequest(
                target_version="v3",
                expected_state_version=2,
                effective_start="2027-01-01T00:00:00Z",
                effective_end="2028-01-01T00:00:00Z",
                buckets=_sample_buckets("v3", 8),
                feature_columns=self.cols,
            )
        )
        self.assertTrue(pre.committed)
        activated = self.service.activate_schema("v3", 2)
        self.assertTrue(activated.committed)
        self.assertEqual(activated.new_status, "active")
        self.assertEqual(activated.state_version, 3)
        self.assertEqual(self.service.get_active_schema().schema_version, "v3")
        self.assertEqual(self.service.get_active_schema().state_version, 3)

    def test_rollback_restores_head_and_marks_abandoned_withdrawn(self) -> None:
        from customs_bond_feats.bond_schema_registry import SchemaRollbackRequest

        self.service.pre_register_schema(
            SchemaUpgradeRequest(
                target_version="v3",
                expected_state_version=2,
                effective_start="2027-01-01T00:00:00Z",
                effective_end="2028-01-01T00:00:00Z",
                buckets=_sample_buckets("v3", 8),
                feature_columns=self.cols,
            )
        )
        self.service.activate_schema("v3", 2)
        rollback = self.service.rollback_schema(
            SchemaRollbackRequest(target_version="v2", expected_state_version=3)
        )
        self.assertTrue(rollback.committed)
        self.assertEqual(rollback.new_version, "v2")
        self.assertEqual(rollback.state_version, 4)
        self.assertEqual(self.service.get_active_schema().schema_version, "v2")
        self.assertEqual(self.service.get_version("v3").status, "withdrawn")
        # withdrawn version never claims its declared window during point-in-time resolution.
        self.assertEqual(self.service.serving_version_at("2027-06-01T00:00:00Z").schema_version, "v2")

    def test_stale_rollback_rejected(self) -> None:
        from customs_bond_feats.bond_schema_registry import SchemaRollbackRequest

        self.service.pre_register_schema(
            SchemaUpgradeRequest(
                target_version="v3",
                expected_state_version=2,
                effective_start="2027-01-01T00:00:00Z",
                effective_end="2028-01-01T00:00:00Z",
                buckets=_sample_buckets("v3", 8),
                feature_columns=self.cols,
            )
        )
        self.service.activate_schema("v3", 2)
        stale = self.service.rollback_schema(
            SchemaRollbackRequest(target_version="v2", expected_state_version=1)
        )
        self.assertFalse(stale.committed)
        self.assertEqual(stale.error_code, "ERR_STALE_SCHEMA_VERSION")
        self.assertEqual(self.service.get_active_schema().schema_version, "v3")


if __name__ == "__main__":
    unittest.main()
