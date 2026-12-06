"""Service facade for cross-version HS tariff bucket bridging and Welford scaling."""

from __future__ import annotations

import math
from typing import Sequence

from customs_bond_feats.tariff_bin_bridge.bin_mapper import (
    align_rate_via_bridge,
    compute_welford_stats,
    project_histogram,
)
from customs_bond_feats.tariff_bin_bridge.contracts import (
    AlignedTariffVector,
    BridgeCacheStats,
    TariffBracket,
    TariffSample,
    WelfordRunningStats,
)


class TariffBinBridgeService:
    """Bridges historical HS tariff buckets across schema versions with schema-hash caching."""

    def __init__(self, normalization_eps: float = 1e-8) -> None:
        self._normalization_eps = normalization_eps
        self._active_schema_hash = ""
        self._cache: dict[tuple[str, str, str, str, int], AlignedTariffVector] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._duty_stats = WelfordRunningStats(
            count=0, mean=0.0, m2=0.0, min_val=0.0, max_val=0.0, eps=normalization_eps
        )

    def fit_duty_stats(self, duty_rates: Sequence[float], eps: float | None = None) -> WelfordRunningStats:
        """Fit Welford moments on reference duty rates using epsilon inside the square root."""
        active_eps = self._normalization_eps if eps is None else float(eps)
        self._duty_stats = compute_welford_stats(duty_rates, eps=active_eps)
        return self._duty_stats

    def invalidate_cache(self, new_schema_hash: str, reason: str = "schema_upgrade") -> str:
        """Clear cached tariff alignments when schema hash evolves."""
        # prevent stale cross-version tariff bucket reuse after schema hash change.
        if self._cache or (self._active_schema_hash and self._active_schema_hash != new_schema_hash):
            self._cache.clear()
            self._invalidations += 1
        self._active_schema_hash = new_schema_hash
        return f"tariff_bin_bridge:{reason}"

    def _ensure_schema_hash(self, schema_hash: str) -> None:
        # Track the most-recently seen hash for stats only. Concurrency of old/new batches
        # is safe because every cache key already carries schema_hash; we must NOT purge
        # sibling-version entries here or alternating batches would thrash the cache.
        self._active_schema_hash = schema_hash

    def align_sample(
        self,
        sample: TariffSample,
        source_brackets: Sequence[TariffBracket],
        target_brackets: Sequence[TariffBracket],
        target_version: str,
    ) -> AlignedTariffVector:
        """Align a single SKU tariff observation from source_version to target_version."""
        self._ensure_schema_hash(sample.schema_hash)
        quantized_rate = int(round(sample.duty_rate * 1_000_000)) if math.isfinite(sample.duty_rate) else -1
        cache_key = (
            sample.schema_hash,
            sample.source_version,
            target_version,
            sample.hs_code,
            quantized_rate,
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._hits += 1
            return AlignedTariffVector(
                sku_id=sample.sku_id,
                hs_code=cached.hs_code,
                source_version=cached.source_version,
                target_version=cached.target_version,
                schema_hash=cached.schema_hash,
                source_bucket_id=cached.source_bucket_id,
                target_bucket_ids=cached.target_bucket_ids,
                target_distribution=cached.target_distribution,
                expected_tariff_quantile=cached.expected_tariff_quantile,
                normalized_duty_z=cached.normalized_duty_z,
                cache_hit=True,
                diagnostic_code=cached.diagnostic_code,
            )

        self._misses += 1
        src_bucket_id, dist, exp_q, diag = align_rate_via_bridge(
            duty_rate=sample.duty_rate,
            source_brackets=source_brackets,
            target_brackets=target_brackets,
        )
        norm_z = self._duty_stats.normalize(sample.duty_rate) if math.isfinite(sample.duty_rate) else 0.0
        result = AlignedTariffVector(
            sku_id=sample.sku_id,
            hs_code=sample.hs_code,
            source_version=sample.source_version,
            target_version=target_version,
            schema_hash=sample.schema_hash,
            source_bucket_id=src_bucket_id,
            target_bucket_ids=tuple(b.bucket_id for b in target_brackets),
            target_distribution=dist,
            expected_tariff_quantile=exp_q,
            normalized_duty_z=norm_z,
            cache_hit=False,
            diagnostic_code=diag,
        )
        self._cache[cache_key] = result
        return result

    def align_batch(
        self,
        samples: Sequence[TariffSample],
        brackets_by_version: dict[str, Sequence[TariffBracket]],
        target_version: str,
    ) -> list[AlignedTariffVector]:
        """Align a batch of tariff samples into target_version bucket space."""
        target_brackets = brackets_by_version[target_version]
        return [
            self.align_sample(
                sample=s,
                source_brackets=brackets_by_version[s.source_version],
                target_brackets=target_brackets,
                target_version=target_version,
            )
            for s in samples
        ]

    @staticmethod
    def bridge_histogram(
        source_weights: Sequence[float],
        source_brackets: Sequence[TariffBracket],
        target_brackets: Sequence[TariffBracket],
    ) -> tuple[float, ...]:
        """Bridge an aggregated source-version bucket distribution onto target buckets."""
        return project_histogram(source_weights, source_brackets, target_brackets)

    def cache_stats(self) -> BridgeCacheStats:
        return BridgeCacheStats(
            active_schema_hash=self._active_schema_hash,
            entries=len(self._cache),
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
        )
