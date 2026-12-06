"""Public service facade for Out-of-Fold point-in-time clearance feature encoding."""

from __future__ import annotations

from typing import Any, Sequence

from customs_bond_feats.clearance_oof_shield.contracts import (
    ClearanceEvent,
    LeakageAuditReport,
    OOFFeatureRow,
)
from customs_bond_feats.clearance_oof_shield.leakage_guard import encode_oof_clearance_events


class ClearanceOOFShieldService:
    """Encodes historical clearance SLA features without future or cross-split leakage."""

    def __init__(
        self,
        prior_weight: float = 5.0,
        default_clearance_hours: float = 12.0,
        default_inspect_rate: float = 0.08,
    ) -> None:
        self._prior_weight = float(prior_weight)
        self._default_clearance_hours = float(default_clearance_hours)
        self._default_inspect_rate = float(default_inspect_rate)

    @staticmethod
    def events_from_dicts(raw_events: Sequence[dict[str, Any]]) -> list[ClearanceEvent]:
        """Parse raw clearance event dicts into typed ClearanceEvent contracts."""
        return [
            ClearanceEvent(
                event_id=str(item["event_id"]),
                seller_id=str(item["seller_id"]),
                port_code=str(item["port_code"]),
                category_code=str(item["category_code"]),
                declare_ts=str(item["declare_ts"]),
                release_ts=str(item["release_ts"]) if item.get("release_ts") else None,
                clearance_hours=(
                    float(item["clearance_hours"]) if item.get("clearance_hours") is not None else None
                ),
                inspected=bool(item.get("inspected", False)),
                fold_id=int(item.get("fold_id", 0)),
                split=str(item.get("split", "train")),
            )
            for item in raw_events
        ]

    def encode_events(
        self,
        events: Sequence[ClearanceEvent],
    ) -> tuple[list[OOFFeatureRow], LeakageAuditReport]:
        """Encode clearance events with strict point-in-time and Out-of-Fold guards."""
        return encode_oof_clearance_events(
            events=events,
            prior_weight=self._prior_weight,
            default_clearance_hours=self._default_clearance_hours,
            default_inspect_rate=self._default_inspect_rate,
        )

    def summarize_port_category_oof(
        self,
        events: Sequence[ClearanceEvent],
        split_filter: str | None = None,
    ) -> dict[tuple[str, str], float]:
        """Aggregate leak-free OOF clearance hours by (port_code, category_code)."""
        rows, _ = self.encode_events(events)
        grouped: dict[tuple[str, str], list[float]] = {}
        for row in rows:
            if split_filter is not None and row.split != split_filter:
                continue
            key = (row.port_code, row.category_code)
            grouped.setdefault(key, []).append(row.oof_port_cat_mean_hours)
        return {
            key: round(sum(vals) / float(len(vals)), 8)
            for key, vals in grouped.items()
            if vals
        }
