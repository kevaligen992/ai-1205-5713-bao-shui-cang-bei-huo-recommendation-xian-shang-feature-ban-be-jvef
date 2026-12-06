"""Command-line entrypoint for customs bond restock feature compatibility and fallback."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Sequence

from customs_bond_feats.bond_schema_registry import SchemaUpgradeRequest, TariffBucketSpec
from customs_bond_feats.pipeline import CustomsFeaturePipeline


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="customs-bond-feats",
        description="Cross-border bonded warehouse restock feature versioning and fallback CLI",
    )
    parser.add_argument("--config", default=None, help="Path to customs_feature_config.json")
    parser.add_argument("--sample-dir", default=None, help="Path to sample_data directory")
    parser.add_argument("--state-dir", default=None, help="Writable directory for WAL DB and manifests")

    subparsers = parser.add_subparsers(dest="command", required=True)

    demo_parser = subparsers.add_parser("demo", help="Run end-to-end sample pipeline")
    demo_parser.add_argument("--upgrade", action="store_true", help="Execute v2->v2.1 upgrade propagation")
    demo_parser.add_argument("--json", action="store_true", help="Emit full JSON payload")

    degraded_parser = subparsers.add_parser("degraded", help="Run degraded edge-case TRAP verification")
    degraded_parser.add_argument("--json", action="store_true", help="Emit full JSON payload")

    upgrade_parser = subparsers.add_parser("upgrade-schema", help="Commit an optimistic schema upgrade")
    upgrade_parser.add_argument("--target-version", required=True)
    upgrade_parser.add_argument("--expected-state-version", type=int, required=True)
    upgrade_parser.add_argument("--effective-start", required=True)
    upgrade_parser.add_argument("--effective-end", required=True)
    upgrade_parser.add_argument("--reason", default="cli_schema_upgrade")

    journal_parser = subparsers.add_parser("inspect-journal", help="Inspect WAL journal events and manifest")
    journal_parser.add_argument("--limit", type=int, default=20)

    deliver_parser = subparsers.add_parser(
        "deliver",
        help="Gate a restock batch on bundled SKU stream and print deliver/defer split",
    )
    deliver_parser.add_argument("--as-of-ts", required=True, help="Delivery instant (ISO-8601 UTC)")
    deliver_parser.add_argument("--batch-id", default=None)
    deliver_parser.add_argument(
        "--pre-register-candidate",
        action="store_true",
        help="Pre-register the bundled v2.1 candidate before gating",
    )
    deliver_parser.add_argument("--json", action="store_true", help="Emit full JSON payload")

    replay_parser = subparsers.add_parser(
        "replay-delivery", help="Reproduce a previously delivered frame after rollback/restart"
    )
    replay_parser.add_argument("--delivery-id", required=True)
    return parser


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True))


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    pipeline = CustomsFeaturePipeline(
        config_path=args.config,
        sample_dir=args.sample_dir,
        state_dir=args.state_dir,
    )

    if args.command == "demo":
        result = pipeline.run_demo(upgrade_schema=bool(args.upgrade))
        if args.json:
            _print_json(result)
        else:
            manifest = result["pipeline_result"]["manifest"]
            print(
                f"[demo] schema={manifest['schema_version']} hash={manifest['schema_hash']} "
                f"packed={manifest['packed_skus']}/{manifest['total_skus']} "
                f"fallback={manifest['fallback_skus']} ood={manifest['ood_rejected_skus']} "
                f"cache_invalidations={manifest['cache_invalidations']} "
                f"batch_diff={manifest['batch_invariance_max_diff']}"
            )
        return 0

    if args.command == "degraded":
        result = pipeline.run_degraded_demo()
        if args.json:
            _print_json(result)
        else:
            print(
                f"[degraded] overlap_rejected={result['guard_25_overlap_rejected']} "
                f"stale_rejected={result['guard_26_stale_rejected']} "
                f"empty_psi={result['guard_43_empty_status']} "
                f"zero_pos_psi={result['guard_43_zero_pos_status']} "
                f"ood_rejected={result['guard_44_ood_rejected']} "
                f"batch_invariance={result['guard_53_batch_invariance_ok']}"
            )
        return 0

    if args.command == "upgrade-schema":
        active = pipeline.registry.get_active_schema()
        req = SchemaUpgradeRequest(
            target_version=args.target_version,
            expected_state_version=args.expected_state_version,
            effective_start=args.effective_start,
            effective_end=args.effective_end,
            buckets=tuple(
                TariffBucketSpec(
                    bucket_id=b.bucket_id,
                    label=b.label,
                    lower_rate=b.lower_rate,
                    upper_rate=b.upper_rate,
                    quantile_low=b.quantile_low,
                    quantile_high=b.quantile_high,
                )
                for b in active.buckets
            ),
            feature_columns=active.feature_columns,
            normalization_eps=active.normalization_eps,
            reason=args.reason,
        )
        receipt = pipeline.upgrade_schema_and_propagate(req)
        _print_json(receipt.to_dict())
        return 0 if receipt.upgraded else 2

    if args.command == "inspect-journal":
        summary = pipeline.journal.summary()
        summary["events"] = [ev.to_dict() for ev in pipeline.journal.list_events(limit=args.limit)]
        summary["quarantine"] = [q.to_dict() for q in pipeline.journal.list_quarantine(limit=args.limit)]
        _print_json(summary)
        return 0

    if args.command == "deliver":
        from pathlib import Path as _Path

        from customs_bond_feats.core.bond_sqlite import load_json_file as _load_json

        if args.pre_register_candidate:
            schema_data = _load_json(_Path(pipeline.sample_dir) / "tariff_schema_versions.json")
            cand = schema_data["upgrade_candidate"]
            active = pipeline.registry.get_active_schema()
            pre_req = SchemaUpgradeRequest(
                target_version=str(cand["target_version"]),
                expected_state_version=active.state_version,
                effective_start=str(cand["effective_start"]),
                effective_end=str(cand["effective_end"]),
                buckets=tuple(
                    TariffBucketSpec(
                        bucket_id=b["bucket_id"],
                        label=b["label"],
                        lower_rate=float(b["lower_rate"]),
                        upper_rate=float(b["upper_rate"]),
                        quantile_low=float(b["quantile_low"]),
                        quantile_high=float(b["quantile_high"]),
                    )
                    for b in cand["buckets"]
                ),
                feature_columns=active.feature_columns,
                normalization_eps=active.normalization_eps,
                reason=str(cand["reason"]),
            )
            pipeline.pre_register_schema(pre_req)

        stream_data = _load_json(_Path(pipeline.sample_dir) / "bonded_turnover_stream.json")
        raw_items = [
            {
                "sku_id": s["sku_id"],
                "seller_id": s["seller_id"],
                "port_code": s["port_code"],
                "category_code": s["category_code"],
                "hs_code": s["hs_code"],
                "duty_rate": s["duty_rate"],
                "declared_value_cny": s["declared_value_cny"],
                "source_version": s["source_version"],
                "sequence": s["sequence"],
                "observed_clearance_hours": s["observed_clearance_hours"],
                "observed_observations": s["observed_observations"],
                "raw_logit": s["raw_logit"],
                "event_ts": s["sequence"][-1]["ts"],
            }
            for s in stream_data["sku_stream"]
        ]
        result = pipeline.deliver_restock_batch(
            raw_items,
            as_of_ts=args.as_of_ts,
            batch_id=args.batch_id,
            events=stream_data["clearance_events"],
        )
        if args.json:
            _print_json(result)
        else:
            delivery = result["delivery"]
            print(
                f"[deliver] batch={delivery['batch_id']} schema={delivery['schema_version']} "
                f"hash={delivery['schema_hash']} delivered={delivery['delivered_count']}/"
                f"{delivery['total_items']} deferred={delivery['blocked_count']}"
            )
            for row in result["delivered"]:
                print(f"  SHIP {row['sku_id']}")
            for row in result["deferred"]:
                print(f"  DEFER {row['sku_id']} reason={','.join(row['reason_codes'])}")
        return 0

    if args.command == "replay-delivery":
        replay = pipeline.reproduce_delivered_frame(args.delivery_id)
        _print_json(replay)
        return 0 if replay["reproducible"] else 3

    return 1


if __name__ == "__main__":
    sys.exit(main())
