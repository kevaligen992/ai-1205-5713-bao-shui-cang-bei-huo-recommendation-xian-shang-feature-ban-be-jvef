"""PSI drift computation, zero-positive-safe metrics, temperature scaling, and OOD gating."""

from __future__ import annotations

import math
from typing import Sequence

from customs_bond_feats.duty_psi_monitor.contracts import (
    CalibrationSummary,
    DistributionSummary,
    OODProfile,
    OODScoreResult,
)


def stable_sigmoid(logit: float) -> float:
    """Numerically stable logistic sigmoid avoiding exp overflow on extreme logits."""
    if not math.isfinite(logit):
        return 0.5
    if logit >= 0.0:
        z = math.exp(-logit)
        return 1.0 / (1.0 + z)
    z = math.exp(logit)
    return z / (1.0 + z)


def stable_binary_energy(logit: float, temperature: float) -> float:
    """Compute -T * log(exp(logit / T) + 1) using max-shifted LogSumExp."""
    t = max(1e-4, float(temperature))
    scaled = max(-500.0, min(500.0, float(logit) / t))
    m = max(scaled, 0.0)
    lse = m + math.log(math.exp(scaled - m) + math.exp(0.0 - m))
    return -t * lse


def compute_ece(probs: Sequence[float], labels: Sequence[int], num_bins: int = 10) -> float:
    """Compute Expected Calibration Error across equal-width probability bins."""
    n = len(probs)
    if n == 0:
        return 0.0
    ece = 0.0
    for b_idx in range(num_bins):
        lo = b_idx / float(num_bins)
        hi = (b_idx + 1) / float(num_bins)
        members = [
            (p, y)
            for p, y in zip(probs, labels)
            if (lo <= p < hi) or (b_idx == num_bins - 1 and p == hi)
        ]
        if not members:
            continue
        avg_conf = sum(p for p, _ in members) / float(len(members))
        avg_acc = sum(float(y) for _, y in members) / float(len(members))
        ece += (len(members) / float(n)) * abs(avg_acc - avg_conf)
    return ece


def compute_nll(logits: Sequence[float], labels: Sequence[int], temperature: float) -> float:
    """Compute mean binary negative log-likelihood at given temperature."""
    if not logits:
        return 0.0
    t = max(1e-4, float(temperature))
    total = 0.0
    for logit, label in zip(logits, labels):
        p = min(max(stable_sigmoid(float(logit) / t), 1e-12), 1.0 - 1e-12)
        if int(label) == 1:
            total -= math.log(p)
        else:
            total -= math.log(1.0 - p)
    return total / float(len(logits))


def compute_pr_auc_safe(probs: Sequence[float], labels: Sequence[int]) -> tuple[float | None, str]:
    """Compute step-wise PR-AUC with explicit empty-positive/all-negative guards."""
    n = len(labels)
    if n == 0:
        return None, "ERR_EMPTY_SAMPLE"
    pos_total = sum(1 for y in labels if int(y) == 1)
    if pos_total == 0:
        return None, "WARN_ZERO_POSITIVE"
    if pos_total == n:
        return 1.0, "WARN_ALL_POSITIVE"

    paired = sorted(zip(probs, labels), key=lambda item: item[0], reverse=True)
    tp = 0
    fp = 0
    prev_recall = 0.0
    pr_auc = 0.0
    for _, label in paired:
        if int(label) == 1:
            tp += 1
        else:
            fp += 1
        precision = tp / float(tp + fp)
        recall = tp / float(pos_total)
        pr_auc += precision * (recall - prev_recall)
        prev_recall = recall
    return pr_auc, "OK"


def fit_temperature_scaler(logits: Sequence[float], labels: Sequence[int]) -> CalibrationSummary:
    """Fit scalar temperature minimizing NLL and reducing ECE without empty-positive crashes."""
    n = len(logits)
    pos_count = sum(1 for y in labels if int(y) == 1)
    if n == 0:
        return CalibrationSummary(
            temperature=1.0,
            ece_before=0.0,
            ece_after=0.0,
            nll_before=0.0,
            nll_after=0.0,
            sample_count=0,
            positive_count=0,
            status_code="ERR_EMPTY_SAMPLE",
        )
    if pos_count == 0 or pos_count == n:
        raw_probs = [stable_sigmoid(z) for z in logits]
        raw_ece = compute_ece(raw_probs, labels)
        raw_nll = compute_nll(logits, labels, 1.0)
        return CalibrationSummary(
            temperature=1.0,
            ece_before=raw_ece,
            ece_after=raw_ece,
            nll_before=raw_nll,
            nll_after=raw_nll,
            sample_count=n,
            positive_count=pos_count,
            status_code="WARN_ZERO_POSITIVE" if pos_count == 0 else "WARN_ALL_POSITIVE",
        )

    best_t = 1.0
    best_nll = compute_nll(logits, labels, 1.0)
    for step in range(1, 160):
        t = 0.2 + step * 0.05
        nll = compute_nll(logits, labels, t)
        if nll < best_nll:
            best_nll = nll
            best_t = t

    # Fine golden-section polish around best_t
    lo = max(0.15, best_t - 0.1)
    hi = best_t + 0.1
    phi = (math.sqrt(5.0) - 1.0) / 2.0
    for _ in range(24):
        m1 = hi - phi * (hi - lo)
        m2 = lo + phi * (hi - lo)
        if compute_nll(logits, labels, m1) < compute_nll(logits, labels, m2):
            hi = m2
        else:
            lo = m1
    best_t = 0.5 * (lo + hi)
    raw_probs = [stable_sigmoid(z) for z in logits]
    cal_probs = [stable_sigmoid(z / best_t) for z in logits]
    ece_before = compute_ece(raw_probs, labels)
    ece_after = compute_ece(cal_probs, labels)
    nll_before = compute_nll(logits, labels, 1.0)
    nll_after = compute_nll(logits, labels, best_t)
    return CalibrationSummary(
        temperature=round(best_t, 6),
        ece_before=round(ece_before, 6),
        ece_after=round(ece_after, 6),
        nll_before=round(nll_before, 6),
        nll_after=round(nll_after, 6),
        sample_count=n,
        positive_count=pos_count,
        status_code="OK",
    )


def compute_psi_and_ks(
    reference_values: Sequence[float],
    serving_values: Sequence[float],
    feature_name: str,
    schema_hash: str,
    labels: Sequence[int] | None = None,
    scores: Sequence[float] | None = None,
    num_bins: int = 8,
    smoothing_eps: float = 1e-4,
    psi_warn: float = 0.1,
    psi_critical: float = 0.25,
) -> DistributionSummary:
    """Compute PSI and KS drift statistics safely on empty or zero-positive slices."""
    ref_clean = [float(v) for v in reference_values if math.isfinite(float(v))]
    srv_clean = [float(v) for v in serving_values if math.isfinite(float(v))]

    # zero-sample guard returns structured status instead of ZeroDivisionError.
    if not ref_clean or not srv_clean:
        return DistributionSummary(
            feature_name=feature_name,
            schema_hash=schema_hash,
            sample_count=len(serving_values),
            positive_count=0,
            psi=0.0,
            ks_stat=0.0,
            positive_rate=None,
            pr_auc=None,
            coverage_rate=0.0,
            status_code="ERR_EMPTY_SAMPLE",
            alert_level="CRITICAL",
        )

    sorted_ref = sorted(ref_clean)
    edges: list[float] = [sorted_ref[0] - 1e-9]
    for q_idx in range(1, num_bins):
        pos = int((q_idx / float(num_bins)) * (len(sorted_ref) - 1))
        edges.append(sorted_ref[pos])
    edges.append(sorted_ref[-1] + 1e-9)

    # Deduplicate non-strict edges when reference distribution is concentrated
    for idx in range(1, len(edges)):
        if edges[idx] <= edges[idx - 1]:
            edges[idx] = edges[idx - 1] + 1e-9

    def _hist_ratios(vals: list[float]) -> list[float]:
        counts = [0] * num_bins
        for val in vals:
            placed = False
            for b in range(num_bins):
                if edges[b] <= val < edges[b + 1]:
                    counts[b] += 1
                    placed = True
                    break
            if not placed:
                if val < edges[0]:
                    counts[0] += 1
                else:
                    counts[-1] += 1
        denom = float(len(vals)) + float(num_bins) * smoothing_eps
        return [(c + smoothing_eps) / denom for c in counts]

    ref_p = _hist_ratios(ref_clean)
    srv_p = _hist_ratios(srv_clean)
    psi = sum((s - r) * math.log(s / r) for s, r in zip(srv_p, ref_p))

    combined = sorted(set(ref_clean + srv_clean))
    ks_stat = 0.0
    n_ref = float(len(ref_clean))
    n_srv = float(len(srv_clean))
    for thresh in combined:
        cdf_ref = sum(1 for v in ref_clean if v <= thresh) / n_ref
        cdf_srv = sum(1 for v in srv_clean if v <= thresh) / n_srv
        ks_stat = max(ks_stat, abs(cdf_ref - cdf_srv))

    coverage_rate = len(srv_clean) / float(len(serving_values)) if serving_values else 0.0

    pos_count = 0
    pos_rate: float | None = None
    pr_auc: float | None = None
    status_code = "OK"
    if labels is not None:
        pos_count = sum(1 for y in labels if int(y) == 1)
        pos_rate = pos_count / float(len(labels)) if labels else None
        if pos_count == 0:
            # explicit zero-positive status code rather than silent 0/0 or fake high accuracy.
            status_code = "WARN_ZERO_POSITIVE"
        elif scores is not None and len(scores) == len(labels):
            pr_auc, pr_status = compute_pr_auc_safe(scores, labels)
            if pr_status != "OK":
                status_code = pr_status

    if psi >= psi_critical:
        alert_level = "CRITICAL"
    elif psi >= psi_warn or status_code == "WARN_ZERO_POSITIVE":
        alert_level = "WARN"
    else:
        alert_level = "NORMAL"

    return DistributionSummary(
        feature_name=feature_name,
        schema_hash=schema_hash,
        sample_count=len(serving_values),
        positive_count=pos_count,
        psi=round(psi, 6),
        ks_stat=round(ks_stat, 6),
        positive_rate=round(pos_rate, 6) if pos_rate is not None else None,
        pr_auc=round(pr_auc, 6) if pr_auc is not None else None,
        coverage_rate=round(coverage_rate, 6),
        status_code=status_code,
        alert_level=alert_level,
    )


def fit_ood_profile(feature_matrix: Sequence[Sequence[float]], eps: float = 1e-6) -> OODProfile:
    """Fit Welford per-column mean/std profile for diagonal Mahalanobis distance."""
    if not feature_matrix:
        return OODProfile(means=(), stds=(), sample_count=0)
    dims = len(feature_matrix[0])
    counts = [0] * dims
    means = [0.0] * dims
    m2s = [0.0] * dims
    for row in feature_matrix:
        for idx, raw in enumerate(row):
            val = float(raw)
            if not math.isfinite(val):
                continue
            counts[idx] += 1
            delta = val - means[idx]
            means[idx] += delta / float(counts[idx])
            m2s[idx] += delta * (val - means[idx])

    stds = [
        math.sqrt(max(0.0, m2s[idx] / float(max(1, counts[idx]))) + eps)
        for idx in range(dims)
    ]
    return OODProfile(
        means=tuple(means),
        stds=tuple(stds),
        sample_count=len(feature_matrix),
    )


def evaluate_ood_sample(
    sku_id: str,
    features: Sequence[float],
    raw_logit: float,
    profile: OODProfile,
    temperature: float,
    dist_threshold: float = 4.2,
    energy_threshold: float = -0.35,
) -> OODScoreResult:
    """Detect OOD inputs and suppress overconfident logits using Mahalanobis + Energy gates."""
    raw_conf = stable_sigmoid(raw_logit)
    cal_conf = stable_sigmoid(raw_logit / max(1e-4, temperature))
    energy = stable_binary_energy(raw_logit, temperature)

    if any(not math.isfinite(float(v)) for v in features) or not math.isfinite(raw_logit):
        return OODScoreResult(
            sku_id=sku_id,
            mahalanobis_diag_dist=math.inf,
            energy_score=energy,
            raw_confidence=round(raw_conf, 6),
            calibrated_confidence=0.5,
            is_ood=True,
            fallback_triggered=True,
            reason_code="OOD_NON_FINITE_INPUT",
        )

    if not profile.means or len(profile.means) != len(features):
        return OODScoreResult(
            sku_id=sku_id,
            mahalanobis_diag_dist=0.0,
            energy_score=round(energy, 6),
            raw_confidence=round(raw_conf, 6),
            calibrated_confidence=round(cal_conf, 6),
            is_ood=False,
            fallback_triggered=False,
            reason_code="NO_PROFILE_PASS",
        )

    sq_sum = 0.0
    for val, mu, sigma in zip(features, profile.means, profile.stds):
        z = (float(val) - mu) / max(1e-6, sigma)
        sq_sum += z * z
    diag_dist = math.sqrt(sq_sum)

    # reject high-confidence OOD samples before downstream recommendation ranking.
    if diag_dist > dist_threshold:
        return OODScoreResult(
            sku_id=sku_id,
            mahalanobis_diag_dist=round(diag_dist, 6),
            energy_score=round(energy, 6),
            raw_confidence=round(raw_conf, 6),
            calibrated_confidence=round(min(cal_conf, 0.5), 6),
            is_ood=True,
            fallback_triggered=True,
            reason_code="OOD_DISTANCE_REJECT",
        )
    if energy > energy_threshold and raw_conf > 0.9:
        return OODScoreResult(
            sku_id=sku_id,
            mahalanobis_diag_dist=round(diag_dist, 6),
            energy_score=round(energy, 6),
            raw_confidence=round(raw_conf, 6),
            calibrated_confidence=round(min(cal_conf, 0.5), 6),
            is_ood=True,
            fallback_triggered=True,
            reason_code="OOD_ENERGY_REJECT",
        )

    return OODScoreResult(
        sku_id=sku_id,
        mahalanobis_diag_dist=round(diag_dist, 6),
        energy_score=round(energy, 6),
        raw_confidence=round(raw_conf, 6),
        calibrated_confidence=round(cal_conf, 6),
        is_ood=False,
        fallback_triggered=False,
        reason_code="IN_DISTRIBUTION",
    )
