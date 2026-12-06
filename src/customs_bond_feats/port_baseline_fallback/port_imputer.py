"""Hierarchical shrinkage imputation and half-open window matching for bonded ports."""

from __future__ import annotations

import math
from typing import Sequence

from customs_bond_feats.core.bond_sqlite import parse_utc_timestamp
from customs_bond_feats.port_baseline_fallback.contracts import (
    FallbackImputationResult,
    FallbackQuery,
    PortCategoryBaseline,
)


def is_baseline_active_at(baseline: PortCategoryBaseline, event_ts: str) -> bool:
    """Check whether baseline is active at event_ts under half-open [start, end)."""
    # half-open interval boundary [start, end) prevents dual-window ambiguity.
    instant = parse_utc_timestamp(event_ts)
    start_dt = parse_utc_timestamp(baseline.effective_window_start)
    end_dt = parse_utc_timestamp(baseline.effective_window_end)
    return start_dt <= instant < end_dt


def select_port_baseline(
    baselines: Sequence[PortCategoryBaseline],
    port_code: str,
    category_code: str,
    event_ts: str,
    schema_hash: str,
) -> tuple[str, float, float, float, float, str]:
    """Resolve matching port-category baseline, port-global aggregate, or network prior."""
    active_for_schema = [
        b
        for b in baselines
        if b.schema_hash == schema_hash
        and b.sample_count > 0
        and is_baseline_active_at(b, event_ts)
    ]

    exact = [
        b
        for b in active_for_schema
        if b.port_code == port_code and b.category_code == category_code
    ]
    if exact:
        best = max(exact, key=lambda b: b.sample_count)
        return (
            "PORT_CATEGORY_BASELINE",
            best.median_clearance_hours,
            best.baseline_turnover_rate,
            best.baseline_duty_rate,
            best.confidence_weight,
            "MATCH_PORT_CATEGORY",
        )

    port_matches = [b for b in active_for_schema if b.port_code == port_code]
    if port_matches:
        total_n = float(sum(b.sample_count for b in port_matches))
        w_hours = sum(b.median_clearance_hours * b.sample_count for b in port_matches) / total_n
        w_turn = sum(b.baseline_turnover_rate * b.sample_count for b in port_matches) / total_n
        w_duty = sum(b.baseline_duty_rate * b.sample_count for b in port_matches) / total_n
        w_conf = sum(b.confidence_weight * b.sample_count for b in port_matches) / total_n
        return (
            "PORT_GLOBAL_BASELINE",
            w_hours,
            w_turn,
            w_duty,
            w_conf * 0.85,
            "FALLBACK_PORT_GLOBAL",
        )

    return (
        "NETWORK_PRIOR_SAFE",
        14.5,
        0.18,
        0.119,
        0.45,
        "FALLBACK_NETWORK_PRIOR",
    )


def impute_with_hierarchy(
    query: FallbackQuery,
    tier: str,
    base_hours: float,
    base_turnover: float,
    base_duty: float,
    base_confidence: float,
    base_reason: str,
    shrinkage_k: float = 4.0,
    min_direct_observations: int = 3,
    cache_hit: bool = False,
) -> FallbackImputationResult:
    """Blend valid direct SKU telemetry with resolved port baseline via empirical Bayes shrinkage."""
    obs_hours = (
        float(query.observed_clearance_hours)
        if query.observed_clearance_hours is not None and math.isfinite(query.observed_clearance_hours)
        else None
    )
    obs_turn = (
        float(query.observed_turnover_rate)
        if query.observed_turnover_rate is not None and math.isfinite(query.observed_turnover_rate)
        else None
    )
    obs_duty = (
        float(query.observed_duty_rate)
        if query.observed_duty_rate is not None and math.isfinite(query.observed_duty_rate)
        else None
    )

    # OOD observations bypass direct telemetry and fall back completely to port baseline.
    if query.is_ood or obs_hours is None or query.observed_observations <= 0:
        reason = f"OOD_FORCE_{base_reason}" if query.is_ood else f"COLD_START_{base_reason}"
        return FallbackImputationResult(
            sku_id=query.sku_id,
            port_code=query.port_code,
            category_code=query.category_code,
            schema_hash=query.schema_hash,
            fallback_tier=tier,
            imputed_clearance_hours=round(base_hours, 6),
            imputed_turnover_rate=round(base_turnover, 6),
            imputed_duty_rate=round(base_duty, 6),
            blended_confidence=round(base_confidence, 6),
            cache_hit=cache_hit,
            reason_code=reason,
        )

    n = float(max(0, query.observed_observations))
    alpha = n / (n + max(1e-6, shrinkage_k))
    blended_hours = alpha * obs_hours + (1.0 - alpha) * base_hours
    blended_turn = alpha * (obs_turn if obs_turn is not None else base_turnover) + (1.0 - alpha) * base_turnover
    blended_duty = alpha * (obs_duty if obs_duty is not None else base_duty) + (1.0 - alpha) * base_duty
    blended_conf = alpha * 0.96 + (1.0 - alpha) * base_confidence

    if query.observed_observations >= min_direct_observations:
        final_tier = "OBSERVED_DIRECT"
        reason = "DIRECT_WITH_SHRINKAGE"
    else:
        final_tier = tier
        reason = f"SHRINKAGE_{base_reason}"

    return FallbackImputationResult(
        sku_id=query.sku_id,
        port_code=query.port_code,
        category_code=query.category_code,
        schema_hash=query.schema_hash,
        fallback_tier=final_tier,
        imputed_clearance_hours=round(blended_hours, 6),
        imputed_turnover_rate=round(blended_turn, 6),
        imputed_duty_rate=round(blended_duty, 6),
        blended_confidence=round(blended_conf, 6),
        cache_hit=cache_hit,
        reason_code=reason,
    )
