"""Point-in-time and Out-of-Fold isolation rules preventing future clearance leakage."""

from __future__ import annotations

from datetime import datetime
from typing import Sequence

from customs_bond_feats.clearance_oof_shield.contracts import (
    ClearanceEvent,
    LeakageAuditReport,
    OOFFeatureRow,
)
from customs_bond_feats.core.bond_sqlite import parse_utc_timestamp


def _is_eligible_history(
    target: ClearanceEvent,
    target_declare_dt: datetime,
    candidate: ClearanceEvent,
    cand_release_dt: datetime | None,
) -> tuple[bool, str]:
    """Check whether candidate is strictly known before target declaration and outside target fold."""
    if candidate.event_id == target.event_id:
        return False, "same_event"
    if candidate.split != "train":
        return False, "non_train"
    if cand_release_dt is None or candidate.clearance_hours is None:
        return False, "unreleased"
    # release timestamp must strictly precede target declaration timestamp.
    if cand_release_dt >= target_declare_dt:
        return False, "future_release"
    if target.split == "train" and candidate.fold_id == target.fold_id:
        return False, "same_fold"
    return True, "eligible"


def encode_oof_clearance_events(
    events: Sequence[ClearanceEvent],
    prior_weight: float = 5.0,
    default_clearance_hours: float = 12.0,
    default_inspect_rate: float = 0.08,
) -> tuple[list[OOFFeatureRow], LeakageAuditReport]:
    """Compute strict point-in-time OOF port-category SLA and seller inspection features."""
    parsed_events: list[tuple[ClearanceEvent, datetime, datetime | None]] = []
    for evt in events:
        declare_dt = parse_utc_timestamp(evt.declare_ts)
        release_dt = parse_utc_timestamp(evt.release_ts) if evt.release_ts else None
        parsed_events.append((evt, declare_dt, release_dt))

    rows: list[OOFFeatureRow] = []
    total_valid_links = 0
    total_blocked_future = 0
    total_blocked_fold = 0
    total_blocked_non_train = 0
    violations: list[str] = []

    for target, target_declare_dt, _ in parsed_events:
        eligible_all: list[ClearanceEvent] = []
        blocked_future = 0
        blocked_fold = 0
        blocked_non_train = 0

        for cand, _, cand_release_dt in parsed_events:
            ok, reason = _is_eligible_history(target, target_declare_dt, cand, cand_release_dt)
            if ok:
                eligible_all.append(cand)
                if cand_release_dt is not None and cand_release_dt >= target_declare_dt:
                    violations.append(f"{target.event_id}<-{cand.event_id}:future_leak")
            elif reason == "future_release":
                blocked_future += 1
            elif reason == "same_fold":
                blocked_fold += 1
            elif reason == "non_train":
                blocked_non_train += 1

        if eligible_all:
            global_hours_prior = sum(
                float(c.clearance_hours) for c in eligible_all if c.clearance_hours is not None
            ) / float(len(eligible_all))
            global_inspect_prior = sum(1.0 if c.inspected else 0.0 for c in eligible_all) / float(
                len(eligible_all)
            )
        else:
            global_hours_prior = default_clearance_hours
            global_inspect_prior = default_inspect_rate

        port_cat_matches = [
            c
            for c in eligible_all
            if c.port_code == target.port_code and c.category_code == target.category_code
        ]
        seller_matches = [c for c in eligible_all if c.seller_id == target.seller_id]

        if port_cat_matches:
            sum_hours = sum(
                float(c.clearance_hours) for c in port_cat_matches if c.clearance_hours is not None
            )
            oof_hours = (sum_hours + prior_weight * global_hours_prior) / (
                float(len(port_cat_matches)) + prior_weight
            )
            fallback_used = False
            reason_code = "OOF_PORT_CAT_ENCODED"
        else:
            oof_hours = global_hours_prior
            fallback_used = True
            reason_code = "OOF_GLOBAL_PRIOR_FALLBACK" if eligible_all else "OOF_COLD_START_DEFAULT"

        if seller_matches:
            sum_inspect = sum(1.0 if c.inspected else 0.0 for c in seller_matches)
            oof_inspect = (sum_inspect + prior_weight * global_inspect_prior) / (
                float(len(seller_matches)) + prior_weight
            )
        else:
            oof_inspect = global_inspect_prior

        total_valid_links += len(eligible_all)
        total_blocked_future += blocked_future
        total_blocked_fold += blocked_fold
        total_blocked_non_train += blocked_non_train

        rows.append(
            OOFFeatureRow(
                event_id=target.event_id,
                seller_id=target.seller_id,
                port_code=target.port_code,
                category_code=target.category_code,
                split=target.split,
                fold_id=target.fold_id,
                oof_port_cat_mean_hours=round(oof_hours, 8),
                oof_seller_inspect_rate=round(oof_inspect, 8),
                history_count=len(port_cat_matches),
                seller_history_count=len(seller_matches),
                blocked_future_releases=blocked_future,
                blocked_same_fold=blocked_fold,
                blocked_non_train=blocked_non_train,
                fallback_used=fallback_used,
                reason_code=reason_code,
            )
        )

    report = LeakageAuditReport(
        total_events=len(events),
        encoded_rows=len(rows),
        valid_history_links=total_valid_links,
        blocked_future_releases=total_blocked_future,
        blocked_same_fold=total_blocked_fold,
        blocked_non_train=total_blocked_non_train,
        invariant_passed=(len(violations) == 0),
        violations=tuple(violations),
    )
    return rows, report
