"""Continuous quantile tariff bucket bridging and Welford online moment reduction."""

from __future__ import annotations

import math
from typing import Sequence

from customs_bond_feats.tariff_bin_bridge.contracts import (
    TariffBracket,
    WelfordRunningStats,
)


def compute_welford_stats(values: Sequence[float], eps: float = 1e-8) -> WelfordRunningStats:
    """Compute single-pass Welford mean and M2 resistant to catastrophic cancellation."""
    # online Welford reduction avoids E[x^2] - E[x]^2 cancellation under large offsets.
    count = 0
    mean = 0.0
    m2 = 0.0
    min_val = math.inf
    max_val = -math.inf

    for raw in values:
        x = float(raw)
        if not math.isfinite(x):
            continue
        count += 1
        delta = x - mean
        mean += delta / float(count)
        delta2 = x - mean
        m2 += delta * delta2
        if x < min_val:
            min_val = x
        if x > max_val:
            max_val = x

    if count == 0:
        return WelfordRunningStats(
            count=0,
            mean=0.0,
            m2=0.0,
            min_val=0.0,
            max_val=0.0,
            eps=eps,
        )
    return WelfordRunningStats(
        count=count,
        mean=mean,
        m2=max(0.0, m2),
        min_val=min_val,
        max_val=max_val,
        eps=eps,
    )


def locate_source_bucket(
    duty_rate: float,
    brackets: Sequence[TariffBracket],
) -> tuple[TariffBracket, str]:
    """Locate source bucket containing duty_rate under half-open [lower, upper) boundaries."""
    if not brackets:
        raise ValueError("Bracket sequence must not be empty")
    if not math.isfinite(duty_rate):
        return brackets[-1], "ERR_NON_FINITE_DUTY_RATE"
    if duty_rate < brackets[0].lower_rate:
        return brackets[0], "CLAMPED_LOW_DUTY"
    for bracket in brackets:
        if bracket.lower_rate <= duty_rate < bracket.upper_rate:
            return bracket, "OK"
    if duty_rate >= brackets[-1].upper_rate:
        return brackets[-1], "CLAMPED_HIGH_DUTY"
    return brackets[-1], "OK"


def build_bridge_matrix(
    source_brackets: Sequence[TariffBracket],
    target_brackets: Sequence[TariffBracket],
) -> list[list[float]]:
    """Build mass-conserving overlap transition matrix from source buckets to target buckets."""
    if not source_brackets or not target_brackets:
        raise ValueError("Both source and target brackets must be non-empty")

    matrix: list[list[float]] = []
    for src in source_brackets:
        row: list[float] = []
        src_width = src.width()
        for tgt in target_brackets:
            overlap = max(0.0, min(src.upper_rate, tgt.upper_rate) - max(src.lower_rate, tgt.lower_rate))
            row.append(overlap / src_width)
        row_sum = sum(row)
        if row_sum > 0.0:
            row = [val / row_sum for val in row]
        else:
            midpoint = 0.5 * (src.lower_rate + src.upper_rate)
            nearest_idx = min(
                range(len(target_brackets)),
                key=lambda idx: abs(0.5 * (target_brackets[idx].lower_rate + target_brackets[idx].upper_rate) - midpoint),
            )
            row = [1.0 if idx == nearest_idx else 0.0 for idx in range(len(target_brackets))]
        matrix.append(row)
    return matrix


def project_histogram(
    source_weights: Sequence[float],
    source_brackets: Sequence[TariffBracket],
    target_brackets: Sequence[TariffBracket],
) -> tuple[float, ...]:
    """Project a source-version tariff histogram onto target-version buckets preserving mass."""
    if len(source_weights) != len(source_brackets):
        raise ValueError("source_weights length must match source_brackets")
    matrix = build_bridge_matrix(source_brackets, target_brackets)
    projected = [0.0] * len(target_brackets)
    for src_idx, weight in enumerate(source_weights):
        w = float(weight)
        for tgt_idx, trans_prob in enumerate(matrix[src_idx]):
            projected[tgt_idx] += w * trans_prob
    return tuple(projected)


def align_rate_via_bridge(
    duty_rate: float,
    source_brackets: Sequence[TariffBracket],
    target_brackets: Sequence[TariffBracket],
    smoothing_half_width: float = 0.015,
) -> tuple[str, tuple[float, ...], float, str]:
    """Map duty_rate through source bracket overlap and local continuous kernel onto target buckets."""
    src_bucket, diag = locate_source_bucket(duty_rate, source_brackets)
    if diag == "ERR_NON_FINITE_DUTY_RATE":
        uniform = 1.0 / float(len(target_brackets))
        return src_bucket.bucket_id, tuple(uniform for _ in target_brackets), 0.5, diag

    clamped_rate = min(max(duty_rate, target_brackets[0].lower_rate), target_brackets[-1].upper_rate)
    kernel_lo = max(src_bucket.lower_rate, clamped_rate - smoothing_half_width)
    kernel_hi = min(src_bucket.upper_rate, clamped_rate + smoothing_half_width)
    if kernel_hi <= kernel_lo:
        kernel_lo = src_bucket.lower_rate
        kernel_hi = src_bucket.upper_rate

    kernel_width = max(1e-12, kernel_hi - kernel_lo)
    weights: list[float] = []
    for tgt in target_brackets:
        overlap = max(0.0, min(kernel_hi, tgt.upper_rate) - max(kernel_lo, tgt.lower_rate))
        weights.append(overlap / kernel_width)

    total = sum(weights)
    if total <= 0.0:
        tgt_bucket, _ = locate_source_bucket(clamped_rate, target_brackets)
        weights = [1.0 if b.bucket_id == tgt_bucket.bucket_id else 0.0 for b in target_brackets]
    else:
        weights = [w / total for w in weights]

    expected_quantile = 0.0
    for w, tgt in zip(weights, target_brackets):
        mid_q = 0.5 * (tgt.quantile_low + tgt.quantile_high)
        expected_quantile += w * mid_q

    return src_bucket.bucket_id, tuple(weights), expected_quantile, diag
