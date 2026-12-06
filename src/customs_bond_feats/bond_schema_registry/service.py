"""Public service facade for customs bond schema versioning and propagation hooks."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable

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
from customs_bond_feats.bond_schema_registry.schema_wal import SchemaWALStore
from customs_bond_feats.core.bond_sqlite import BondSQLiteStore, utc_now_iso

InvalidationHook = Callable[[str, str, str], str | None]


class BondSchemaRegistryService:
    """Manages customs feature contract versions, half-open windows, and upgrade hooks."""

    def __init__(self, store: BondSQLiteStore | None = None) -> None:
        self._store = store or BondSQLiteStore()
        self._wal = SchemaWALStore(self._store)
        self._invalidation_hooks: list[tuple[str, InvalidationHook]] = []

    def register_invalidation_hook(self, module_name: str, hook: InvalidationHook) -> None:
        """Subscribe a downstream module cache invalidator to schema upgrades."""
        for existing_name, _ in self._invalidation_hooks:
            if existing_name == module_name:
                return
        self._invalidation_hooks.append((module_name, hook))

    def bootstrap_from_dicts(self, raw_versions: list[dict[str, Any]]) -> list[SchemaVersionRecord]:
        """Seed initial schema versions from configuration dictionaries."""
        records: list[SchemaVersionRecord] = []
        now_ts = utc_now_iso()
        for item in raw_versions:
            buckets = tuple(
                TariffBucketSpec(
                    bucket_id=str(b["bucket_id"]),
                    label=str(b["label"]),
                    lower_rate=float(b["lower_rate"]),
                    upper_rate=float(b["upper_rate"]),
                    quantile_low=float(b["quantile_low"]),
                    quantile_high=float(b["quantile_high"]),
                )
                for b in item["buckets"]
            )
            columns = tuple(str(c) for c in item["feature_columns"])
            eps = float(item.get("normalization_eps", 1e-8))
            schema_version = str(item["schema_version"])
            schema_hash = compute_schema_hash(schema_version, buckets, columns, eps)
            records.append(
                SchemaVersionRecord(
                    schema_version=schema_version,
                    schema_hash=schema_hash,
                    state_version=int(item["state_version"]),
                    effective_window=EffectiveWindow(
                        start_ts=str(item["effective_start"]),
                        end_ts=str(item["effective_end"]),
                    ),
                    buckets=buckets,
                    feature_columns=columns,
                    normalization_eps=eps,
                    status=str(item.get("status", "retired")),
                    created_at=str(item.get("created_at", now_ts)),
                )
            )
        self._wal.seed_versions(records)
        return self._wal.list_versions()

    def get_active_schema(self) -> SchemaVersionRecord:
        active = self._wal.get_active_schema()
        if active is None:
            raise RuntimeError("No active schema version found in registry")
        return active

    def get_version(self, schema_version: str) -> SchemaVersionRecord:
        record = self._wal.get_version(schema_version)
        if record is None:
            raise KeyError(f"Unknown schema_version: {schema_version}")
        return record

    def list_versions(self) -> list[SchemaVersionRecord]:
        return self._wal.list_versions()

    def resolve_version_at(self, instant_ts: str) -> SchemaVersionRecord:
        record = self._wal.resolve_at(instant_ts)
        if record is None:
            raise LookupError(f"No schema version effective at {instant_ts}")
        return record

    def serving_version_at(self, instant_ts: str) -> SchemaVersionRecord | None:
        """Resolve the schema that governs a delivery produced at instant_ts.

        The committed serving head always takes precedence, so a pre-registered or
        rolled-back version can never silently claim in-flight cargo. A not-yet-effective
        head (pre-registered future tax rules) still governs only instants inside its own
        half-open window; earlier instants fall back to the historical windowed version
        that was already serving (old baseline for in-flight cargo).
        """
        return self.serving_version_at(instant_ts)


    def upgrade_schema(self, request: SchemaUpgradeRequest) -> SchemaUpgradeReceipt:
        """Commit optimistic schema upgrade and notify subscribed downstream caches."""
        receipt = self._wal.commit_upgrade(request)
        if not receipt.upgraded:
            return receipt

        invalidated: list[str] = []
        for module_name, hook in self._invalidation_hooks:
            ack = hook(receipt.new_hash, receipt.new_version, request.reason)
            invalidated.append(ack or module_name)
        return replace(receipt, invalidated_modules=tuple(invalidated))

    def _notify_invalidation(self, new_hash: str, new_version: str, reason: str) -> tuple[str, ...]:
        invalidated: list[str] = []
        for module_name, hook in self._invalidation_hooks:
            ack = hook(new_hash, new_version, reason)
            invalidated.append(ack or module_name)
        return tuple(invalidated)

    def pre_register_schema(self, request: SchemaUpgradeRequest) -> SchemaLifecycleReceipt:
        """Register a future-dated contract version without promoting it to serving head."""
        return self._wal.pre_register(request, status="pending")

    def activate_schema(self, schema_version: str, expected_state_version: int) -> SchemaLifecycleReceipt:
        """Promote a pre-registered version to the serving head and invalidate downstream caches."""
        receipt = self._wal.activate(schema_version, expected_state_version)
        if not receipt.committed:
            return receipt
        invalidated = self._notify_invalidation(receipt.new_hash, receipt.new_version, "schema_activate")
        return replace(receipt, invalidated_modules=invalidated)

    def rollback_schema(self, request: SchemaRollbackRequest) -> SchemaLifecycleReceipt:
        """Restore a registered version as serving head; history and delivered frames survive."""
        receipt = self._wal.rollback(request)
        if not receipt.committed:
            return receipt
        invalidated = self._notify_invalidation(receipt.new_hash, receipt.new_version, request.reason)
        return replace(receipt, invalidated_modules=invalidated)

    def serving_version_at(self, instant_ts: str) -> SchemaVersionRecord | None:
        """Resolve the schema that governs a delivery produced at instant_ts.

        Resolution order mirrors the customs rollout lifecycle:

        1. the committed serving head (active or pre-registered pending) governs
           instants inside its own half-open window;
        2. otherwise any non-withdrawn registered version whose window contains the
           instant governs it — this keeps *in-flight cargo before a pre-registered
           effective date* on the old baseline, and lets a pending version take over
           automatically on its effective date;
        3. if no window covers the instant (e.g., a rollback restored an older head),
           the restored head governs new restock frames ("新的备货按恢复的版本出帧").

        Withdrawn (rolled-back) versions are never eligible, so they can never again
        claim their declared window.
        """
        head = self._wal.get_active_schema()
        if head is not None and head.status in ("active", "pending"):
            if head.effective_window.contains(instant_ts):
                return head
        resolved = self._wal.resolve_at(
            instant_ts, serving_statuses=("active", "retired", "pending")
        )
        if resolved is not None:
            return resolved
        if head is not None and head.status in ("active", "pending"):
            return head
        return None

