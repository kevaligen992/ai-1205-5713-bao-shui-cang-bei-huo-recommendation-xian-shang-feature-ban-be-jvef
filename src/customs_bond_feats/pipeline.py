"""End-to-end customs bonded restock feature orchestration pipeline."""

from __future__ import annotations

import os
from dataclasses import asdict
from pathlib import Path
from typing import Any, Sequence

from customs_bond_feats.bond_feat_journal import BondFeatJournalService
from customs_bond_feats.bond_schema_registry import (
    BondSchemaRegistryService,
    SchemaRollbackRequest,
    SchemaUpgradeReceipt,
    SchemaUpgradeRequest,
    SchemaVersionRecord,
    TariffBucketSpec,
)
from customs_bond_feats.clearance_oof_shield import ClearanceOOFShieldService
from customs_bond_feats.core.bond_sqlite import (
    BondSQLiteStore,
    canonical_digest,
    load_json_file,
    utc_now_iso,
)
from customs_bond_feats.duty_psi_monitor import DutyPSIMonitorService
from customs_bond_feats.port_baseline_fallback import (
    FallbackQuery,
    PortBaselineFallbackService,
)
from customs_bond_feats.restock_feature_packer import (
    RestockFeaturePackerService,
    SkuPackInput,
    SkuTurnoverSequencePoint,
)
from customs_bond_feats.restock_delivery_gate import (
    DeliveryItem,
    RestockDeliveryGateService,
)
from customs_bond_feats.tariff_bin_bridge import (
    TariffBinBridgeService,
    TariffBracket,
    TariffSample,
)


def _find_project_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "configs" / "customs_feature_config.json").exists():
            return parent
    return Path.cwd()


def _to_tariff_brackets(record: SchemaVersionRecord) -> tuple[TariffBracket, ...]:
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


class CustomsFeaturePipeline:
    """Coordinates schema registry, bin bridge, OOF guard, PSI/OOD, fallback, packer, and journal."""

    def __init__(
        self,
        config_path: Path | str | None = None,
        sample_dir: Path | str | None = None,
        db_path: Path | str | None = None,
        state_dir: Path | str | None = None,
    ) -> None:
        root = _find_project_root()
        resolved_cfg = Path(
            config_path or os.environ.get("CUSTOMS_BOND_CONFIG") or root / "configs" / "customs_feature_config.json"
        )
        self.sample_dir = Path(
            sample_dir or os.environ.get("CUSTOMS_BOND_SAMPLE_DIR") or root / "sample_data"
        )
        self.config: dict[str, Any] = load_json_file(resolved_cfg)

        db_file = db_path or self.config.get("state_db_filename", "customs_bond_state.db")
        self.store = BondSQLiteStore(db_path=db_file, state_dir=state_dir)

        eps = float(self.config.get("normalization_eps", 1e-8))
        self.registry = BondSchemaRegistryService(store=self.store)
        self.bin_bridge = TariffBinBridgeService(normalization_eps=eps)
        self.oof_shield = ClearanceOOFShieldService(
            prior_weight=float(self.config.get("oof_prior_weight", 5.0))
        )
        self.psi_monitor = DutyPSIMonitorService(
            psi_warn=float(self.config.get("psi_warn_threshold", 0.1)),
            psi_critical=float(self.config.get("psi_critical_threshold", 0.25)),
            dist_threshold=float(self.config.get("ood_diag_mahalanobis_threshold", 4.2)),
            energy_threshold=float(self.config.get("ood_energy_threshold", -0.35)),
        )
        self.port_fallback = PortBaselineFallbackService(
            shrinkage_k=float(self.config.get("port_shrinkage_k", 4.0)),
            min_direct_observations=int(self.config.get("min_direct_observations", 3)),
        )
        self.packer = RestockFeaturePackerService(normalization_eps=eps)
        self.journal = BondFeatJournalService(
            store=self.store,
            manifest_filename=str(self.config.get("manifest_export_filename", "latest_manifest.json")),
        )
        self.delivery_gate = RestockDeliveryGateService(
            registry=self.registry,
            bin_bridge=self.bin_bridge,
            port_fallback=self.port_fallback,
            packer=self.packer,
            psi_monitor=self.psi_monitor,
            journal=self.journal,
            config=self.config,
        )
        self._oof_by_port_cat: dict[tuple[str, str], float] | None = None

        self._wire_invalidation_hooks()
        self._bootstrap_datasets()

    def _wire_invalidation_hooks(self) -> None:
        self.registry.register_invalidation_hook(
            "tariff_bin_bridge",
            lambda new_hash, _ver, reason: self.bin_bridge.invalidate_cache(new_hash, reason),
        )
        self.registry.register_invalidation_hook(
            "port_baseline_fallback",
            lambda new_hash, new_ver, reason: self._propagate_port_schema(new_hash, new_ver, reason),
        )
        self.registry.register_invalidation_hook(
            "restock_feature_packer",
            lambda new_hash, _ver, reason: self.packer.invalidate_cache(new_hash, reason),
        )

    def _propagate_port_schema(self, new_hash: str, new_version: str, reason: str) -> str:
        # Prefer the declared, possibly-partial baseline set for the promoted version.
        # Only clone the previous baselines when the version ships no set AND the target
        # hash has no records yet (a rollback to an existing version must not overwrite it).
        if self.port_fallback.records_for_schema(new_hash):
            self.port_fallback.invalidate_cache(new_hash, reason=reason)
            return f"port_baseline_fallback:{reason}"

        declared = getattr(self, "_baselines_by_version", {}).get(new_version)
        if declared is not None:
            self.port_fallback.load_baselines(declared["baselines"], schema_hash=new_hash)
            self.port_fallback.invalidate_cache(new_hash, reason=reason)
        else:
            active = self.registry.get_active_schema()
            self.port_fallback.rebind_schema_hash(
                new_hash,
                new_effective_end=active.effective_window.end_ts,
            )
        return f"port_baseline_fallback:{reason}"

    def _bootstrap_datasets(self) -> None:
        schemas_data = load_json_file(self.sample_dir / "tariff_schema_versions.json")
        self.registry.bootstrap_from_dicts(schemas_data["versions"])

        self._baselines_data = load_json_file(self.sample_dir / "port_clearance_baselines.json")
        self._baselines_by_version = {
            str(item["schema_version"]): item
            for item in self._baselines_data.get("version_baselines", [])
        }
        active = self.registry.get_active_schema()
        self.port_fallback.load_baselines(self._baselines_data["baselines"], schema_hash=active.schema_hash)

        # Re-hydrate declared per-version baselines for every registered (possibly
        # pre-registered) version so a restart preserves the rollout state.
        for record in self.registry.list_versions():
            if record.schema_version == active.schema_version:
                continue
            declared = self._baselines_by_version.get(record.schema_version)
            if declared is not None:
                self.port_fallback.load_baselines(declared["baselines"], schema_hash=record.schema_hash)

        stream_data = load_json_file(self.sample_dir / "bonded_turnover_stream.json")
        self.bin_bridge.fit_duty_stats(stream_data["reference_duty_rates"], eps=active.normalization_eps)
        cal_pairs = stream_data["calibration_pairs"]
        self.psi_monitor.calibrate_temperature(
            logits=[float(p["logit"]) for p in cal_pairs],
            labels=[int(p["label"]) for p in cal_pairs],
        )
        in_dist_matrix = self._build_in_dist_profile_matrix(stream_data["sku_stream"])
        self.psi_monitor.fit_in_distribution_profile(in_dist_matrix)

    @staticmethod
    def _build_in_dist_profile_matrix(skus: Sequence[dict[str, Any]]) -> list[list[float]]:
        matrix: list[list[float]] = []
        for sku in skus:
            if "OOD" in str(sku["sku_id"]):
                continue
            seq = sku.get("sequence", [])
            avg_sales = sum(float(pt["daily_units_sold"]) for pt in seq) / float(max(1, len(seq)))
            obs_clr = sku.get("observed_clearance_hours")
            clr = float(obs_clr) if obs_clr is not None else 10.0
            matrix.append(
                [
                    float(sku["duty_rate"]),
                    float(sku["declared_value_cny"]),
                    clr,
                    avg_sales,
                ]
            )
        return matrix

    def upgrade_schema_and_propagate(self, request: SchemaUpgradeRequest) -> SchemaUpgradeReceipt:
        """Upgrade schema version and log cross-module cache invalidation to journal."""
        receipt = self.registry.upgrade_schema(request)
        if receipt.upgraded:
            self.journal.append_event(
                event_id=f"UPG-{receipt.new_state_version}-{receipt.new_hash[:8]}",
                event_type="SCHEMA_UPGRADE_PROPAGATION",
                schema_version=receipt.new_version,
                schema_hash=receipt.new_hash,
                module_name="bond_schema_registry",
                detail=(
                    f"Upgraded {receipt.previous_version}->{receipt.new_version}; "
                    f"invalidated={','.join(receipt.invalidated_modules)}"
                ),
                payload=receipt.to_dict(),
                status="COMMITTED",
            )
        else:
            self.journal.append_event(
                event_id=f"REJ-{request.target_version}-{receipt.error_code}-{canonical_digest(request.effective_start)[:6]}",
                event_type="SCHEMA_UPGRADE_REJECTED",
                schema_version=receipt.new_version,
                schema_hash=receipt.new_hash,
                module_name="bond_schema_registry",
                detail=receipt.message,
                payload=receipt.to_dict(),
                status=receipt.error_code,
            )
        return receipt

    def pre_register_schema(self, request: SchemaUpgradeRequest) -> Any:
        """Pre-register a future tax-rule version so in-flight cargo keeps the old baseline."""
        receipt = self.registry.pre_register_schema(request)
        # Stage whatever baselines the new version has prepared so far (may be partial).
        # Missing ports intentionally yield no records -> their frames defer until ready.
        declared = getattr(self, "_baselines_by_version", {}).get(request.target_version)
        if receipt.committed and declared is not None:
            self.port_fallback.load_baselines(declared["baselines"], schema_hash=receipt.new_hash)
            self._baselines_by_version[request.target_version] = {
                **declared,
                "schema_hash": receipt.new_hash,
            }
        self.journal.append_event(
            event_id=f"PRE-{request.target_version}-{receipt.new_hash[:8]}",
            event_type="SCHEMA_PRE_REGISTERED",
            schema_version=request.target_version,
            schema_hash=receipt.new_hash,
            module_name="bond_schema_registry",
            detail=(
                f"Pre-registered {request.target_version} effective "
                f"[{request.effective_start}, {request.effective_end}); head unchanged"
            ),
            payload=receipt.to_dict(),
            status=receipt.error_code,
        )
        return receipt

    def rollback_schema(self, target_version: str, expected_state_version: int) -> Any:
        """Roll the serving head back; already-delivered frames remain reproducible."""
        receipt = self.registry.rollback_schema(
            SchemaRollbackRequest(
                target_version=target_version,
                expected_state_version=expected_state_version,
            )
        )
        self.journal.append_event(
            event_id=f"RBK-{receipt.new_version}-{receipt.state_version}",
            event_type="SCHEMA_ROLLBACK",
            schema_version=receipt.new_version,
            schema_hash=receipt.new_hash,
            module_name="bond_schema_registry",
            detail=(
                f"Rolled back {receipt.previous_version}->{receipt.new_version}; "
                f"invalidated={','.join(receipt.invalidated_modules)}"
            ),
            payload=receipt.to_dict(),
            status=receipt.error_code,
        )
        return receipt

    def deliver_restock_batch(
        self,
        raw_items: Sequence[dict[str, Any]],
        as_of_ts: str,
        batch_id: str | None = None,
        events: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Gate a restock batch: deliver ready frames now, defer the rest until baseline is ready."""
        # Recompute leak-free OOF clearance hours from train-split events for this rollout snapshot.
        if events is not None:
            oof_events = self.oof_shield.events_from_dicts(events)
            oof_rows, _ = self.oof_shield.encode_events(oof_events)
            grouped: dict[tuple[str, str], list[float]] = {}
            for row in oof_rows:
                if row.split == "train":
                    grouped.setdefault((row.port_code, row.category_code), []).append(
                        row.oof_port_cat_mean_hours
                    )
            oof_by_port_cat = {
                key: sum(vals) / float(len(vals)) for key, vals in grouped.items() if vals
            }
            self.delivery_gate.set_oof_lookup(oof_by_port_cat)
        else:
            self.delivery_gate.set_oof_lookup(None)

        items = [
            DeliveryItem(
                sku_id=str(it["sku_id"]),
                seller_id=str(it.get("seller_id", "SLR-DELIVERY")),
                port_code=str(it["port_code"]),
                category_code=str(it["category_code"]),
                hs_code=str(it.get("hs_code", "33049900")),
                duty_rate=float(it["duty_rate"]),
                declared_value_cny=float(it.get("declared_value_cny", 100.0)),
                source_version=str(it.get("source_version", "v1")),
                sequence=tuple(it.get("sequence", [])),
                observed_clearance_hours=(
                    float(it["observed_clearance_hours"])
                    if it.get("observed_clearance_hours") is not None
                    else None
                ),
                observed_turnover_rate=(
                    float(it["observed_turnover_rate"])
                    if it.get("observed_turnover_rate") is not None
                    else None
                ),
                observed_observations=int(it.get("observed_observations", 0)),
                raw_logit=float(it.get("raw_logit", 0.5)),
                event_ts=str(it.get("event_ts", "")),
            )
            for it in raw_items
        ]

        result = self.delivery_gate.deliver_batch(items, as_of_ts=as_of_ts, batch_id=batch_id)
        return {
            "delivery": result.to_dict(include_frames=True),
            "delivered": [
                {
                    "sku_id": d.sku_id,
                    "delivery_id": f"{result.batch_id}:{d.sku_id}",
                    "status_code": d.status_code,
                    "schema_version": d.schema_version,
                    "schema_hash": d.schema_hash,
                    "baseline_schema_hash": d.baseline_schema_hash,
                    "frame_digest": d.frame_digest,
                }
                for d in result.decisions
                if d.deliverable
            ],
            "deferred": [
                {
                    "sku_id": d.sku_id,
                    "status_code": d.status_code,
                    "reason_codes": list(d.reason_codes),
                }
                for d in result.decisions
                if not d.deliverable
            ],
        }

    def reproduce_delivered_frame(self, delivery_id: str) -> dict[str, Any]:
        """Verify a previously delivered frame is reproducible after rollback + restart."""
        return self.delivery_gate.reproduce_delivered_frame(delivery_id).to_dict()

    def run_demo(self, upgrade_schema: bool = False) -> dict[str, Any]:
        """Run complete customs feature pipeline on bundled sample datasets."""
        stream_data = load_json_file(self.sample_dir / "bonded_turnover_stream.json")
        schemas_data = load_json_file(self.sample_dir / "tariff_schema_versions.json")
        active = self.registry.get_active_schema()

        first_pass = self._execute_stream(stream_data, active)
        upgrade_receipt: SchemaUpgradeReceipt | None = None
        if upgrade_schema:
            cand = schemas_data["upgrade_candidate"]
            buckets = tuple(
                TariffBucketSpec(
                    bucket_id=str(b["bucket_id"]),
                    label=str(b["label"]),
                    lower_rate=float(b["lower_rate"]),
                    upper_rate=float(b["upper_rate"]),
                    quantile_low=float(b["quantile_low"]),
                    quantile_high=float(b["quantile_high"]),
                )
                for b in cand["buckets"]
            )
            req = SchemaUpgradeRequest(
                target_version=str(cand["target_version"]),
                expected_state_version=active.state_version,
                effective_start=str(cand["effective_start"]),
                effective_end=str(cand["effective_end"]),
                buckets=buckets,
                feature_columns=active.feature_columns,
                normalization_eps=active.normalization_eps,
                reason=str(cand["reason"]),
            )
            upgrade_receipt = self.upgrade_schema_and_propagate(req)
            active = self.registry.get_active_schema()
            final_pass = self._execute_stream(stream_data, active)
        else:
            final_pass = first_pass

        return {
            "active_schema": active.to_dict(),
            "upgrade_receipt": upgrade_receipt.to_dict() if upgrade_receipt is not None else None,
            "pipeline_result": final_pass,
            "cache_stats": {
                "tariff_bin_bridge": asdict(self.bin_bridge.cache_stats()),
                "port_baseline_fallback": asdict(self.port_fallback.cache_stats()),
                "restock_feature_packer": asdict(self.packer.cache_stats()),
            },
            "journal_summary": self.journal.summary(),
        }

    def _execute_stream(
        self,
        stream_data: dict[str, Any],
        active_schema: SchemaVersionRecord,
    ) -> dict[str, Any]:
        versions_map = {rec.schema_version: _to_tariff_brackets(rec) for rec in self.registry.list_versions()}
        target_brackets = versions_map[active_schema.schema_version]

        events = self.oof_shield.events_from_dicts(stream_data["clearance_events"])
        oof_rows, leakage_audit = self.oof_shield.encode_events(events)
        oof_by_port_cat: dict[tuple[str, str], float] = {}
        grouped: dict[tuple[str, str], list[float]] = {}
        for row in oof_rows:
            if row.split == "train":
                grouped.setdefault((row.port_code, row.category_code), []).append(row.oof_port_cat_mean_hours)
        for key, vals in grouped.items():
            oof_by_port_cat[key] = sum(vals) / float(len(vals))

        pack_inputs: list[SkuPackInput] = []
        fallback_count = 0
        ood_count = 0
        serving_duties: list[float] = []
        ood_results: list[dict[str, Any]] = []
        fallback_results: list[dict[str, Any]] = []
        aligned_results: list[dict[str, Any]] = []

        for sku in stream_data["sku_stream"]:
            sku_id = str(sku["sku_id"])
            src_ver = str(sku.get("source_version", "v1"))
            src_brackets = versions_map.get(src_ver, target_brackets)
            duty_rate = float(sku["duty_rate"])
            serving_duties.append(duty_rate)

            aligned = self.bin_bridge.align_sample(
                sample=TariffSample(
                    sku_id=sku_id,
                    hs_code=str(sku["hs_code"]),
                    duty_rate=duty_rate,
                    declared_value_cny=float(sku["declared_value_cny"]),
                    source_version=src_ver,
                    schema_hash=active_schema.schema_hash,
                ),
                source_brackets=src_brackets,
                target_brackets=target_brackets,
                target_version=active_schema.schema_version,
            )
            aligned_results.append(aligned.to_dict())

            seq_points = tuple(
                SkuTurnoverSequencePoint(
                    ts=str(pt["ts"]),
                    daily_units_sold=float(pt["daily_units_sold"]),
                    on_hand_qty=int(pt["on_hand_qty"]),
                    in_transit_qty=int(pt["in_transit_qty"]),
                    valid=bool(pt.get("valid", True)),
                )
                for pt in sku["sequence"]
            )
            avg_sales = sum(p.daily_units_sold for p in seq_points) / float(max(1, len(seq_points)))
            obs_clr = float(sku["observed_clearance_hours"]) if sku.get("observed_clearance_hours") is not None else 10.0

            ood_res = self.psi_monitor.score_ood(
                sku_id=sku_id,
                features=[duty_rate, float(sku["declared_value_cny"]), obs_clr, avg_sales],
                raw_logit=float(sku.get("raw_logit", 0.5)),
            )
            ood_results.append(ood_res.to_dict())
            if ood_res.is_ood:
                ood_count += 1
                self.journal.quarantine_item(
                    sku_id=sku_id,
                    reason_code=ood_res.reason_code,
                    raw_summary=f"duty={duty_rate},dist={ood_res.mahalanobis_diag_dist}",
                    schema_hash=active_schema.schema_hash,
                )

            event_ts = seq_points[-1].ts if seq_points else active_schema.effective_window.start_ts
            fb_res = self.port_fallback.impute(
                FallbackQuery(
                    sku_id=sku_id,
                    port_code=str(sku["port_code"]),
                    category_code=str(sku["category_code"]),
                    event_ts=event_ts,
                    schema_hash=active_schema.schema_hash,
                    observed_clearance_hours=(
                        float(sku["observed_clearance_hours"])
                        if sku.get("observed_clearance_hours") is not None
                        else None
                    ),
                    observed_turnover_rate=min(1.0, avg_sales / 150.0),
                    observed_duty_rate=duty_rate,
                    observed_observations=int(sku.get("observed_observations", 0)),
                    is_ood=ood_res.is_ood,
                )
            )
            fallback_results.append(fb_res.to_dict())
            if fb_res.fallback_tier != "OBSERVED_DIRECT":
                fallback_count += 1

            oof_hours = oof_by_port_cat.get(
                (str(sku["port_code"]), str(sku["category_code"])),
                fb_res.imputed_clearance_hours,
            )
            pack_inputs.append(
                SkuPackInput(
                    sku_id=sku_id,
                    seller_id=str(sku["seller_id"]),
                    port_code=str(sku["port_code"]),
                    category_code=str(sku["category_code"]),
                    hs_code=str(sku["hs_code"]),
                    schema_hash=active_schema.schema_hash,
                    sequence=seq_points,
                    aligned_tariff_dist=aligned.target_distribution,
                    oof_clearance_hours=oof_hours,
                    normalized_duty_z=aligned.normalized_duty_z,
                    imputed_clearance_hours=fb_res.imputed_clearance_hours,
                    imputed_turnover_rate=fb_res.imputed_turnover_rate,
                    blended_confidence=fb_res.blended_confidence,
                    fallback_tier=fb_res.fallback_tier,
                    is_ood=ood_res.is_ood,
                )
            )

        batch_output = self.packer.pack_batch(pack_inputs)
        invariance_ok, max_diff = self.packer.verify_batch_invariance(
            pack_inputs, atol=float(self.config.get("batch_invariance_atol", 1e-6))
        )
        psi_summary = self.psi_monitor.evaluate_drift(
            reference_values=stream_data["reference_duty_rates"],
            serving_values=serving_duties,
            feature_name="duty_rate",
            schema_hash=active_schema.schema_hash,
        )

        total_invalidations = (
            self.bin_bridge.cache_stats().invalidations
            + self.port_fallback.cache_stats().invalidations
            + self.packer.cache_stats().invalidations
        )
        run_id = f"RUN-{active_schema.schema_version}-{active_schema.schema_hash[:8]}-{utc_now_iso()}"
        manifest = self.journal.record_manifest(
            run_id=run_id,
            schema_version=active_schema.schema_version,
            schema_hash=active_schema.schema_hash,
            total_skus=len(pack_inputs),
            packed_skus=batch_output.batch_size,
            fallback_skus=fallback_count,
            ood_rejected_skus=ood_count,
            leakage_blocked_count=leakage_audit.blocked_future_releases,
            zero_positive_buckets=0,
            cache_invalidations=total_invalidations,
            batch_invariance_max_diff=max_diff,
        )

        return {
            "manifest": manifest.to_dict(),
            "batch_invariance_ok": invariance_ok,
            "batch_invariance_max_diff": max_diff,
            "psi_summary": psi_summary.to_dict(),
            "leakage_audit": leakage_audit.to_dict(),
            "packed_frames": batch_output.to_dict(),
            "ood_decisions": ood_results,
            "fallback_decisions": fallback_results,
            "tariff_alignments": aligned_results,
        }

    def run_degraded_demo(self) -> dict[str, Any]:
        """Run degraded edge-case suite exercising all 8 registered TRAP protections."""
        active = self.registry.get_active_schema()

        # overlapping window rejection
        overlap_req = SchemaUpgradeRequest(
            target_version="v2_overlap_probe",
            expected_state_version=active.state_version,
            effective_start="2026-06-01T00:00:00Z",
            effective_end="2026-12-01T00:00:00Z",
            buckets=active.buckets,
            feature_columns=active.feature_columns,
        )
        overlap_receipt = self.registry.upgrade_schema(overlap_req)

        # stale state_version rejection
        stale_req = SchemaUpgradeRequest(
            target_version="v3_stale_probe",
            expected_state_version=max(0, active.state_version - 1),
            effective_start="2028-01-01T00:00:00Z",
            effective_end="2029-01-01T00:00:00Z",
            buckets=active.buckets,
            feature_columns=active.feature_columns,
        )
        stale_receipt = self.registry.upgrade_schema(stale_req)

        # extreme constant offset + zero variance Welford stats
        offset_stats = self.bin_bridge.fit_duty_stats([100000.0 + 0.001 * i for i in range(6)])
        const_stats = self.bin_bridge.fit_duty_stats([0.119, 0.119, 0.119, 0.119])

        # zero-sample & zero-positive safety
        empty_psi = self.psi_monitor.evaluate_drift([], [], "duty_rate", active.schema_hash)
        zero_pos_psi = self.psi_monitor.evaluate_drift(
            [0.09, 0.11, 0.12, 0.18],
            [0.09, 0.11, 0.12, 0.18],
            "duty_rate",
            active.schema_hash,
            labels=[0, 0, 0, 0],
            scores=[0.1, 0.2, 0.3, 0.4],
        )

        # OOD high-logit sample forced fallback
        ood_probe = self.psi_monitor.score_ood(
            sku_id="PROBE-OOD-NOISE",
            features=[0.49, 2400.0, 180.0, 99999.0],
            raw_logit=5.2,
        )

        # Restore clean stats before returning
        self._bootstrap_datasets()
        demo_out = self.run_demo(upgrade_schema=False)

        return {
            "guard_25_overlap_rejected": overlap_receipt.error_code == "ERR_EFFECTIVE_WINDOW_OVERLAP",
            "guard_26_stale_rejected": stale_receipt.error_code == "ERR_STALE_SCHEMA_VERSION",
            "guard_32_offset_std": offset_stats.safe_std,
            "guard_32_zero_var_z": const_stats.normalize(0.119),
            "guard_42_blocked_future_releases": demo_out["pipeline_result"]["leakage_audit"]["blocked_future_releases"],
            "guard_43_empty_status": empty_psi.status_code,
            "guard_43_zero_pos_status": zero_pos_psi.status_code,
            "guard_44_ood_rejected": ood_probe.is_ood and ood_probe.fallback_triggered,
            "guard_53_batch_invariance_ok": demo_out["pipeline_result"]["batch_invariance_ok"],
            "guard_53_max_diff": demo_out["pipeline_result"]["batch_invariance_max_diff"],
        }
