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

    return 1


if __name__ == "__main__":
    sys.exit(main())
