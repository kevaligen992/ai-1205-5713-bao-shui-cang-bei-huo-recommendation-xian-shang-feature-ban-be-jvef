"""Public service facade for feature audit journal, run manifests, and quarantine ledger."""

from __future__ import annotations

from typing import Any

from customs_bond_feats.bond_feat_journal.contracts import (
    JournalEvent,
    QuarantineItem,
    RunManifest,
)
from customs_bond_feats.bond_feat_journal.feat_ledger import FeatureJournalLedger
from customs_bond_feats.core.bond_sqlite import BondSQLiteStore, canonical_digest, utc_now_iso


class BondFeatJournalService:
    """Records schema upgrade events, run manifests, and OOD quarantine items."""

    def __init__(
        self,
        store: BondSQLiteStore | None = None,
        manifest_filename: str = "latest_manifest.json",
    ) -> None:
        self._store = store or BondSQLiteStore()
        self._ledger = FeatureJournalLedger(self._store, manifest_filename=manifest_filename)

    @property
    def manifest_path(self) -> str:
        return str(self._ledger.manifest_path)

    def append_event(
        self,
        event_id: str,
        event_type: str,
        schema_version: str,
        schema_hash: str,
        module_name: str,
        detail: str,
        payload: Any = None,
        status: str = "COMMITTED",
    ) -> JournalEvent:
        """Append an idempotent journal event to SQLite WAL."""
        event = JournalEvent(
            event_id=event_id,
            event_type=event_type,
            schema_version=schema_version,
            schema_hash=schema_hash,
            module_name=module_name,
            detail=detail,
            payload_digest=canonical_digest(payload if payload is not None else detail)[:16],
            status=status,
            created_at=utc_now_iso(),
        )
        self._ledger.insert_event(event)
        return event

    def record_manifest(
        self,
        run_id: str,
        schema_version: str,
        schema_hash: str,
        total_skus: int,
        packed_skus: int,
        fallback_skus: int,
        ood_rejected_skus: int,
        leakage_blocked_count: int,
        zero_positive_buckets: int,
        cache_invalidations: int,
        batch_invariance_max_diff: float,
    ) -> RunManifest:
        """Persist an idempotent run reconciliation manifest and export atomic JSON."""
        digest_payload = {
            "run_id": run_id,
            "schema_version": schema_version,
            "schema_hash": schema_hash,
            "total_skus": total_skus,
            "packed_skus": packed_skus,
            "fallback_skus": fallback_skus,
            "ood_rejected_skus": ood_rejected_skus,
            "leakage_blocked_count": leakage_blocked_count,
            "zero_positive_buckets": zero_positive_buckets,
            "cache_invalidations": cache_invalidations,
        }
        manifest = RunManifest(
            run_id=run_id,
            schema_version=schema_version,
            schema_hash=schema_hash,
            total_skus=total_skus,
            packed_skus=packed_skus,
            fallback_skus=fallback_skus,
            ood_rejected_skus=ood_rejected_skus,
            leakage_blocked_count=leakage_blocked_count,
            zero_positive_buckets=zero_positive_buckets,
            cache_invalidations=cache_invalidations,
            batch_invariance_max_diff=batch_invariance_max_diff,
            manifest_digest=canonical_digest(digest_payload)[:16],
            created_at=utc_now_iso(),
        )
        return self._ledger.upsert_manifest(manifest)

    def quarantine_item(
        self,
        sku_id: str,
        reason_code: str,
        raw_summary: str,
        schema_hash: str,
    ) -> QuarantineItem:
        """Record a quarantined SKU entry in the WAL ledger."""
        item = QuarantineItem(
            sku_id=sku_id,
            reason_code=reason_code,
            raw_summary=raw_summary,
            schema_hash=schema_hash,
            created_at=utc_now_iso(),
        )
        self._ledger.insert_quarantine(item)
        return item

    def list_events(self, limit: int = 50) -> list[JournalEvent]:
        return self._ledger.fetch_events(limit=limit)

    def get_manifest(self, run_id: str) -> RunManifest | None:
        return self._ledger.fetch_manifest(run_id)

    def get_latest_manifest(self) -> RunManifest | None:
        return self._ledger.fetch_latest_manifest()

    def list_quarantine(self, limit: int = 50) -> list[QuarantineItem]:
        return self._ledger.fetch_quarantine(limit=limit)

    def summary(self) -> dict[str, Any]:
        """Return compact journal summary for CLI and HTTP inspection."""
        latest = self.get_latest_manifest()
        return {
            "event_count": len(self.list_events(limit=200)),
            "quarantine_count": len(self.list_quarantine(limit=200)),
            "manifest_path": self.manifest_path,
            "latest_manifest": latest.to_dict() if latest is not None else None,
        }
