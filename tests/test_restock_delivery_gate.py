"""Tests for restock_delivery_gate (partial rollout gating, caliber isolation, replay)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from customs_bond_feats.bond_schema_registry import SchemaUpgradeRequest, TariffBucketSpec
from customs_bond_feats.pipeline import CustomsFeaturePipeline

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str) -> dict:
    return json.loads((ROOT / "sample_data" / name).read_text(encoding="utf-8"))


def _delivery_items() -> list[dict]:
    stream = _load("bonded_turnover_stream.json")
    return [
        {
            "sku_id": s["sku_id"],
            "seller_id": s["seller_id"],
            "port_code": s["port_code"],
            "category_code": s["category_code"],
            "hs_code": s["hs_code"],
            "duty_rate": s["duty_rate"],
            "declared_value_cny": s["declared_value_cny"],
            "source_version": s["source_version"],
            "sequence": s["sequence"],
            "observed_clearance_hours": s["observed_clearance_hours"],
            "observed_observations": s["observed_observations"],
            "raw_logit": s["raw_logit"],
            "event_ts": s["sequence"][-1]["ts"],
        }
        for s in stream["sku_stream"]
    ]


def _upgrade_request() -> SchemaUpgradeRequest:
    schema = _load("tariff_schema_versions.json")
    cand = schema["upgrade_candidate"]
    buckets = tuple(
        TariffBucketSpec(
            b["bucket_id"], b["label"], b["lower_rate"], b["upper_rate"],
            b["quantile_low"], b["quantile_high"],
        )
        for b in cand["buckets"]
    )
    return SchemaUpgradeRequest(
        target_version=cand["target_version"],
        expected_state_version=2,
        effective_start=cand["effective_start"],
        effective_end=cand["effective_end"],
        buckets=buckets,
        feature_columns=("turnover_welford_mean", "oof_clearance_hours", "normalized_duty_z"),
        normalization_eps=1e-8,
    )


class TestRestockDeliveryGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        self.pipeline = CustomsFeaturePipeline(state_dir=self.state_dir)
        self.stream = _load("bonded_turnover_stream.json")
        self.items = _delivery_items()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---- partial rollout gating ------------------------------------------------
    def test_pre_registration_keeps_old_baseline_for_in_flight_cargo(self) -> None:
        """before the pre-registered effective date, in-flight cargo still uses the old (v2) baseline."""
        pre = self.pipeline.pre_register_schema(_upgrade_request())
        self.assertTrue(pre.committed)
        self.assertEqual(self.pipeline.registry.get_active_schema().schema_version, "v2")

        before = self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2026-12-06T00:00:00Z", events=self.stream["clearance_events"]
        )
        self.assertEqual(before["delivery"]["schema_version"], "v2")
        # v2 has full coverage, only the unknown port defers.
        self.assertEqual(len(before["delivered"]), 7)
        self.assertEqual([d["sku_id"] for d in before["deferred"]], ["SKU-UNKNOWN-PORT-Z"])

    def test_partial_new_baseline_delivers_only_ready_ports(self) -> None:
        """after the effective date, only ports whose new baseline is prepared ship now."""
        pre = self.pipeline.pre_register_schema(_upgrade_request())
        self.assertTrue(pre.committed)
        after = self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2027-02-07T00:00:00Z", events=self.stream["clearance_events"]
        )
        self.assertEqual(after["delivery"]["schema_version"], "v2.1-2026h2")
        shipped = {d["sku_id"] for d in after["delivered"]}
        # HGH_BOND (cosmetics, milk_powder) and NGB_BOND supplements have v2.1 baselines.
        self.assertEqual(shipped, {"SKU-HGH-3304-A", "SKU-HGH-0402-CONST", "SKU-NGB-2106-B"})
        deferred = {d["sku_id"]: d["reason_codes"] for d in after["deferred"]}
        # CGO_BOND, CAN_BOND, SZX_BOND, unknown port have no v2.1 baseline yet.
        for sku in ("SKU-CGO-COLD-01", "SKU-CAN-1901-MAT", "SKU-SZX-2106-C", "SKU-UNKNOWN-PORT-Z"):
            self.assertIn("BASELINE_NOT_REGISTERED_FOR_SCHEMA", deferred[sku])
        # NGB small_appliances category lacks a v2.1 baseline too.
        self.assertIn("BASELINE_NOT_REGISTERED_FOR_SCHEMA", deferred["SKU-NGB-8509-OOD"])

    def test_every_delivered_frame_uses_one_tariff_and_baseline_caliber(self) -> None:
        self.pipeline.pre_register_schema(_upgrade_request())
        old = self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2026-12-06T00:00:00Z", events=self.stream["clearance_events"]
        )
        new = self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2027-02-07T00:00:00Z", events=self.stream["clearance_events"]
        )
        self.assertNotEqual(old["delivery"]["schema_hash"], new["delivery"]["schema_hash"])
        for batch in (old, new):
            for decision in batch["delivery"]["decisions"]:
                if not decision["deliverable"]:
                    continue
                self.assertEqual(decision["schema_hash"], decision["baseline_schema_hash"])
                self.assertEqual(decision["schema_hash"], decision["frame"]["schema_hash"])

    def test_concurrent_old_and_new_batches_stay_isolated(self) -> None:
        """interleaving old/new batches must not cross-read baselines or tariff hashes."""
        self.pipeline.pre_register_schema(_upgrade_request())
        old = self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2026-12-06T00:00:00Z", events=self.stream["clearance_events"]
        )
        new = self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2027-02-07T00:00:00Z", events=self.stream["clearance_events"]
        )
        self.assertEqual(
            len(self.pipeline.port_fallback.records_for_schema(old["delivery"]["schema_hash"])), 7
        )
        self.assertEqual(
            len(self.pipeline.port_fallback.records_for_schema(new["delivery"]["schema_hash"])), 3
        )
        # a v2 frame must never borrow a v2.1 baseline record and vice-versa.
        for decision in old["delivery"]["decisions"]:
            self.assertEqual(decision["schema_hash"], old["delivery"]["schema_hash"])
        for decision in new["delivery"]["decisions"]:
            self.assertEqual(decision["schema_hash"], new["delivery"]["schema_hash"])

    def test_alternating_old_new_batches_do_not_thrash_caches(self) -> None:
        """alternating old/new batches keep both versions warm; digests stay reproducible."""
        self.pipeline.pre_register_schema(_upgrade_request())
        base_inv = self.pipeline.bin_bridge.cache_stats().invalidations
        for _ in range(5):
            self.pipeline.deliver_restock_batch(
                self.items, as_of_ts="2026-12-06T00:00:00Z", events=self.stream["clearance_events"]
            )
            self.pipeline.deliver_restock_batch(
                self.items, as_of_ts="2027-02-07T00:00:00Z", events=self.stream["clearance_events"]
            )
        self.assertEqual(self.pipeline.bin_bridge.cache_stats().invalidations - base_inv, 0)

        first = self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2026-12-06T00:00:00Z", events=self.stream["clearance_events"]
        )
        second = self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2026-12-06T00:00:00Z", events=self.stream["clearance_events"]
        )
        digest_a = {d["sku_id"]: d["frame_digest"] for d in first["delivered"]}
        digest_b = {d["sku_id"]: d["frame_digest"] for d in second["delivered"]}
        self.assertEqual(digest_a, digest_b)

    # ---- rollback + reproducibility --------------------------------------------
    def test_delivered_frames_reproduce_after_rollback_and_restart(self) -> None:
        self.pipeline.pre_register_schema(_upgrade_request())
        activated = self.pipeline.registry.activate_schema(
            "v2.1-2026h2", self.pipeline.registry.get_active_schema().state_version
        )
        self.assertTrue(activated.committed)
        batch = self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2027-02-07T00:00:00Z",
            batch_id="ROLLOUT-BATCH", events=self.stream["clearance_events"],
        )
        delivery_ids = [d["delivery_id"] for d in batch["delivered"]]
        self.assertEqual(len(delivery_ids), 3)

        rolled = self.pipeline.rollback_schema(
            "v2", self.pipeline.registry.get_active_schema().state_version
        )
        self.assertTrue(rolled.committed)
        self.assertEqual(self.pipeline.registry.get_active_schema().schema_version, "v2")

        for delivery_id in delivery_ids:
            replay = self.pipeline.reproduce_delivered_frame(delivery_id)
            self.assertTrue(replay["reproducible"], replay)
            self.assertEqual(replay["reproduced_frame_digest"], replay["expected_frame_digest"])

        # restart against the same state directory: delivered frames still reproduce.
        restarted = CustomsFeaturePipeline(state_dir=self.state_dir)
        self.assertEqual(restarted.registry.get_active_schema().schema_version, "v2")
        for delivery_id in delivery_ids:
            replay = restarted.reproduce_delivered_frame(delivery_id)
            self.assertTrue(replay["reproducible"], replay)

    def test_new_restock_after_restart_uses_restored_version(self) -> None:
        self.pipeline.pre_register_schema(_upgrade_request())
        self.pipeline.registry.activate_schema(
            "v2.1-2026h2", self.pipeline.registry.get_active_schema().state_version
        )
        self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2027-02-07T00:00:00Z", batch_id="PRE-RB", events=self.stream["clearance_events"]
        )
        self.pipeline.rollback_schema("v2", self.pipeline.registry.get_active_schema().state_version)

        restarted = CustomsFeaturePipeline(state_dir=self.state_dir)
        post = restarted.deliver_restock_batch(
            self.items, as_of_ts="2026-12-06T00:00:00Z", events=self.stream["clearance_events"]
        )
        self.assertEqual(post["delivery"]["schema_version"], "v2")
        self.assertEqual(post["delivery"]["schema_hash"], self.pipeline.registry.get_version("v2").schema_hash)
        self.assertEqual(len(post["delivered"]), 7)

    def test_withdrawn_version_never_claims_its_window_after_rollback(self) -> None:
        """a rolled-back (withdrawn) version must not win point-in-time resolution."""
        self.pipeline.pre_register_schema(_upgrade_request())
        self.pipeline.registry.activate_schema(
            "v2.1-2026h2", self.pipeline.registry.get_active_schema().state_version
        )
        self.pipeline.rollback_schema("v2", self.pipeline.registry.get_active_schema().state_version)
        # 2027 instant would nominally fall inside v2.1's window, but it is withdrawn.
        resolved = self.pipeline.registry.serving_version_at("2027-02-07T00:00:00Z")
        self.assertEqual(resolved.schema_version, "v2")

    def test_rollback_preserves_both_versions_baseline_records(self) -> None:
        """rollback must not clone-overwrite the restored version's baseline records."""
        self.pipeline.pre_register_schema(_upgrade_request())
        v2_hash = self.pipeline.registry.get_version("v2").schema_hash
        v21_hash = self.pipeline.registry.get_version("v2.1-2026h2").schema_hash
        self.pipeline.registry.activate_schema(
            "v2.1-2026h2", self.pipeline.registry.get_active_schema().state_version
        )
        self.pipeline.rollback_schema("v2", self.pipeline.registry.get_active_schema().state_version)
        self.assertEqual(len(self.pipeline.port_fallback.records_for_schema(v2_hash)), 7)
        self.assertEqual(len(self.pipeline.port_fallback.records_for_schema(v21_hash)), 3)
        post = self.pipeline.deliver_restock_batch(
            self.items, as_of_ts="2026-12-06T00:00:00Z", events=self.stream["clearance_events"]
        )
        self.assertEqual(post["delivery"]["schema_version"], "v2")
        self.assertEqual(len(post["delivered"]), 7)

    def test_missing_schema_blocks_all_frames_without_raising(self) -> None:
        """when no schema governs the instant, the whole batch is blocked, never crashed."""
        from customs_bond_feats.restock_delivery_gate import DeliveryItem
        from customs_bond_feats.restock_delivery_gate.service import RestockDeliveryGateService

        class _EmptyRegistry:
            def serving_version_at(self, instant_ts):
                return None

            def list_versions(self):
                return []

        gate = RestockDeliveryGateService(
            registry=_EmptyRegistry(),
            bin_bridge=self.pipeline.bin_bridge,
            port_fallback=self.pipeline.port_fallback,
            packer=self.pipeline.packer,
            psi_monitor=self.pipeline.psi_monitor,
            journal=self.pipeline.journal,
        )
        raw = self.items[0]
        item = DeliveryItem(
            sku_id=raw["sku_id"],
            seller_id=raw["seller_id"],
            port_code=raw["port_code"],
            category_code=raw["category_code"],
            hs_code=raw["hs_code"],
            duty_rate=raw["duty_rate"],
            declared_value_cny=raw["declared_value_cny"],
            source_version=raw["source_version"],
            sequence=tuple(raw["sequence"]),
            observed_clearance_hours=raw["observed_clearance_hours"],
            observed_turnover_rate=None,
            observed_observations=raw["observed_observations"],
            raw_logit=raw["raw_logit"],
            event_ts=raw["event_ts"],
        )
        result = gate.deliver_batch([item], as_of_ts="2026-12-06T00:00:00Z", persist=False)
        self.assertEqual(result.delivered_count, 0)
        self.assertEqual(result.blocked_count, 1)
        self.assertEqual(result.decisions[0].status_code, "BLOCKED_NO_EFFECTIVE_SCHEMA")


if __name__ == "__main__":
    unittest.main()
