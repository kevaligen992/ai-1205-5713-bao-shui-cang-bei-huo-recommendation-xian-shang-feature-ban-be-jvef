"""Batch-invariant masked sequence statistics and feature vector assembly."""

from __future__ import annotations

import math
from typing import Sequence

from customs_bond_feats.restock_feature_packer.contracts import (
    PackedFeatureFrame,
    SkuPackInput,
    SkuTurnoverSequencePoint,
)

BASE_FEATURE_NAMES: tuple[str, ...] = (
    "turnover_welford_mean",
    "turnover_welford_std",
    "masked_last_velocity",
    "days_of_supply",
    "oof_clearance_hours",
    "normalized_duty_z",
    "imputed_clearance_hours",
    "imputed_turnover_rate",
    "blended_confidence",
    "ood_flag",
)


def _welford_masked_moments(
    points: Sequence[SkuTurnoverSequencePoint],
    eps: float = 1e-8,
) -> tuple[float, float, int, SkuTurnoverSequencePoint | None]:
    """Compute per-SKU Welford mean/std strictly over valid unmasked sequence steps."""
    #  & Welford single-pass reduction strictly over valid mask==1 steps.
    count = 0
    mean = 0.0
    m2 = 0.0
    last_valid: SkuTurnoverSequencePoint | None = None

    for pt in points:
        if not pt.valid or not math.isfinite(pt.daily_units_sold):
            continue
        x = float(pt.daily_units_sold)
        count += 1
        delta = x - mean
        mean += delta / float(count)
        delta2 = x - mean
        m2 += delta * delta2
        last_valid = pt

    if count == 0:
        return 0.0, math.sqrt(eps), 0, None

    var = max(0.0, m2 / float(count))
    std = math.sqrt(var + eps)
    return mean, std, count, last_valid


def assemble_sku_frame(
    item: SkuPackInput,
    pad_to_len: int,
    normalization_eps: float = 1e-8,
    cache_hit: bool = False,
) -> PackedFeatureFrame:
    """Assemble one SKU's feature frame identically regardless of batch padding length."""
    valid_points = [pt for pt in item.sequence if pt.valid and math.isfinite(pt.daily_units_sold)]
    target_len = max(pad_to_len, len(item.sequence), 1)

    mask: list[int] = []
    padded_sales: list[float] = []
    for idx in range(target_len):
        if idx < len(item.sequence) and item.sequence[idx].valid and math.isfinite(item.sequence[idx].daily_units_sold):
            mask.append(1)
            padded_sales.append(float(item.sequence[idx].daily_units_sold))
        else:
            mask.append(0)
            padded_sales.append(0.0)

    # compute all temporal stats strictly from valid_points, ignoring padded slots.
    mean_sold, std_sold, valid_count, last_valid = _welford_masked_moments(
        valid_points, eps=normalization_eps
    )

    diagnostics: list[str] = []
    if valid_count == 0:
        diagnostics.append("WARN_ZERO_VALID_TURNOVER_STEPS")
        last_velocity = item.imputed_turnover_rate * 25.0
        days_of_supply = item.imputed_clearance_hours / 24.0 + 7.0
    else:
        assert last_valid is not None
        last_velocity = float(last_valid.daily_units_sold)
        total_stock = float(max(0, last_valid.on_hand_qty + last_valid.in_transit_qty))
        denom = max(mean_sold, 0.25)
        days_of_supply = min(365.0, total_stock / denom)

    if item.is_ood:
        diagnostics.append("OOD_FALLBACK_ACTIVE")
    if item.fallback_tier != "OBSERVED_DIRECT":
        diagnostics.append(f"TIER_{item.fallback_tier}")
    if not diagnostics:
        diagnostics.append("OK")

    tariff_names = tuple(f"tariff_bin_{idx}" for idx in range(len(item.aligned_tariff_dist)))
    feature_names = BASE_FEATURE_NAMES + tariff_names
    scalar_features = (
        round(mean_sold, 8),
        round(std_sold, 8),
        round(last_velocity, 8),
        round(days_of_supply, 8),
        round(float(item.oof_clearance_hours), 8),
        round(float(item.normalized_duty_z), 8),
        round(float(item.imputed_clearance_hours), 8),
        round(float(item.imputed_turnover_rate), 8),
        round(float(item.blended_confidence), 8),
        1.0 if item.is_ood else 0.0,
    )
    tariff_features = tuple(round(float(v), 8) for v in item.aligned_tariff_dist)

    return PackedFeatureFrame(
        sku_id=item.sku_id,
        schema_hash=item.schema_hash,
        seq_len_valid=valid_count,
        seq_len_padded=target_len,
        sequence_mask=tuple(mask),
        padded_sales_seq=tuple(padded_sales),
        turnover_welford_mean=round(mean_sold, 8),
        turnover_welford_std=round(std_sold, 8),
        masked_last_velocity=round(last_velocity, 8),
        days_of_supply=round(days_of_supply, 8),
        feature_names=feature_names,
        feature_vector=scalar_features + tariff_features,
        fallback_tier=item.fallback_tier,
        is_ood=item.is_ood,
        cache_hit=cache_hit,
        diagnostic_codes=tuple(diagnostics),
    )
