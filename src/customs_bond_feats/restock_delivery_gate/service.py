"""Delivery gating service: decide per-frame deliverability under a partially ready rollout.

Responsibilities
----------------
* Resolve, for a given batch ``as_of_ts``, exactly one serving schema version (the
  tariff contract) and pin it for the whole batch, so a batch never mixes tax calibers.
* For every frame, bind the tariff contract and the port baseline to the *same*
  ``schema_hash`` and reject delivery when the target version's baseline is missing,
  not effective at the frame's event instant, or belongs to a different schema.
* Extract only the deliverable frames out of a mixed batch and record them, so the
  rest can wait for the remaining ports without missing the cut-off for the ready ones.
* Persist a content-addressed snapshot per delivered frame, enabling deterministic replay
  after rollback + restart; on restart, new restock batches use the restored head version.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Sequence

from customs_bond_feats.bond_schema_registry.service import BondSchemaRegistryService
from customs_bond_feats.core.bond_sqlite import canonical_digest, utc_now_iso
from customs_bond_feats.duty_psi_monitor.service import DutyPSIMonitorService
from customs_bond_feats.port_baseline_fallback.contracts import FallbackQuery
from customs_bond_feats.port_baseline_fallback.service import PortBaselineFallbackService
from customs_bond_feats.restock_delivery_gate.delivery_gate import (
    baseline_caliber_ready,
    caliber_is_consistent,
    frame_terms_match,
)
from customs_bond_feats.restock_delivery_gate.contracts import (
    BLOCKED_BASELINE_MISSING,
    BLOCKED_FRAME_INCONSISTENT,
    BLOCKED_NO_SCHEMA,
    DELIVERED,
    DeliveryBatchResult,
    DeliveryDecision,
    DeliveryItem,
    DeliveryReplayResult,
)
from customs_bond_feats.restock_feature_packer.contracts import (
    PackedFeatureFrame,
    SkuPackInput,
    SkuTurnoverSequencePoint,
)
from customs_bond_feats.restock_feature_packer.service import (
    RestockFeaturePackerService,
    stamp_frame_digest,
)
from customs_bond_feats.tariff_bin_bridge.contracts import TariffBracket, TariffSample
from customs_bond_feats.tariff_bin_bridge.service import TariffBinBridgeService


@dataclass(frozen=True, slots=True)
class _ResolvedItem:
    """Internal, fully-resolved per-SKU state before the delivery verdict is taken."""

    item: DeliveryItem
    seq_points: tuple[SkuTurnoverSequencePoint, ...]
    aligned_dist: tuple[float, ...]
    normalized_duty_z: float
    oof_hours: float
    imputed_hours: float
    imputed_turnover: float
    blended_confidence: float
    fallback_tier: str
    is_ood: bool
    baseline_hash: str


def _to_brackets(record: Any) -> tuple[TariffBracket, ...]:
    return tuple(
        TariffBracket(
            bucket_id=b.bucket_id,
            label=b.label,
            lower_rate=b.lower_rate,
            upper_rate=b.upper_rate,
            quantile_low=b.quantile_low,
            quantile_high=b.quantile_high,
        )
        for b in record.buckets
    )


class RestockDeliveryGateService:
    """Gates and records restock feature frames under a single per-frame caliber."""

    def __init__(
        self,
        registry: BondSchemaRegistryService,
        bin_bridge: TariffBinBridgeService,
        port_fallback: PortBaselineFallbackService,
        packer: RestockFeaturePackerService,
        psi_monitor: DutyPSIMonitorService,
        journal: Any,
        config: dict[str, Any] | None = None,
    ) -> None:
        self._registry = registry
        self._bin_bridge = bin_bridge
        self._port_fallback = port_fallback
        self._packer = packer
        self._psi_monitor = psi_monitor
        self._journal = journal
        self._config = config or {}
        self._delivery_seq = 0
        self._delivered_pack_inputs: dict[str, SkuPackInput] = {}

    # ------------------------------------------------------------------ resolve
    def _serving_schema_for(self, event_ts: str) -> Any:
        return self._registry.serving_version_at(event_ts)

    def _baseline_records_for(self, schema_hash: str) -> list[Any]:
        return self._port_fallback.records_for_schema(schema_hash)

    def _oof_hours_for(self, port_code: str, category_code: str, fallback_hours: float) -> float:
        # the gate reuses the precomputed OOF cache when available; otherwise the port baseline
        # imputed hours are the safe (leak-free) prior. both are point-in-time values.
        cache = getattr(self, "_oof_by_port_cat", None)
        if cache is not None:
            key = (port_code, category_code)
            if key in cache:
                return cache[key]
        return fallback_hours

    def set_oof_lookup(self, oof_by_port_cat: dict[tuple[str, str], float] | None) -> None:
        """Inject leak-free OOF clearance hours computed from train-split events."""
        self._oof_by_port_cat = oof_by_port_cat

    # ------------------------------------------------------------------ assess
    def _resolve_item(
        self,
        item: DeliveryItem,
        schema_record: Any,
        source_brackets: tuple[TariffBracket, ...],
        target_brackets: tuple[TariffBracket, ...],
        caliber_ts: str,
    ) -> _ResolvedItem:
        seq_points = tuple(
            SkuTurnoverSequencePoint(
                ts=str(pt["ts"]),
                daily_units_sold=float(pt["daily_units_sold"]),
                on_hand_qty=int(pt["on_hand_qty"]),
                in_transit_qty=int(pt.get("in_transit_qty", 0)),
                valid=bool(pt.get("valid", True)),
            )
            for pt in item.sequence
        )
        avg_sales = (
            sum(p.daily_units_sold for p in seq_points) / float(len(seq_points)) if seq_points else 0.0
        )

        aligned = self._bin_bridge.align_sample(
            sample=TariffSample(
                sku_id=item.sku_id,
                hs_code=item.hs_code,
                duty_rate=item.duty_rate,
                declared_value_cny=item.declared_value_cny,
                source_version=item.source_version,
                schema_hash=schema_record.schema_hash,
            ),
            source_brackets=source_brackets,
            target_brackets=target_brackets,
            target_version=schema_record.schema_version,
        )

        obs_hours = item.observed_clearance_hours if item.observed_clearance_hours is not None else 10.0
        ood = self._psi_monitor.score_ood(
            sku_id=item.sku_id,
            features=[item.duty_rate, item.declared_value_cny, obs_hours, avg_sales],
            raw_logit=item.raw_logit,
        )

        # The frame models a restock decision *as of* the delivery instant: the port
        # baseline that governs it is the one live in the ledger at caliber_ts (not the
        # historical demand sequence timestamps).
        fb = self._port_fallback.impute(
            FallbackQuery(
                sku_id=item.sku_id,
                port_code=item.port_code,
                category_code=item.category_code,
                event_ts=caliber_ts,
                schema_hash=schema_record.schema_hash,
                observed_clearance_hours=item.observed_clearance_hours,
                observed_turnover_rate=item.observed_turnover_rate,
                observed_duty_rate=item.duty_rate,
                observed_observations=item.observed_observations,
                is_ood=ood.is_ood,
            )
        )

        return _ResolvedItem(
            item=item,
            seq_points=seq_points,
            aligned_dist=aligned.target_distribution,
            normalized_duty_z=aligned.normalized_duty_z,
            oof_hours=self._oof_hours_for(item.port_code, item.category_code, fb.imputed_clearance_hours),
            imputed_hours=fb.imputed_clearance_hours,
            imputed_turnover=fb.imputed_turnover_rate,
            blended_confidence=fb.blended_confidence,
            fallback_tier=fb.fallback_tier,
            is_ood=ood.is_ood,
            baseline_hash=schema_record.schema_hash,
        )

    def _build_pack_input(self, resolved: _ResolvedItem, schema_record: Any) -> SkuPackInput:
        return SkuPackInput(
            sku_id=resolved.item.sku_id,
            seller_id=resolved.item.seller_id,
            port_code=resolved.item.port_code,
            category_code=resolved.item.category_code,
            hs_code=resolved.item.hs_code,
            schema_hash=schema_record.schema_hash,
            sequence=resolved.seq_points,
            aligned_tariff_dist=resolved.aligned_dist,
            oof_clearance_hours=resolved.oof_hours,
            normalized_duty_z=resolved.normalized_duty_z,
            imputed_clearance_hours=resolved.imputed_hours,
            imputed_turnover_rate=resolved.imputed_turnover,
            blended_confidence=resolved.blended_confidence,
            fallback_tier=resolved.fallback_tier,
            is_ood=resolved.is_ood,
        )

    # ------------------------------------------------------------------ deliver
    def deliver_batch(
        self,
        items: Sequence[DeliveryItem],
        as_of_ts: str,
        batch_id: str | None = None,
        persist: bool = True,
    ) -> DeliveryBatchResult:
        """Decide which frames in one batch may ship now under a single shared caliber."""
        schema_record = self._serving_schema_for(as_of_ts)
        resolved_batch_id = batch_id or self._make_batch_id(as_of_ts, items)

        if schema_record is None:
            decisions = tuple(
                DeliveryDecision(
                    sku_id=it.sku_id,
                    batch_id=resolved_batch_id,
                    deliverable=False,
                    status_code=BLOCKED_NO_SCHEMA,
                    schema_version="",
                    schema_hash="",
                    baseline_schema_hash="",
                    tariff_source_version=it.source_version,
                    frame_digest="",
                    fallback_tier="",
                    reason_codes=(BLOCKED_NO_SCHEMA,),
                )
                for it in items
            )
            result = DeliveryBatchResult(
                batch_id=resolved_batch_id,
                as_of_ts=as_of_ts,
                schema_version="",
                schema_hash="",
                total_items=len(items),
                delivered_count=0,
                blocked_count=len(items),
                decisions=decisions,
                batch_digest=canonical_digest([BLOCKED_NO_SCHEMA])[:16],
            )
            if persist:
                self._persist_batch(result)
            return result

        target_brackets = _to_brackets(schema_record)
        versions_by_name = {rec.schema_version: _to_brackets(rec) for rec in self._registry.list_versions()}
        baselines = self._baseline_records_for(schema_record.schema_hash)

        resolved_items = [
            self._resolve_item(
                it,
                schema_record,
                versions_by_name.get(it.source_version, target_brackets),
                target_brackets,
                as_of_ts,
            )
            for it in items
        ]

        decisions: list[DeliveryDecision] = []
        deliverable_inputs: list[SkuPackInput] = []
        for resolved in resolved_items:
            ready, baseline_reason = baseline_caliber_ready(
                baselines=baselines,
                schema_hash=schema_record.schema_hash,
                port_code=resolved.item.port_code,
                category_code=resolved.item.category_code,
                event_ts=as_of_ts,
            )
            pack_input = self._build_pack_input(resolved, schema_record)

            if not ready:
                # frame may be assembled for inspection, but it never becomes deliverable.
                frame = self._packer.pack_single(pack_input)
                decisions.append(
                    DeliveryDecision(
                        sku_id=resolved.item.sku_id,
                        batch_id=resolved_batch_id,
                        deliverable=False,
                        status_code=BLOCKED_BASELINE_MISSING,
                        schema_version=schema_record.schema_version,
                        schema_hash=schema_record.schema_hash,
                        baseline_schema_hash=resolved.baseline_hash,
                        tariff_source_version=resolved.item.source_version,
                        frame_digest=frame.frame_digest,
                        fallback_tier=resolved.fallback_tier,
                        reason_codes=(baseline_reason, BLOCKED_BASELINE_MISSING),
                    )
                )
                continue

            deliverable_inputs.append(pack_input)

        # Pack the deliverable subset once, as one batch, to preserve batch invariance.
        if deliverable_inputs:
            packed = self._packer.pack_batch(deliverable_inputs)
            frames_by_sku = {f.sku_id: f for f in packed.frames}
        else:
            frames_by_sku = {}

        # Remember the exact delivered pack inputs so replay is lossless.
        self._delivered_pack_inputs = {item.sku_id: item for item in deliverable_inputs}

        # Re-walk in input order so output ordering is stable and reproducible.
        for resolved in resolved_items:
            ready, baseline_reason = baseline_caliber_ready(
                baselines=baselines,
                schema_hash=schema_record.schema_hash,
                port_code=resolved.item.port_code,
                category_code=resolved.item.category_code,
                event_ts=as_of_ts,
            )
            if not ready:
                continue
            frame = frames_by_sku[resolved.item.sku_id]
            consistent = caliber_is_consistent(
                tariff_schema_hash=schema_record.schema_hash,
                baseline_schema_hash=resolved.baseline_hash,
                decision_schema_hash=frame.schema_hash,
            )
            # Belt-and-suspenders: the frame's stamped terms must exactly match the
            # tariff + baseline calibers resolved for it. A concurrent old/new batch can
            # never smuggle a mismatched tariff hash or baseline hash into one frame.
            terms_match = frame_terms_match(
                record_terms={
                    "schema_hash": schema_record.schema_hash,
                    "baseline_schema_hash": resolved.baseline_hash,
                    "frame_schema_hash": frame.schema_hash,
                },
                frame_terms={
                    "schema_hash": frame.schema_hash,
                    "baseline_schema_hash": resolved.baseline_hash,
                    "frame_schema_hash": frame.schema_hash,
                },
            ) and consistent
            reason_codes = (
                ("DELIVERABLE_CALIBER_CONSISTENT", baseline_reason)
                if terms_match
                else (BLOCKED_FRAME_INCONSISTENT,)
            )
            decisions.append(
                DeliveryDecision(
                    sku_id=resolved.item.sku_id,
                    batch_id=resolved_batch_id,
                    deliverable=terms_match,
                    status_code=DELIVERED if terms_match else BLOCKED_FRAME_INCONSISTENT,
                    schema_version=schema_record.schema_version,
                    schema_hash=schema_record.schema_hash,
                    baseline_schema_hash=resolved.baseline_hash,
                    tariff_source_version=resolved.item.source_version,
                    frame_digest=frame.frame_digest,
                    fallback_tier=frame.fallback_tier,
                    reason_codes=reason_codes,
                    frame=frame if terms_match else None,
                )
            )

        decisions = self._stable_order(decisions, [it.sku_id for it in items])
        delivered_count = sum(1 for d in decisions if d.deliverable)
        batch_digest = canonical_digest(
            [(d.sku_id, d.status_code, d.frame_digest) for d in decisions]
        )[:16]
        result = DeliveryBatchResult(
            batch_id=resolved_batch_id,
            as_of_ts=as_of_ts,
            schema_version=schema_record.schema_version,
            schema_hash=schema_record.schema_hash,
            total_items=len(decisions),
            delivered_count=delivered_count,
            blocked_count=len(decisions) - delivered_count,
            decisions=tuple(decisions),
            batch_digest=batch_digest,
        )
        if persist:
            self._persist_batch(result)
        return result

    @staticmethod
    def _stable_order(decisions: list[DeliveryDecision], sku_order: list[str]) -> list[DeliveryDecision]:
        position = {sku: idx for idx, sku in enumerate(sku_order)}
        return sorted(decisions, key=lambda d: position.get(d.sku_id, len(position)))

    def _make_batch_id(self, as_of_ts: str, items: Sequence[DeliveryItem]) -> str:
        self._delivery_seq += 1
        seed = [as_of_ts, [it.sku_id for it in items], utc_now_iso(), os.getpid(), self._delivery_seq]
        return f"BATCH-{canonical_digest(seed)[:12]}"

    def _persist_batch(self, result: DeliveryBatchResult) -> None:
        delivery_rows: list[dict[str, Any]] = []
        for decision in result.decisions:
            delivery_rows.append(decision.to_dict(include_frame=False))
            if decision.deliverable and decision.frame is not None:
                frame: PackedFeatureFrame = decision.frame
                pack_input = self._delivered_pack_inputs.get(decision.sku_id)
                if pack_input is None:
                    continue
                self._journal.record_delivered_frame(
                    delivery_id=f"{result.batch_id}:{decision.sku_id}",
                    batch_id=result.batch_id,
                    sku_id=decision.sku_id,
                    schema_version=decision.schema_version,
                    schema_hash=decision.schema_hash,
                    baseline_schema_hash=decision.baseline_schema_hash,
                    tariff_source_version=decision.tariff_source_version,
                    input_digest=self._frame_input_digest(frame),
                    frame_digest=decision.frame_digest,
                    status_code=decision.status_code,
                    input_payload=self._pack_input_payload(pack_input),
                )
        self._journal.record_delivery_batch(
            batch_id=result.batch_id,
            schema_version=result.schema_version,
            schema_hash=result.schema_hash,
            as_of_ts=result.as_of_ts,
            total_items=result.total_items,
            delivered_count=result.delivered_count,
            blocked_count=result.blocked_count,
            batch_digest=result.batch_digest,
            decisions=delivery_rows,
        )

    @staticmethod
    def _pack_input_payload(item: SkuPackInput) -> dict[str, Any]:
        """Serialize the exact pack input so a delivered frame is replayable without loss."""
        return {
            "sku_id": item.sku_id,
            "seller_id": item.seller_id,
            "port_code": item.port_code,
            "category_code": item.category_code,
            "hs_code": item.hs_code,
            "schema_hash": item.schema_hash,
            "sequence": [
                {
                    "ts": p.ts,
                    "daily_units_sold": p.daily_units_sold,
                    "on_hand_qty": p.on_hand_qty,
                    "in_transit_qty": p.in_transit_qty,
                    "valid": p.valid,
                }
                for p in item.sequence
            ],
            "aligned_tariff_dist": list(item.aligned_tariff_dist),
            "oof_clearance_hours": item.oof_clearance_hours,
            "normalized_duty_z": item.normalized_duty_z,
            "imputed_clearance_hours": item.imputed_clearance_hours,
            "imputed_turnover_rate": item.imputed_turnover_rate,
            "blended_confidence": item.blended_confidence,
            "fallback_tier": item.fallback_tier,
            "is_ood": item.is_ood,
        }

    @staticmethod
    def _pack_input_from_payload(payload: dict[str, Any]) -> SkuPackInput:
        return SkuPackInput(
            sku_id=str(payload["sku_id"]),
            seller_id=str(payload["seller_id"]),
            port_code=str(payload["port_code"]),
            category_code=str(payload["category_code"]),
            hs_code=str(payload["hs_code"]),
            schema_hash=str(payload["schema_hash"]),
            sequence=tuple(
                SkuTurnoverSequencePoint(
                    ts=str(p["ts"]),
                    daily_units_sold=float(p["daily_units_sold"]),
                    on_hand_qty=int(p["on_hand_qty"]),
                    in_transit_qty=int(p["in_transit_qty"]),
                    valid=bool(p["valid"]),
                )
                for p in payload["sequence"]
            ),
            aligned_tariff_dist=tuple(float(v) for v in payload["aligned_tariff_dist"]),
            oof_clearance_hours=float(payload["oof_clearance_hours"]),
            normalized_duty_z=float(payload["normalized_duty_z"]),
            imputed_clearance_hours=float(payload["imputed_clearance_hours"]),
            imputed_turnover_rate=float(payload["imputed_turnover_rate"]),
            blended_confidence=float(payload["blended_confidence"]),
            fallback_tier=str(payload["fallback_tier"]),
            is_ood=bool(payload["is_ood"]),
        )

    @staticmethod
    def _frame_input_digest(frame: PackedFeatureFrame) -> str:
        return canonical_digest(frame.digest_payload())[:16]

    # ------------------------------------------------------------------ replay
    def reproduce_delivered_frame(
        self,
        delivery_id: str,
        as_of_ts: str | None = None,
    ) -> DeliveryReplayResult:
        """Rebuild a delivered frame from its snapshot and verify it is bit-reproducible.

        Reproduction ignores the current serving head for *this* frame: it replays under
        the frame's recorded ``schema_hash``, so rolling the registry back and restarting
        cannot corrupt already-delivered frames. New restock batches, by contrast, resolve
        their schema from the (restored) serving head in :meth:`deliver_batch`.
        """
        record = self._journal.get_delivered_frame(delivery_id)
        if record is None:
            raise KeyError(f"Unknown delivery_id: {delivery_id}")

        payload = json.loads(record.input_json)
        pack_input = self._pack_input_from_payload(payload)
        rebuilt_frame = stamp_frame_digest(
            self._packer.pack_single(pack_input, pad_to_len=len(pack_input.sequence))
        )
        reproduced_digest = rebuilt_frame.frame_digest
        reproducible = reproduced_digest == record.frame_digest
        return DeliveryReplayResult(
            delivery_id=delivery_id,
            sku_id=record.sku_id,
            batch_id=record.batch_id,
            schema_version=record.schema_version,
            schema_hash=record.schema_hash,
            expected_frame_digest=record.frame_digest,
            reproduced_frame_digest=reproduced_digest,
            reproducible=reproducible,
            status_code="REPRODUCIBLE" if reproducible else "ERR_FRAME_NOT_REPRODUCIBLE",
        )

