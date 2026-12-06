"""Pure standard-library ThreadingHTTPServer API for customs bond restock features."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Sequence

from customs_bond_feats.bond_schema_registry import SchemaUpgradeRequest, TariffBucketSpec
from customs_bond_feats.pipeline import CustomsFeaturePipeline
from customs_bond_feats.port_baseline_fallback import FallbackQuery
from customs_bond_feats.restock_feature_packer import (
    SkuPackInput,
    SkuTurnoverSequencePoint,
)
from customs_bond_feats.tariff_bin_bridge import TariffBracket, TariffSample

ROUTES_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service readiness and active schema hash"},
    {"method": "GET", "path": "/routes", "description": "Available API routes catalog"},
    {"method": "GET", "path": "/api/v1/customs/schemas", "description": "List registered schema versions"},
    {"method": "POST", "path": "/api/v1/customs/schemas/upgrade", "description": "Optimistic schema upgrade & cache invalidation"},
    {"method": "POST", "path": "/api/v1/customs/schemas/pre-register", "description": "Pre-register a future contract version (head unchanged)"},
    {"method": "POST", "path": "/api/v1/customs/schemas/rollback", "description": "Roll the serving head back to a registered version"},
    {"method": "POST", "path": "/api/v1/customs/delivery/batch", "description": "Gate a restock batch: deliver ready frames, defer the rest"},
    {"method": "GET", "path": "/api/v1/customs/delivery/replay", "description": "Reproduce a delivered frame after rollback/restart (query delivery_id)"},
    {"method": "POST", "path": "/api/v1/customs/tariff/align", "description": "Align HS tariff rate across bucket versions"},
    {"method": "POST", "path": "/api/v1/customs/clearance/oof-audit", "description": "Encode point-in-time OOF clearance events"},
    {"method": "POST", "path": "/api/v1/customs/drift/evaluate", "description": "Compute PSI/KS drift and OOD score"},
    {"method": "POST", "path": "/api/v1/customs/fallback/impute", "description": "Hierarchical port-category fallback imputation"},
    {"method": "POST", "path": "/api/v1/customs/features/pack", "description": "Batch-invariant padded feature frame packing"},
    {"method": "GET", "path": "/api/v1/customs/journal/summary", "description": "WAL journal events, quarantine, and latest manifest"},
    {"method": "POST", "path": "/api/v1/customs/pipeline/demo", "description": "Run end-to-end sample pipeline"},
    {"method": "POST", "path": "/api/v1/customs/pipeline/degraded", "description": "Run degraded edge-case verification"},
]


def _make_handler(pipeline: CustomsFeaturePipeline) -> type[BaseHTTPRequestHandler]:
    class CustomsRequestHandler(BaseHTTPRequestHandler):
        server_version = "CustomsBondFeats/0.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            if not raw:
                return {}
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            try:
                if path == "/healthz":
                    active = pipeline.registry.get_active_schema()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "status": "ok",
                            "service": "customs_bond_feats",
                            "active_schema_version": active.schema_version,
                            "active_schema_hash": active.schema_hash,
                            "state_version": active.state_version,
                        },
                    )
                    return

                if path == "/routes":
                    self._send_json(HTTPStatus.OK, {"routes": ROUTES_CATALOG})
                    return

                if path == "/api/v1/customs/schemas":
                    versions = [v.to_dict() for v in pipeline.registry.list_versions()]
                    self._send_json(HTTPStatus.OK, {"versions": versions})
                    return

                if path == "/api/v1/customs/journal/summary":
                    summary = pipeline.journal.summary()
                    summary["events"] = [e.to_dict() for e in pipeline.journal.list_events(limit=25)]
                    summary["quarantine"] = [q.to_dict() for q in pipeline.journal.list_quarantine(limit=25)]
                    self._send_json(HTTPStatus.OK, summary)
                    return

                if path == "/api/v1/customs/delivery/replay":
                    query = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                    delivery_id = (query.get("delivery_id") or [""])[0]
                    if not delivery_id:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ERR_MISSING_DELIVERY_ID"})
                        return
                    replay = pipeline.reproduce_delivered_frame(delivery_id)
                    self._send_json(HTTPStatus.OK, replay)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "ERR_ROUTE_NOT_FOUND", "path": path})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "ERR_INTERNAL", "detail": str(exc)})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            try:
                body = self._read_json_body()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ERR_INVALID_JSON", "detail": str(exc)})
                return

            try:
                if path == "/api/v1/customs/schemas/upgrade":
                    active = pipeline.registry.get_active_schema()
                    raw_buckets = body.get("buckets")
                    if raw_buckets:
                        buckets = tuple(
                            TariffBucketSpec(
                                bucket_id=str(b["bucket_id"]),
                                label=str(b["label"]),
                                lower_rate=float(b["lower_rate"]),
                                upper_rate=float(b["upper_rate"]),
                                quantile_low=float(b["quantile_low"]),
                                quantile_high=float(b["quantile_high"]),
                            )
                            for b in raw_buckets
                        )
                    else:
                        buckets = active.buckets
                    req = SchemaUpgradeRequest(
                        target_version=str(body["target_version"]),
                        expected_state_version=int(body["expected_state_version"]),
                        effective_start=str(body["effective_start"]),
                        effective_end=str(body["effective_end"]),
                        buckets=buckets,
                        feature_columns=tuple(body.get("feature_columns", active.feature_columns)),
                        normalization_eps=float(body.get("normalization_eps", active.normalization_eps)),
                        reason=str(body.get("reason", "api_schema_upgrade")),
                    )
                    receipt = pipeline.upgrade_schema_and_propagate(req)
                    status = HTTPStatus.OK if receipt.upgraded else HTTPStatus.CONFLICT
                    self._send_json(status, receipt.to_dict())
                    return

                if path == "/api/v1/customs/schemas/pre-register":
                    active = pipeline.registry.get_active_schema()
                    raw_buckets = body.get("buckets")
                    if raw_buckets:
                        buckets = tuple(
                            TariffBucketSpec(
                                bucket_id=str(b["bucket_id"]),
                                label=str(b["label"]),
                                lower_rate=float(b["lower_rate"]),
                                upper_rate=float(b["upper_rate"]),
                                quantile_low=float(b["quantile_low"]),
                                quantile_high=float(b["quantile_high"]),
                            )
                            for b in raw_buckets
                        )
                    else:
                        buckets = active.buckets
                    req = SchemaUpgradeRequest(
                        target_version=str(body["target_version"]),
                        expected_state_version=int(body["expected_state_version"]),
                        effective_start=str(body["effective_start"]),
                        effective_end=str(body["effective_end"]),
                        buckets=buckets,
                        feature_columns=tuple(body.get("feature_columns", active.feature_columns)),
                        normalization_eps=float(body.get("normalization_eps", active.normalization_eps)),
                        reason=str(body.get("reason", "api_schema_pre_register")),
                    )
                    receipt = pipeline.pre_register_schema(req)
                    status = HTTPStatus.OK if receipt.committed else HTTPStatus.CONFLICT
                    self._send_json(status, receipt.to_dict())
                    return

                if path == "/api/v1/customs/schemas/rollback":
                    receipt = pipeline.rollback_schema(
                        str(body["target_version"]),
                        int(body["expected_state_version"]),
                    )
                    status = HTTPStatus.OK if receipt.committed else HTTPStatus.CONFLICT
                    self._send_json(status, receipt.to_dict())
                    return

                if path == "/api/v1/customs/delivery/batch":
                    result = pipeline.deliver_restock_batch(
                        raw_items=body.get("items", []),
                        as_of_ts=str(body["as_of_ts"]),
                        batch_id=body.get("batch_id"),
                        events=body.get("events"),
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return

                if path == "/api/v1/customs/tariff/align":
                    active = pipeline.registry.get_active_schema()
                    src_ver = str(body.get("source_version", "v1"))
                    tgt_ver = str(body.get("target_version", active.schema_version))
                    src_rec = pipeline.registry.get_version(src_ver)
                    tgt_rec = pipeline.registry.get_version(tgt_ver)
                    src_brackets = tuple(
                        TariffBracket(b.bucket_id, b.label, b.lower_rate, b.upper_rate, b.quantile_low, b.quantile_high)
                        for b in src_rec.buckets
                    )
                    tgt_brackets = tuple(
                        TariffBracket(b.bucket_id, b.label, b.lower_rate, b.upper_rate, b.quantile_low, b.quantile_high)
                        for b in tgt_rec.buckets
                    )
                    sample = TariffSample(
                        sku_id=str(body["sku_id"]),
                        hs_code=str(body["hs_code"]),
                        duty_rate=float(body["duty_rate"]),
                        declared_value_cny=float(body.get("declared_value_cny", 100.0)),
                        source_version=src_ver,
                        schema_hash=tgt_rec.schema_hash,
                    )
                    aligned = pipeline.bin_bridge.align_sample(sample, src_brackets, tgt_brackets, tgt_ver)
                    self._send_json(HTTPStatus.OK, aligned.to_dict())
                    return

                if path == "/api/v1/customs/clearance/oof-audit":
                    events = pipeline.oof_shield.events_from_dicts(body.get("events", []))
                    rows, report = pipeline.oof_shield.encode_events(events)
                    self._send_json(
                        HTTPStatus.OK,
                        {"audit": report.to_dict(), "rows": [r.to_dict() for r in rows]},
                    )
                    return

                if path == "/api/v1/customs/drift/evaluate":
                    active = pipeline.registry.get_active_schema()
                    summary = pipeline.psi_monitor.evaluate_drift(
                        reference_values=[float(v) for v in body.get("reference_values", [])],
                        serving_values=[float(v) for v in body.get("serving_values", [])],
                        feature_name=str(body.get("feature_name", "duty_rate")),
                        schema_hash=active.schema_hash,
                        labels=body.get("labels"),
                        scores=body.get("scores"),
                    )
                    self._send_json(HTTPStatus.OK, summary.to_dict())
                    return

                if path == "/api/v1/customs/fallback/impute":
                    active = pipeline.registry.get_active_schema()
                    res = pipeline.port_fallback.impute(
                        FallbackQuery(
                            sku_id=str(body["sku_id"]),
                            port_code=str(body["port_code"]),
                            category_code=str(body["category_code"]),
                            event_ts=str(body.get("event_ts", active.effective_window.start_ts)),
                            schema_hash=str(body.get("schema_hash", active.schema_hash)),
                            observed_clearance_hours=(
                                float(body["observed_clearance_hours"])
                                if body.get("observed_clearance_hours") is not None
                                else None
                            ),
                            observed_turnover_rate=(
                                float(body["observed_turnover_rate"])
                                if body.get("observed_turnover_rate") is not None
                                else None
                            ),
                            observed_duty_rate=(
                                float(body["observed_duty_rate"])
                                if body.get("observed_duty_rate") is not None
                                else None
                            ),
                            observed_observations=int(body.get("observed_observations", 0)),
                            is_ood=bool(body.get("is_ood", False)),
                        )
                    )
                    self._send_json(HTTPStatus.OK, res.to_dict())
                    return

                if path == "/api/v1/customs/features/pack":
                    active = pipeline.registry.get_active_schema()
                    raw_items = body.get("items", [])
                    items = [
                        SkuPackInput(
                            sku_id=str(it["sku_id"]),
                            seller_id=str(it.get("seller_id", "SLR-API")),
                            port_code=str(it.get("port_code", "HGH_BOND")),
                            category_code=str(it.get("category_code", "cosmetics")),
                            hs_code=str(it.get("hs_code", "33049900")),
                            schema_hash=str(it.get("schema_hash", active.schema_hash)),
                            sequence=tuple(
                                SkuTurnoverSequencePoint(
                                    ts=str(p["ts"]),
                                    daily_units_sold=float(p["daily_units_sold"]),
                                    on_hand_qty=int(p["on_hand_qty"]),
                                    in_transit_qty=int(p.get("in_transit_qty", 0)),
                                    valid=bool(p.get("valid", True)),
                                )
                                for p in it.get("sequence", [])
                            ),
                            aligned_tariff_dist=tuple(float(v) for v in it.get("aligned_tariff_dist", [0.125] * 8)),
                            oof_clearance_hours=float(it.get("oof_clearance_hours", 10.0)),
                            normalized_duty_z=float(it.get("normalized_duty_z", 0.0)),
                            imputed_clearance_hours=float(it.get("imputed_clearance_hours", 10.0)),
                            imputed_turnover_rate=float(it.get("imputed_turnover_rate", 0.2)),
                            blended_confidence=float(it.get("blended_confidence", 0.85)),
                            fallback_tier=str(it.get("fallback_tier", "OBSERVED_DIRECT")),
                            is_ood=bool(it.get("is_ood", False)),
                        )
                        for it in raw_items
                    ]
                    out = pipeline.packer.pack_batch(items)
                    self._send_json(HTTPStatus.OK, out.to_dict())
                    return

                if path == "/api/v1/customs/pipeline/demo":
                    res = pipeline.run_demo(upgrade_schema=bool(body.get("upgrade_schema", False)))
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/v1/customs/pipeline/degraded":
                    res = pipeline.run_degraded_demo()
                    self._send_json(HTTPStatus.OK, res)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "ERR_ROUTE_NOT_FOUND", "path": path})
            except (KeyError, ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "ERR_BAD_REQUEST", "detail": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "ERR_INTERNAL", "detail": str(exc)})

    return CustomsRequestHandler


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    pipeline: CustomsFeaturePipeline | None = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to host:port."""
    active_pipeline = pipeline or CustomsFeaturePipeline()
    handler_cls = _make_handler(active_pipeline)
    return ThreadingHTTPServer((host, port), handler_cls)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Customs bond restock feature HTTP API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port)
    print(f"customs_bond_feats listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
