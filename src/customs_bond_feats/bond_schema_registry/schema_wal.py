"""SQLite WAL schema store with half-open effective windows and optimistic concurrency."""

from __future__ import annotations

import json
import sqlite3
from typing import Iterable

from customs_bond_feats.bond_schema_registry.contracts import (
    EffectiveWindow,
    SchemaLifecycleReceipt,
    SchemaRollbackRequest,
    SchemaUpgradeReceipt,
    SchemaUpgradeRequest,
    SchemaVersionRecord,
    TariffBucketSpec,
    compute_schema_hash,
)
from customs_bond_feats.core.bond_sqlite import BondSQLiteStore, parse_utc_timestamp, utc_now_iso


class SchemaWALStore:
    """Persistent WAL registry enforcing half-open windows and optimistic state locks."""

    def __init__(self, store: BondSQLiteStore) -> None:
        self.store = store
        self._init_tables()

    def _init_tables(self) -> None:
        with self.store.connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_registry_head (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    state_version INTEGER NOT NULL,
                    active_version TEXT NOT NULL,
                    active_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_versions (
                    schema_version TEXT PRIMARY KEY,
                    schema_hash TEXT NOT NULL,
                    state_version INTEGER NOT NULL,
                    effective_start TEXT NOT NULL,
                    effective_end TEXT NOT NULL,
                    buckets_json TEXT NOT NULL,
                    feature_columns_json TEXT NOT NULL,
                    normalization_eps REAL NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> SchemaVersionRecord:
        buckets_raw = json.loads(row["buckets_json"])
        buckets = tuple(
            TariffBucketSpec(
                bucket_id=str(item["bucket_id"]),
                label=str(item["label"]),
                lower_rate=float(item["lower_rate"]),
                upper_rate=float(item["upper_rate"]),
                quantile_low=float(item["quantile_low"]),
                quantile_high=float(item["quantile_high"]),
            )
            for item in buckets_raw
        )
        columns = tuple(str(col) for col in json.loads(row["feature_columns_json"]))
        return SchemaVersionRecord(
            schema_version=str(row["schema_version"]),
            schema_hash=str(row["schema_hash"]),
            state_version=int(row["state_version"]),
            effective_window=EffectiveWindow(
                start_ts=str(row["effective_start"]),
                end_ts=str(row["effective_end"]),
            ),
            buckets=buckets,
            feature_columns=columns,
            normalization_eps=float(row["normalization_eps"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
        )

    def seed_versions(self, records: Iterable[SchemaVersionRecord]) -> None:
        """Idempotently initialize schema versions when registry is empty."""
        record_list = list(records)
        if not record_list:
            return
        with self.store.connect() as conn:
            existing_head = conn.execute(
                "SELECT state_version FROM schema_registry_head WHERE singleton_id = 1"
            ).fetchone()
            if existing_head is not None:
                return

            ordered = sorted(record_list, key=lambda rec: rec.state_version)
            self._validate_window_set(ordered)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for rec in ordered:
                    conn.execute(
                        """
                        INSERT INTO schema_versions (
                            schema_version, schema_hash, state_version,
                            effective_start, effective_end, buckets_json,
                            feature_columns_json, normalization_eps, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rec.schema_version,
                            rec.schema_hash,
                            rec.state_version,
                            rec.effective_window.start_ts,
                            rec.effective_window.end_ts,
                            json.dumps([b.to_dict() for b in rec.buckets]),
                            json.dumps(list(rec.feature_columns)),
                            rec.normalization_eps,
                            rec.status,
                            rec.created_at,
                        ),
                    )
                active = next((r for r in reversed(ordered) if r.status == "active"), ordered[-1])
                conn.execute(
                    """
                    INSERT INTO schema_registry_head (
                        singleton_id, state_version, active_version, active_hash, updated_at
                    ) VALUES (1, ?, ?, ?, ?)
                    """,
                    (
                        active.state_version,
                        active.schema_version,
                        active.schema_hash,
                        utc_now_iso(),
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def _validate_window_set(records: list[SchemaVersionRecord]) -> None:
        for i, rec_a in enumerate(records):
            rec_a.effective_window.validate()
            for bucket in rec_a.buckets:
                bucket.validate()
            for rec_b in records[i + 1 :]:
                if rec_a.effective_window.overlaps(rec_b.effective_window):
                    raise ValueError(
                        f"Overlapping effective windows between {rec_a.schema_version} and {rec_b.schema_version}"
                    )

    def list_versions(self) -> list[SchemaVersionRecord]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM schema_versions ORDER BY state_version ASC, effective_start ASC"
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def get_head(self) -> tuple[int, str, str]:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT state_version, active_version, active_hash FROM schema_registry_head WHERE singleton_id = 1"
            ).fetchone()
            if row is None:
                return 0, "", ""
            return int(row["state_version"]), str(row["active_version"]), str(row["active_hash"])

    def get_version(self, schema_version: str) -> SchemaVersionRecord | None:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM schema_versions WHERE schema_version = ?",
                (schema_version,),
            ).fetchone()
            return self._row_to_record(row) if row is not None else None

    def get_active_schema(self) -> SchemaVersionRecord | None:
        _, active_version, _ = self.get_head()
        if not active_version:
            return None
        return self.get_version(active_version)

    def resolve_at(
        self,
        instant_ts: str,
        serving_statuses: tuple[str, ...] = ("active", "retired"),
    ) -> SchemaVersionRecord | None:
        """Resolve version active at instant_ts under half-open [start, end) semantics.

        Pending (pre-registered) and rolled-back versions are excluded from point-in-time
        resolution: a version that has not become serving yet, or has been withdrawn, must
        not claim instants inside its declared window.
        """
        # half-open interval boundary [start, end) avoids double-match at exact switchover instant.
        target_dt = parse_utc_timestamp(instant_ts)
        for rec in self.list_versions():
            if rec.status not in serving_statuses:
                continue
            start_dt = parse_utc_timestamp(rec.effective_window.start_ts)
            end_dt = parse_utc_timestamp(rec.effective_window.end_ts)
            if start_dt <= target_dt < end_dt:
                return rec
        return None

    def commit_upgrade(self, request: SchemaUpgradeRequest) -> SchemaUpgradeReceipt:
        """Atomically commit a schema upgrade if optimistic version and windows pass checks."""
        candidate_window = EffectiveWindow(request.effective_start, request.effective_end)
        candidate_window.validate()
        for bucket in request.buckets:
            bucket.validate()

        new_hash = compute_schema_hash(
            schema_version=request.target_version,
            buckets=request.buckets,
            feature_columns=request.feature_columns,
            normalization_eps=request.normalization_eps,
        )

        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                head = conn.execute(
                    "SELECT state_version, active_version, active_hash FROM schema_registry_head WHERE singleton_id = 1"
                ).fetchone()
                if head is None:
                    conn.execute("ROLLBACK;")
                    return SchemaUpgradeReceipt(
                        upgraded=False,
                        previous_version="",
                        previous_hash="",
                        new_version=request.target_version,
                        new_hash=new_hash,
                        new_state_version=0,
                        error_code="ERR_REGISTRY_UNINITIALIZED",
                        message="Schema registry head is not initialized",
                    )

                current_state_ver = int(head["state_version"])
                prev_ver = str(head["active_version"])
                prev_hash = str(head["active_hash"])

                # optimistic state version check rejects stale concurrent submissions.
                if request.expected_state_version != current_state_ver:
                    conn.execute("ROLLBACK;")
                    return SchemaUpgradeReceipt(
                        upgraded=False,
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        new_state_version=current_state_ver,
                        error_code="ERR_STALE_SCHEMA_VERSION",
                        message=(
                            f"Stale state_version={request.expected_state_version}; "
                            f"current committed state_version={current_state_ver}"
                        ),
                    )

                existing_rows = conn.execute("SELECT * FROM schema_versions").fetchall()
                existing_records = [self._row_to_record(r) for r in existing_rows]

                # reject overlapping half-open [start, end) effective windows.
                conflicts = tuple(
                    rec.schema_version
                    for rec in existing_records
                    if (rec.schema_version != request.target_version or not request.allow_replace_version)
                    and candidate_window.overlaps(rec.effective_window)
                )
                if conflicts:
                    conn.execute("ROLLBACK;")
                    return SchemaUpgradeReceipt(
                        upgraded=False,
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        new_state_version=current_state_ver,
                        overlap_conflicts=conflicts,
                        error_code="ERR_EFFECTIVE_WINDOW_OVERLAP",
                        message=f"Effective window overlaps existing versions: {', '.join(conflicts)}",
                    )

                next_state_ver = current_state_ver + 1
                now_ts = utc_now_iso()
                update_cur = conn.execute(
                    """
                    UPDATE schema_registry_head
                    SET state_version = ?, active_version = ?, active_hash = ?, updated_at = ?
                    WHERE singleton_id = 1 AND state_version = ?
                    """,
                    (next_state_ver, request.target_version, new_hash, now_ts, current_state_ver),
                )
                if update_cur.rowcount != 1:
                    conn.execute("ROLLBACK;")
                    return SchemaUpgradeReceipt(
                        upgraded=False,
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        new_state_version=current_state_ver,
                        error_code="ERR_STALE_SCHEMA_VERSION",
                        message="Concurrent head modification detected during WAL commit",
                    )

                conn.execute(
                    "UPDATE schema_versions SET status = 'retired' WHERE status = 'active'"
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO schema_versions (
                        schema_version, schema_hash, state_version,
                        effective_start, effective_end, buckets_json,
                        feature_columns_json, normalization_eps, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                    """,
                    (
                        request.target_version,
                        new_hash,
                        next_state_ver,
                        request.effective_start,
                        request.effective_end,
                        json.dumps([b.to_dict() for b in request.buckets]),
                        json.dumps(list(request.feature_columns)),
                        request.normalization_eps,
                        now_ts,
                    ),
                )
                conn.execute("COMMIT;")
                return SchemaUpgradeReceipt(
                    upgraded=True,
                    previous_version=prev_ver,
                    previous_hash=prev_hash,
                    new_version=request.target_version,
                    new_hash=new_hash,
                    new_state_version=next_state_ver,
                    error_code="OK",
                    message=f"Upgraded schema to {request.target_version} ({new_hash})",
                )
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def pre_register(self, request: SchemaUpgradeRequest, status: str = "pending") -> SchemaLifecycleReceipt:
        """Register a future-dated contract version without changing the serving head."""
        candidate_window = EffectiveWindow(request.effective_start, request.effective_end)
        candidate_window.validate()
        for bucket in request.buckets:
            bucket.validate()

        new_hash = compute_schema_hash(
            schema_version=request.target_version,
            buckets=request.buckets,
            feature_columns=request.feature_columns,
            normalization_eps=request.normalization_eps,
        )

        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                head = conn.execute(
                    "SELECT state_version, active_version, active_hash FROM schema_registry_head WHERE singleton_id = 1"
                ).fetchone()
                if head is None:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="pre_register",
                        previous_version="",
                        previous_hash="",
                        new_version=request.target_version,
                        new_hash=new_hash,
                        state_version=0,
                        new_status=status,
                        error_code="ERR_REGISTRY_UNINITIALIZED",
                        message="Schema registry head is not initialized",
                    )

                current_state_ver = int(head["state_version"])
                prev_ver = str(head["active_version"])
                prev_hash = str(head["active_hash"])

                # pre-registration is head-neutral, but the caller's view must still be current.
                if request.expected_state_version != current_state_ver:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="pre_register",
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        state_version=current_state_ver,
                        new_status="",
                        error_code="ERR_STALE_SCHEMA_VERSION",
                        message=(
                            f"Stale state_version={request.expected_state_version}; "
                            f"current committed state_version={current_state_ver}"
                        ),
                    )

                existing_rows = conn.execute("SELECT * FROM schema_versions").fetchall()
                existing_records = [self._row_to_record(r) for r in existing_rows]
                conflicts = tuple(
                    rec.schema_version
                    for rec in existing_records
                    if rec.effective_window.overlaps(candidate_window)
                )
                if conflicts:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="pre_register",
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        state_version=current_state_ver,
                        new_status="",
                        error_code="ERR_EFFECTIVE_WINDOW_OVERLAP",
                        message=f"Effective window overlaps existing versions: {', '.join(conflicts)}",
                    )

                now_ts = utc_now_iso()
                conn.execute(
                    """
                    INSERT OR REPLACE INTO schema_versions (
                        schema_version, schema_hash, state_version,
                        effective_start, effective_end, buckets_json,
                        feature_columns_json, normalization_eps, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        request.target_version,
                        new_hash,
                        current_state_ver,
                        request.effective_start,
                        request.effective_end,
                        json.dumps([b.to_dict() for b in request.buckets]),
                        json.dumps(list(request.feature_columns)),
                        request.normalization_eps,
                        status,
                        now_ts,
                    ),
                )
                conn.execute("COMMIT;")
                return SchemaLifecycleReceipt(
                    committed=True,
                    action="pre_register",
                    previous_version=prev_ver,
                    previous_hash=prev_hash,
                    new_version=request.target_version,
                    new_hash=new_hash,
                    state_version=current_state_ver,
                    new_status=status,
                    message=f"Pre-registered {request.target_version} ({new_hash}) as {status}",
                )
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def activate(self, schema_version: str, expected_state_version: int) -> SchemaLifecycleReceipt:
        """Promote a pre-registered version to the serving head under the optimistic lock."""
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                head = conn.execute(
                    "SELECT state_version, active_version, active_hash FROM schema_registry_head WHERE singleton_id = 1"
                ).fetchone()
                if head is None:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="activate",
                        previous_version="",
                        previous_hash="",
                        new_version=schema_version,
                        new_hash="",
                        state_version=0,
                        new_status="",
                        error_code="ERR_REGISTRY_UNINITIALIZED",
                    )

                current_state_ver = int(head["state_version"])
                prev_ver = str(head["active_version"])
                prev_hash = str(head["active_hash"])

                if expected_state_version != current_state_ver:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="activate",
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        state_version=current_state_ver,
                        new_status="",
                        error_code="ERR_STALE_SCHEMA_VERSION",
                        message=(
                            f"Stale state_version={expected_state_version}; "
                            f"current committed state_version={current_state_ver}"
                        ),
                    )

                row = conn.execute(
                    "SELECT * FROM schema_versions WHERE schema_version = ?",
                    (schema_version,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="activate",
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=schema_version,
                        new_hash="",
                        state_version=current_state_ver,
                        new_status="",
                        error_code="ERR_UNKNOWN_SCHEMA_VERSION",
                        message=f"Unknown schema_version to activate: {schema_version}",
                    )

                new_hash = str(row["schema_hash"])
                next_state_ver = current_state_ver + 1
                now_ts = utc_now_iso()
                update_cur = conn.execute(
                    """
                    UPDATE schema_registry_head
                    SET state_version = ?, active_version = ?, active_hash = ?, updated_at = ?
                    WHERE singleton_id = 1 AND state_version = ?
                    """,
                    (next_state_ver, schema_version, new_hash, now_ts, current_state_ver),
                )
                if update_cur.rowcount != 1:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="activate",
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        state_version=current_state_ver,
                        new_status="",
                        error_code="ERR_STALE_SCHEMA_VERSION",
                        message="Concurrent head modification detected during WAL activation",
                    )

                # exactly one serving row may be active; keep retired/pending semantics intact.
                conn.execute("UPDATE schema_versions SET status = 'retired' WHERE status = 'active'")
                conn.execute(
                    "UPDATE schema_versions SET status = 'active', state_version = ? WHERE schema_version = ?",
                    (next_state_ver, schema_version),
                )
                conn.execute("COMMIT;")
                return SchemaLifecycleReceipt(
                    committed=True,
                    action="activate",
                    previous_version=prev_ver,
                    previous_hash=prev_hash,
                    new_version=schema_version,
                    new_hash=new_hash,
                    state_version=next_state_ver,
                    new_status="active",
                    message=f"Activated {schema_version} ({new_hash})",
                )
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def rollback(self, request: SchemaRollbackRequest) -> SchemaLifecycleReceipt:
        """Restore a previously registered version as the serving head without touching history."""
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                head = conn.execute(
                    "SELECT state_version, active_version, active_hash FROM schema_registry_head WHERE singleton_id = 1"
                ).fetchone()
                if head is None:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="rollback",
                        previous_version="",
                        previous_hash="",
                        new_version=request.target_version,
                        new_hash="",
                        state_version=0,
                        new_status="",
                        error_code="ERR_REGISTRY_UNINITIALIZED",
                    )

                current_state_ver = int(head["state_version"])
                prev_ver = str(head["active_version"])
                prev_hash = str(head["active_hash"])

                if request.expected_state_version != current_state_ver:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="rollback",
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        state_version=current_state_ver,
                        new_status="",
                        error_code="ERR_STALE_SCHEMA_VERSION",
                        message=(
                            f"Stale state_version={request.expected_state_version}; "
                            f"current committed state_version={current_state_ver}"
                        ),
                    )

                row = conn.execute(
                    "SELECT * FROM schema_versions WHERE schema_version = ?",
                    (request.target_version,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="rollback",
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        state_version=current_state_ver,
                        new_status="",
                        error_code="ERR_UNKNOWN_SCHEMA_VERSION",
                        message=f"Unknown rollback target: {request.target_version}",
                    )

                restored_hash = str(row["schema_hash"])
                if request.target_version == prev_ver:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="rollback",
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        state_version=current_state_ver,
                        new_status=str(row["status"]),
                        error_code="ERR_ROLLBACK_NOOP",
                        message=f"{request.target_version} is already the serving head",
                    )

                next_state_ver = current_state_ver + 1
                now_ts = utc_now_iso()
                update_cur = conn.execute(
                    """
                    UPDATE schema_registry_head
                    SET state_version = ?, active_version = ?, active_hash = ?, updated_at = ?
                    WHERE singleton_id = 1 AND state_version = ?
                    """,
                    (next_state_ver, request.target_version, restored_hash, now_ts, current_state_ver),
                )
                if update_cur.rowcount != 1:
                    conn.execute("ROLLBACK;")
                    return SchemaLifecycleReceipt(
                        committed=False,
                        action="rollback",
                        previous_version=prev_ver,
                        previous_hash=prev_hash,
                        new_version=prev_ver,
                        new_hash=prev_hash,
                        state_version=current_state_ver,
                        new_status="",
                        error_code="ERR_STALE_SCHEMA_VERSION",
                        message="Concurrent head modification detected during WAL rollback",
                    )

                # The abandoned version is marked 'withdrawn' so it can never again claim
                # its declared window during point-in-time delivery resolution.
                conn.execute(
                    "UPDATE schema_versions SET status = 'withdrawn' WHERE schema_version = ?",
                    (prev_ver,),
                )
                conn.execute(
                    "UPDATE schema_versions SET status = 'active', state_version = ? WHERE schema_version = ?",
                    (next_state_ver, request.target_version),
                )
                conn.execute("COMMIT;")
                return SchemaLifecycleReceipt(
                    committed=True,
                    action="rollback",
                    previous_version=prev_ver,
                    previous_hash=prev_hash,
                    new_version=request.target_version,
                    new_hash=restored_hash,
                    state_version=next_state_ver,
                    new_status="active",
                    message=f"Rolled back to {request.target_version} ({restored_hash})",
                )
            except Exception:
                conn.execute("ROLLBACK;")
                raise

