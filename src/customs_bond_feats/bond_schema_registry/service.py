"""Public service facade for customs bond schema versioning and propagation hooks."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable

from customs_bond_feats.bond_schema_registry.contracts import (
    EffectiveWindow,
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
