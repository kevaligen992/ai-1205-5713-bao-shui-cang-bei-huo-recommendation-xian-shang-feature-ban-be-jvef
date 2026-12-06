"""Public service facade for batch-invariant feature frame assembly and schema-hash caching."""

from __future__ import annotations

from typing import Sequence

from customs_bond_feats.core.bond_sqlite import canonical_digest
from customs_bond_feats.restock_feature_packer.contracts import (
    BatchPackOutput,
    PackedFeatureFrame,
    PackerCacheStats,
    SkuPackInput,
)
from customs_bond_feats.restock_feature_packer.frame_assembler import assemble_sku_frame


def stamp_frame_digest(frame: PackedFeatureFrame) -> PackedFeatureFrame:
    """Return a copy of the frame carrying its reproducible, batch-invariant digest."""
    from dataclasses import replace

    digest = canonical_digest(frame.digest_payload())[:16]
    return replace(frame, frame_digest=digest)



class RestockFeaturePackerService:
    """Assembles padded batch feature frames invariant to sibling sequence lengths."""

    def __init__(self, normalization_eps: float = 1e-8) -> None:
        self._normalization_eps = float(normalization_eps)
        self._active_schema_hash = ""
        self._frame_cache: dict[tuple[str, str, str], PackedFeatureFrame] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    def invalidate_cache(self, new_schema_hash: str, reason: str = "schema_upgrade") -> str:
        """Invalidate packed feature cache whenever upstream schema hash changes."""
        # discard cached packed frames when schema hash updates.
        if self._frame_cache or (self._active_schema_hash and self._active_schema_hash != new_schema_hash):
            self._frame_cache.clear()
            self._invalidations += 1
        self._active_schema_hash = new_schema_hash
        return f"restock_feature_packer:{reason}"

    def _ensure_schema_hash(self, schema_hash: str) -> None:
        # Track the most-recently seen hash for stats only; keys already carry schema_hash,
        # so alternating old/new batches must not purge each other's cached frames.
        self._active_schema_hash = schema_hash

    @staticmethod
    def _input_digest(item: SkuPackInput) -> str:
        return canonical_digest(
            {
                "sku_id": item.sku_id,
                "schema_hash": item.schema_hash,
                "seq": [(p.daily_units_sold, p.on_hand_qty, p.in_transit_qty, p.valid) for p in item.sequence],
                "tariff": list(item.aligned_tariff_dist),
                "oof": item.oof_clearance_hours,
                "duty_z": item.normalized_duty_z,
                "imp_h": item.imputed_clearance_hours,
                "imp_t": item.imputed_turnover_rate,
                "conf": item.blended_confidence,
                "tier": item.fallback_tier,
                "ood": item.is_ood,
            }
        )[:16]

    def pack_single(self, item: SkuPackInput, pad_to_len: int | None = None) -> PackedFeatureFrame:
        """Pack one SKU feature frame with optional explicit padding target."""
        self._ensure_schema_hash(item.schema_hash)
        target_pad = max(len(item.sequence), 1) if pad_to_len is None else int(pad_to_len)
        digest = self._input_digest(item)
        cache_key = (item.schema_hash, item.sku_id, f"{digest}:{target_pad}")
        cached = self._frame_cache.get(cache_key)
        if cached is not None:
            self._hits += 1
            return stamp_frame_digest(
                PackedFeatureFrame(
                    sku_id=cached.sku_id,
                    schema_hash=cached.schema_hash,
                    seq_len_valid=cached.seq_len_valid,
                    seq_len_padded=cached.seq_len_padded,
                    sequence_mask=cached.sequence_mask,
                    padded_sales_seq=cached.padded_sales_seq,
                    turnover_welford_mean=cached.turnover_welford_mean,
                    turnover_welford_std=cached.turnover_welford_std,
                    masked_last_velocity=cached.masked_last_velocity,
                    days_of_supply=cached.days_of_supply,
                    feature_names=cached.feature_names,
                    feature_vector=cached.feature_vector,
                    fallback_tier=cached.fallback_tier,
                    is_ood=cached.is_ood,
                    cache_hit=True,
                    diagnostic_codes=cached.diagnostic_codes,
                    frame_digest=cached.frame_digest,
                )
            )

        self._misses += 1
        frame = assemble_sku_frame(
            item=item,
            pad_to_len=target_pad,
            normalization_eps=self._normalization_eps,
            cache_hit=False,
        )
        frame = stamp_frame_digest(frame)
        self._frame_cache[cache_key] = frame
        return frame

    def pack_batch(self, items: Sequence[SkuPackInput]) -> BatchPackOutput:
        """Pack a mixed-length batch of SKUs preserving exact per-SKU batch invariance."""
        if not items:
            return BatchPackOutput(
                batch_size=0,
                max_seq_len=0,
                schema_hash=self._active_schema_hash,
                frames=(),
                batch_digest=canonical_digest([]),
            )
        max_len = max(max(len(it.sequence) for it in items), 1)
        frames = tuple(self.pack_single(it, pad_to_len=max_len) for it in items)
        digest = canonical_digest([f.feature_vector for f in frames])[:16]
        return BatchPackOutput(
            batch_size=len(frames),
            max_seq_len=max_len,
            schema_hash=frames[0].schema_hash,
            frames=frames,
            batch_digest=digest,
        )

    def verify_batch_invariance(self, items: Sequence[SkuPackInput], atol: float = 1e-6) -> tuple[bool, float]:
        """Verify batch=1 vs full-batch feature vectors match within atol."""
        if not items:
            return True, 0.0
        batch_out = self.pack_batch(items)
        max_diff = 0.0
        for item, batch_frame in zip(items, batch_out.frames):
            single_frame = self.pack_single(item, pad_to_len=len(item.sequence))
            for a, b in zip(single_frame.feature_vector, batch_frame.feature_vector):
                max_diff = max(max_diff, abs(a - b))
        return max_diff <= atol, max_diff

    def cache_stats(self) -> PackerCacheStats:
        return PackerCacheStats(
            active_schema_hash=self._active_schema_hash,
            entries=len(self._frame_cache),
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
        )
