"""Unit tests for bond_feat_journal (WAL audit events, idempotent manifests, read-only fallback)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from customs_bond_feats.bond_feat_journal import BondFeatJournalService
from customs_bond_feats.core.bond_sqlite import BondSQLiteStore


class TestBondFeatJournal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        self.store = BondSQLiteStore(db_path=self.state_dir / "journal_test.db")
        self.service = BondFeatJournalService(store=self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_append_event_idempotent(self) -> None:
        self.service.append_event(
            event_id="EV-1",
            event_type="SCHEMA_UPGRADE",
            schema_version="v2",
            schema_hash="hash_v2",
            module_name="bond_schema_registry",
            detail="Upgraded v1->v2",
        )
        self.service.append_event(
            event_id="EV-1",
            event_type="SCHEMA_UPGRADE",
            schema_version="v2",
            schema_hash="hash_v2",
            module_name="bond_schema_registry",
            detail="Duplicate ignored",
        )
        events = self.service.list_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].detail, "Upgraded v1->v2")

    def test_manifest_idempotency_and_atomic_json_export(self) -> None:
        m1 = self.service.record_manifest(
            run_id="RUN-001",
            schema_version="v2",
            schema_hash="hash_v2",
            total_skus=8,
            packed_skus=8,
            fallback_skus=3,
            ood_rejected_skus=1,
            leakage_blocked_count=2,
            zero_positive_buckets=0,
            cache_invalidations=3,
            batch_invariance_max_diff=0.0,
        )
        m2 = self.service.record_manifest(
            run_id="RUN-001",
            schema_version="v2",
            schema_hash="hash_v2",
            total_skus=99,
            packed_skus=99,
            fallback_skus=0,
            ood_rejected_skus=0,
            leakage_blocked_count=0,
            zero_positive_buckets=0,
            cache_invalidations=0,
            batch_invariance_max_diff=1.0,
        )
        self.assertEqual(m1.manifest_digest, m2.manifest_digest)
        self.assertEqual(m2.total_skus, 8)
        manifest_file = Path(self.service.manifest_path)
        self.assertTrue(manifest_file.exists())
        exported = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(exported["run_id"], "RUN-001")

    def test_quarantine_deduplication_by_sku_reason_schema(self) -> None:
        self.service.quarantine_item("SKU-OOD-1", "OOD_DISTANCE_REJECT", "dist=9.2", "hash_v2")
        self.service.quarantine_item("SKU-OOD-1", "OOD_DISTANCE_REJECT", "dist=9.2", "hash_v2")
        self.service.quarantine_item("SKU-OOD-1", "OOD_DISTANCE_REJECT", "dist=9.2", "hash_v3")
        items = self.service.list_quarantine()
        self.assertEqual(len(items), 2)

    def test_journal_summary_reflects_latest_manifest(self) -> None:
        self.service.record_manifest(
            run_id="RUN-SUMMARY",
            schema_version="v2.1",
            schema_hash="hash_v21",
            total_skus=5,
            packed_skus=5,
            fallback_skus=2,
            ood_rejected_skus=1,
            leakage_blocked_count=1,
            zero_positive_buckets=1,
            cache_invalidations=3,
            batch_invariance_max_diff=0.0,
        )
        summary = self.service.summary()
        self.assertEqual(summary["latest_manifest"]["schema_version"], "v2.1")

    def test_read_only_path_falls_back_to_writable_temp_dir(self) -> None:
        ro_target = Path("/dev/null/cannot_create_dir/state.db")
        fallback_store = BondSQLiteStore(db_path=ro_target, state_dir=self.state_dir)
        fallback_svc = BondFeatJournalService(store=fallback_store)
        ev = fallback_svc.append_event(
            event_id="EV-RO",
            event_type="RO_PROBE",
            schema_version="v2",
            schema_hash="h",
            module_name="bond_feat_journal",
            detail="Fallback temp writable",
        )
        self.assertEqual(ev.event_id, "EV-RO")
        self.assertTrue(fallback_store.state_dir.exists())

    def test_get_manifest_returns_none_when_missing(self) -> None:
        self.assertIsNone(self.service.get_manifest("NON_EXISTENT_RUN"))
        self.assertIsNone(self.service.get_latest_manifest())


if __name__ == "__main__":
    unittest.main()
