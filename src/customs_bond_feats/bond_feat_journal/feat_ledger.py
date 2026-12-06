"""SQLite WAL journal and atomic manifest ledger for customs feature runs."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from customs_bond_feats.bond_feat_journal.contracts import (
    JournalEvent,
    QuarantineItem,
    RunManifest,
)
from customs_bond_feats.core.bond_sqlite import BondSQLiteStore, write_atomic_json


class FeatureJournalLedger:
    """Persistent WAL audit ledger and atomic manifest exporter."""

    def __init__(self, store: BondSQLiteStore, manifest_filename: str = "latest_manifest.json") -> None:
        self.store = store
        self.manifest_path: Path = self.store.state_dir / manifest_filename
        self._init_tables()

    def _init_tables(self) -> None:
        with self.store.connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feat_journal_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    schema_hash TEXT NOT NULL,
                    module_name TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feat_run_manifests (
                    run_id TEXT PRIMARY KEY,
                    schema_version TEXT NOT NULL,
                    schema_hash TEXT NOT NULL,
                    total_skus INTEGER NOT NULL,
                    packed_skus INTEGER NOT NULL,
                    fallback_skus INTEGER NOT NULL,
                    ood_rejected_skus INTEGER NOT NULL,
                    leakage_blocked_count INTEGER NOT NULL,
                    zero_positive_buckets INTEGER NOT NULL,
                    cache_invalidations INTEGER NOT NULL,
                    batch_invariance_max_diff REAL NOT NULL,
                    manifest_digest TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feat_quarantine_items (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    sku_id TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    raw_summary TEXT NOT NULL,
                    schema_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(sku_id, reason_code, schema_hash)
                );
                """
            )

    def insert_event(self, event: JournalEvent) -> bool:
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO feat_journal_events (
                        event_id, event_type, schema_version, schema_hash,
                        module_name, detail, payload_digest, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.event_id,
                        event.event_type,
                        event.schema_version,
                        event.schema_hash,
                        event.module_name,
                        event.detail,
                        event.payload_digest,
                        event.status,
                        event.created_at,
                    ),
                )
                conn.execute("COMMIT;")
                return cur.rowcount == 1
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def upsert_manifest(self, manifest: RunManifest) -> RunManifest:
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO feat_run_manifests (
                        run_id, schema_version, schema_hash, total_skus,
                        packed_skus, fallback_skus, ood_rejected_skus,
                        leakage_blocked_count, zero_positive_buckets,
                        cache_invalidations, batch_invariance_max_diff,
                        manifest_digest, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        manifest.run_id,
                        manifest.schema_version,
                        manifest.schema_hash,
                        manifest.total_skus,
                        manifest.packed_skus,
                        manifest.fallback_skus,
                        manifest.ood_rejected_skus,
                        manifest.leakage_blocked_count,
                        manifest.zero_positive_buckets,
                        manifest.cache_invalidations,
                        manifest.batch_invariance_max_diff,
                        manifest.manifest_digest,
                        manifest.created_at,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM feat_run_manifests WHERE run_id = ?",
                    (manifest.run_id,),
                ).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        saved = self._row_to_manifest(row)
        write_atomic_json(self.manifest_path, saved.to_dict())
        return saved

    def insert_quarantine(self, item: QuarantineItem) -> bool:
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO feat_quarantine_items (
                        sku_id, reason_code, raw_summary, schema_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        item.sku_id,
                        item.reason_code,
                        item.raw_summary,
                        item.schema_hash,
                        item.created_at,
                    ),
                )
                conn.execute("COMMIT;")
                return cur.rowcount == 1
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def fetch_events(self, limit: int = 100) -> list[JournalEvent]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM feat_journal_events ORDER BY seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                JournalEvent(
                    event_id=str(r["event_id"]),
                    event_type=str(r["event_type"]),
                    schema_version=str(r["schema_version"]),
                    schema_hash=str(r["schema_hash"]),
                    module_name=str(r["module_name"]),
                    detail=str(r["detail"]),
                    payload_digest=str(r["payload_digest"]),
                    status=str(r["status"]),
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]

    def fetch_manifest(self, run_id: str) -> RunManifest | None:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM feat_run_manifests WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return self._row_to_manifest(row) if row is not None else None

    def fetch_latest_manifest(self) -> RunManifest | None:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM feat_run_manifests ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            return self._row_to_manifest(row) if row is not None else None

    def fetch_quarantine(self, limit: int = 100) -> list[QuarantineItem]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM feat_quarantine_items ORDER BY seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                QuarantineItem(
                    sku_id=str(r["sku_id"]),
                    reason_code=str(r["reason_code"]),
                    raw_summary=str(r["raw_summary"]),
                    schema_hash=str(r["schema_hash"]),
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]

    @staticmethod
    def _row_to_manifest(row: sqlite3.Row) -> RunManifest:
        return RunManifest(
            run_id=str(row["run_id"]),
            schema_version=str(row["schema_version"]),
            schema_hash=str(row["schema_hash"]),
            total_skus=int(row["total_skus"]),
            packed_skus=int(row["packed_skus"]),
            fallback_skus=int(row["fallback_skus"]),
            ood_rejected_skus=int(row["ood_rejected_skus"]),
            leakage_blocked_count=int(row["leakage_blocked_count"]),
            zero_positive_buckets=int(row["zero_positive_buckets"]),
            cache_invalidations=int(row["cache_invalidations"]),
            batch_invariance_max_diff=float(row["batch_invariance_max_diff"]),
            manifest_digest=str(row["manifest_digest"]),
            created_at=str(row["created_at"]),
        )
