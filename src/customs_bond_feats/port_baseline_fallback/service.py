"""Public service facade for hierarchical bonded port-category baseline fallback."""

from __future__ import annotations

from typing import Any, Sequence

from customs_bond_feats.port_baseline_fallback.contracts import (
    FallbackImputationResult,
    FallbackQuery,
    PortCategoryBaseline,
    PortFallbackCacheStats,
)
from customs_bond_feats.port_baseline_fallback.port_imputer import (
    impute_with_hierarchy,
    select_port_baseline,
)


class PortBaselineFallbackService:
    """Provides schema-aware port-category fallback imputation with cache invalidation."""

    def __init__(self, shrinkage_k: float = 4.0, min_direct_observations: int = 3) -> None:
        self._shrinkage_k = float(shrinkage_k)
        self._min_direct_observations = int(min_direct_observations)
        self._baselines: list[PortCategoryBaseline] = []
        self._active_schema_hash = ""
        self._lookup_cache: dict[tuple[str, str, str, str], tuple[str, float, float, float, float, str]] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    def load_baselines(
        self,
        raw_baselines: Sequence[dict[str, Any]],
        schema_hash: str,
    ) -> list[PortCategoryBaseline]:
        """Load baseline records bound to an explicit schema_hash."""
        loaded: list[PortCategoryBaseline] = []
        for item in raw_baselines:
            loaded.append(
                PortCategoryBaseline(
                    port_code=str(item["port_code"]),
                    category_code=str(item["category_code"]),
                    schema_version=str(item.get("schema_version", "v2")),
                    schema_hash=str(item.get("schema_hash", schema_hash)),
                    effective_window_start=str(item["effective_window_start"]),
                    effective_window_end=str(item["effective_window_end"]),
                    sample_count=int(item["sample_count"]),
                    median_clearance_hours=float(item["median_clearance_hours"]),
                    p90_clearance_hours=float(item["p90_clearance_hours"]),
                    baseline_turnover_rate=float(item["baseline_turnover_rate"]),
                    baseline_duty_rate=float(item["baseline_duty_rate"]),
                    confidence_weight=float(item.get("confidence_weight", 0.85)),
                )
            )
        self._baselines = loaded
        self._active_schema_hash = schema_hash
        self._lookup_cache.clear()
        return loaded

    def rebind_schema_hash(
        self,
        new_schema_hash: str,
        new_effective_end: str | None = None,
    ) -> None:
        """Clone loaded baselines under a new active schema_hash during version promotion."""
        self._baselines = [
            PortCategoryBaseline(
                port_code=b.port_code,
                category_code=b.category_code,
                schema_version=b.schema_version,
                schema_hash=new_schema_hash,
                effective_window_start=b.effective_window_start,
                effective_window_end=new_effective_end or b.effective_window_end,
                sample_count=b.sample_count,
                median_clearance_hours=b.median_clearance_hours,
                p90_clearance_hours=b.p90_clearance_hours,
                baseline_turnover_rate=b.baseline_turnover_rate,
                baseline_duty_rate=b.baseline_duty_rate,
                confidence_weight=b.confidence_weight,
            )
            for b in self._baselines
        ]
        self.invalidate_cache(new_schema_hash, reason="schema_rebind")

    def invalidate_cache(self, new_schema_hash: str, reason: str = "schema_upgrade") -> str:
        """Invalidate port baseline lookup cache when schema hash changes."""
        # purge stale port baseline lookup cache on schema version upgrade.
        if self._lookup_cache or (self._active_schema_hash and self._active_schema_hash != new_schema_hash):
            self._lookup_cache.clear()
            self._invalidations += 1
        self._active_schema_hash = new_schema_hash
        return f"port_baseline_fallback:{reason}"

    def _ensure_schema_hash(self, schema_hash: str) -> None:
        if not self._active_schema_hash:
            self._active_schema_hash = schema_hash
        elif self._active_schema_hash != schema_hash:
            self.invalidate_cache(schema_hash, reason="schema_hash_mismatch")

    def impute(self, query: FallbackQuery) -> FallbackImputationResult:
        """Impute fallback clearance/turnover/duty features for one SKU query."""
        self._ensure_schema_hash(query.schema_hash)
        cache_key = (query.schema_hash, query.port_code, query.category_code, query.event_ts[:13])
        cached = self._lookup_cache.get(cache_key)
        if cached is not None:
            self._hits += 1
            cache_hit = True
            resolved = cached
        else:
            self._misses += 1
            cache_hit = False
            resolved = select_port_baseline(
                baselines=self._baselines,
                port_code=query.port_code,
                category_code=query.category_code,
                event_ts=query.event_ts,
                schema_hash=query.schema_hash,
            )
            self._lookup_cache[cache_key] = resolved

        tier, base_h, base_t, base_d, base_conf, base_reason = resolved
        return impute_with_hierarchy(
            query=query,
            tier=tier,
            base_hours=base_h,
            base_turnover=base_t,
            base_duty=base_d,
            base_confidence=base_conf,
            base_reason=base_reason,
            shrinkage_k=self._shrinkage_k,
            min_direct_observations=self._min_direct_observations,
            cache_hit=cache_hit,
        )

    def cache_stats(self) -> PortFallbackCacheStats:
        return PortFallbackCacheStats(
            active_schema_hash=self._active_schema_hash,
            indexed_baselines=len(self._baselines),
            cache_entries=len(self._lookup_cache),
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
        )
