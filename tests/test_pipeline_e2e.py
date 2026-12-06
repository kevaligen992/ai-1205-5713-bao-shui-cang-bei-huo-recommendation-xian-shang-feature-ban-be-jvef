"""End-to-end integration tests for CLI, HTTP API, and cross-module schema propagation."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from customs_bond_feats.cli import main as cli_main
from customs_bond_feats.pipeline import CustomsFeaturePipeline
from customs_bond_feats.server import create_server


class TestPipelineE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        self.pipeline = CustomsFeaturePipeline(state_dir=self.state_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_e2e_demo_and_schema_upgrade_cache_propagation(self) -> None:
        """schema upgrade invalidates tariff_bin_bridge, port_baseline_fallback, restock_feature_packer and logs to journal."""
        out = self.pipeline.run_demo(upgrade_schema=True)
        receipt = out["upgrade_receipt"]
        self.assertIsNotNone(receipt)
        self.assertTrue(receipt["upgraded"])
        self.assertEqual(len(receipt["invalidated_modules"]), 3)
        self.assertGreaterEqual(out["cache_stats"]["tariff_bin_bridge"]["invalidations"], 1)
        self.assertGreaterEqual(out["cache_stats"]["port_baseline_fallback"]["invalidations"], 1)
        self.assertGreaterEqual(out["cache_stats"]["restock_feature_packer"]["invalidations"], 1)

        manifest = out["pipeline_result"]["manifest"]
        self.assertEqual(manifest["packed_skus"], manifest["total_skus"])
        self.assertGreaterEqual(manifest["ood_rejected_skus"], 1)
        self.assertGreaterEqual(manifest["fallback_skus"], 2)
        self.assertTrue(out["pipeline_result"]["batch_invariance_ok"])
        self.assertLess(out["pipeline_result"]["batch_invariance_max_diff"], 1e-6)

        events = self.pipeline.journal.list_events()
        self.assertTrue(any(e.event_type == "SCHEMA_UPGRADE_PROPAGATION" for e in events))

    def test_e2e_degraded_suite_all_traps_pass(self) -> None:
        res = self.pipeline.run_degraded_demo()
        self.assertTrue(res["guard_25_overlap_rejected"])
        self.assertTrue(res["guard_26_stale_rejected"])
        self.assertEqual(res["guard_43_empty_status"], "ERR_EMPTY_SAMPLE")
        self.assertEqual(res["guard_43_zero_pos_status"], "WARN_ZERO_POSITIVE")
        self.assertTrue(res["guard_44_ood_rejected"])
        self.assertTrue(res["guard_53_batch_invariance_ok"])
        self.assertEqual(res["guard_32_zero_var_z"], 0.0)

    def test_cli_demo_and_degraded_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as cli_tmp:
            rc1 = cli_main(["--state-dir", cli_tmp, "demo", "--upgrade"])
            rc2 = cli_main(["--state-dir", cli_tmp, "degraded"])
            rc3 = cli_main(["--state-dir", cli_tmp, "inspect-journal"])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            self.assertEqual(rc3, 0)

    def test_http_server_routes_healthz_and_upgrade_conflict(self) -> None:
        server = create_server(host="127.0.0.1", port=0, pipeline=self.pipeline)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 8)

            req_demo = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/customs/pipeline/demo",
                data=json.dumps({"upgrade_schema": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_demo, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["pipeline_result"]["batch_invariance_ok"])

            # Stale state_version=0 should return HTTP 409 Conflict
            req_conflict = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/customs/schemas/upgrade",
                data=json.dumps(
                    {
                        "target_version": "v_stale",
                        "expected_state_version": 0,
                        "effective_start": "2028-01-01T00:00:00Z",
                        "effective_end": "2029-01-01T00:00:00Z",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_conflict, timeout=5)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()

    def test_http_server_subpackage_endpoints(self) -> None:
        server = create_server(host="127.0.0.1", port=0, pipeline=self.pipeline)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            align_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/customs/tariff/align",
                data=json.dumps(
                    {
                        "sku_id": "SKU-API-1",
                        "hs_code": "33049900",
                        "duty_rate": 0.231,
                        "source_version": "v1",
                        "target_version": "v2",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(align_req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                aligned = json.loads(resp.read().decode("utf-8"))
                self.assertAlmostEqual(sum(aligned["target_distribution"]), 1.0, places=8)

            fb_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/customs/fallback/impute",
                data=json.dumps(
                    {
                        "sku_id": "SKU-API-COLD",
                        "port_code": "HGH_BOND",
                        "category_code": "cosmetics",
                        "event_ts": "2026-02-05T10:00:00Z",
                        "observed_observations": 0,
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(fb_req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                fb = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(fb["fallback_tier"], "PORT_CATEGORY_BASELINE")
        finally:
            server.shutdown()
            server.server_close()

    def test_e2e_reconciliation_and_manifest_file_written(self) -> None:
        out = self.pipeline.run_demo(upgrade_schema=False)
        manifest = out["pipeline_result"]["manifest"]
        manifest_path = Path(self.pipeline.journal.manifest_path)
        self.assertTrue(manifest_path.exists())
        disk_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(disk_manifest["manifest_digest"], manifest["manifest_digest"])

    def test_e2e_schema_upgrade_rebinds_port_baseline_and_resets_caches(self) -> None:
        """cross-module schema hash propagation clears stale cache hits across all 3 consumer modules."""
        first = self.pipeline.run_demo(upgrade_schema=False)
        self.assertEqual(first["cache_stats"]["tariff_bin_bridge"]["invalidations"], 0)
        second = self.pipeline.run_demo(upgrade_schema=True)
        self.assertEqual(second["active_schema"]["schema_version"], "v2.1-2026h2")
        self.assertGreaterEqual(second["cache_stats"]["tariff_bin_bridge"]["invalidations"], 1)
        self.assertGreaterEqual(second["cache_stats"]["port_baseline_fallback"]["invalidations"], 1)
        self.assertGreaterEqual(second["cache_stats"]["restock_feature_packer"]["invalidations"], 1)

    def test_http_delivery_gate_and_replay(self) -> None:
        """HTTP delivery endpoint ships ready frames and replay reproduces them."""
        stream = json.loads((Path(__file__).resolve().parent.parent / "sample_data" / "bonded_turnover_stream.json").read_text())
        schema = json.loads((Path(__file__).resolve().parent.parent / "sample_data" / "tariff_schema_versions.json").read_text())
        items = [
            {
                "sku_id": s["sku_id"],
                "port_code": s["port_code"],
                "category_code": s["category_code"],
                "duty_rate": s["duty_rate"],
                "source_version": s["source_version"],
                "sequence": s["sequence"],
                "observed_clearance_hours": s["observed_clearance_hours"],
                "observed_observations": s["observed_observations"],
                "raw_logit": s["raw_logit"],
            }
            for s in stream["sku_stream"]
        ]

        server = create_server(host="127.0.0.1", port=0, pipeline=self.pipeline)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def post(path: str, payload: dict) -> dict:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            # v2 has full coverage: 7 ship, unknown port defers.
            v2 = post("/api/v1/customs/delivery/batch", {
                "items": items, "as_of_ts": "2026-12-06T00:00:00Z",
                "events": stream["clearance_events"],
            })
            self.assertEqual(v2["delivery"]["schema_version"], "v2")
            self.assertEqual(v2["delivery"]["delivered_count"], 7)

            cand = schema["upgrade_candidate"]
            pre = post("/api/v1/customs/schemas/pre-register", {
                "target_version": cand["target_version"],
                "expected_state_version": 2,
                "effective_start": cand["effective_start"],
                "effective_end": cand["effective_end"],
                "buckets": cand["buckets"],
            })
            self.assertEqual(pre["new_status"], "pending")

            v21 = post("/api/v1/customs/delivery/batch", {
                "items": items, "as_of_ts": "2027-02-07T00:00:00Z",
                "events": stream["clearance_events"], "batch_id": "HTTP-BATCH",
            })
            self.assertEqual(v21["delivery"]["schema_version"], "v2.1-2026h2")
            self.assertEqual(v21["delivery"]["delivered_count"], 3)
            delivery_id = v21["delivered"][0]["delivery_id"]

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/v1/customs/delivery/replay?delivery_id={delivery_id}", timeout=5
            ) as resp:
                replay = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(replay["reproducible"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
