"""端到端全链路测试：覆盖 SQLite WAL 跨模块状态传播、CLI 与纯标准库 HTTP API 路由。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from local_service_dispatch.api import route_http
from local_service_dispatch.cli import main as cli_main
from local_service_dispatch.dispatch_score_blender.contracts import DispatchRecallRequest
from local_service_dispatch.dispatch_score_blender.service import build_dispatch_gateway
from local_service_dispatch.license_expiry_guard.contracts import EmbargoRule
from local_service_dispatch.technician_roster_gate.contracts import BlackoutPeriod

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "configs" / "dispatch_sla.json"
FLEET_PATH = PROJECT_ROOT / "sample_data" / "technician_fleet.json"


class TestEndToEndDispatchGateway(unittest.TestCase):
    def test_e2e_license_revocation_and_roster_blackout_propagate_across_sqlite_wal(self) -> None:
        """端到端验证：吊销资质与添加封禁会刷新校验和、失效半径缓存、剔除候选并记录账本。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "dispatch_e2e.sqlite3"
            gateway, storage = build_dispatch_gateway(db_file, CONFIG_PATH, FLEET_PATH, seed_database=True)
            try:
                req = DispatchRecallRequest(
                    request_id="REQ-E2E-BJ-01",
                    city_code="BJ",
                    service_category="ac_repair",
                    customer_lat=39.9135,
                    customer_lon=116.4622,
                    appointment_at="2026-12-04T04:30:00Z",
                    duration_min=60,
                    surge_level=0.3,
                    top_k=5,
                    relevant_tech_ids=("TECH-BJ-101", "TECH-BJ-103"),
                )
                first = gateway.execute_recall(req)
                first_ids = [c.tech_id for c in first.bookable_candidates]
                self.assertIn("TECH-BJ-101", first_ids)
                self.assertIn("TECH-BJ-103", first_ids)
                # TECH-BJ-104 (closed store), TECH-BJ-105 (expired cert), TECH-BJ-102 (outside shift end)
                self.assertNotIn("TECH-BJ-104", first_ids)
                self.assertNotIn("TECH-BJ-105", first_ids)
                self.assertNotIn("TECH-BJ-102", first_ids)

                # Warm cache verify
                warm = gateway.execute_recall(req)
                self.assertGreater(warm.cache_telemetry["hits"], 0)

                # Mutate M4 license & M3 roster
                gateway.license_service.apply_embargo(
                    EmbargoRule(
                        "EMB-E2E-101",
                        "TECH-BJ-101",
                        "ac_repair",
                        "regulatory_ban",
                        "permit_revoked",
                        "2026-12-01T00:00:00Z",
                        "2026-12-31T00:00:00Z",
                    )
                )
                gateway.roster_service.add_blackout(
                    BlackoutPeriod(
                        "BLK-E2E-103",
                        "TECH-BJ-103",
                        "2026-12-04T04:00:00Z",
                        "2026-12-04T06:00:00Z",
                        "emergency_recall",
                    )
                )

                after = gateway.execute_recall(req)
                after_ids = [c.tech_id for c in after.bookable_candidates]
                self.assertNotIn("TECH-BJ-101", after_ids)
                self.assertNotIn("TECH-BJ-103", after_ids)
                self.assertEqual(len(after_ids), 0)
                self.assertEqual(after.quality_metrics.metric_status, "zero_bookable")
                self.assertGreaterEqual(after.cache_telemetry["invalidations"], 1)

                diff = gateway.ledger_service.diff_version_transition(first.run_id, after.run_id)
                self.assertTrue(diff.roster_changed)
                self.assertTrue(diff.license_changed)
                self.assertTrue(diff.policy_fingerprint_changed)
                self.assertLess(diff.bookable_delta, 0)
            finally:
                storage.close()

    def test_e2e_http_route_handlers_cover_all_endpoints(self) -> None:
        gateway, storage = build_dispatch_gateway(":memory:", CONFIG_PATH, FLEET_PATH, seed_database=True)
        try:
            code, health = route_http(gateway, "GET", "/healthz")
            self.assertEqual(code, 200)
            self.assertEqual(health["status"], "ok")

            code, routes = route_http(gateway, "GET", "/routes")
            self.assertEqual(code, 200)
            route_paths = {item["path"] for item in routes["routes"]}
            self.assertIn("/api/recall", route_paths)
            self.assertIn("/api/license/revoke", route_paths)

            code, recall_body = route_http(
                gateway,
                "POST",
                "/api/recall",
                {
                    "request_id": "REQ-HTTP-01",
                    "city_code": "BJ",
                    "service_category": "ac_repair",
                    "customer_lat": 39.9135,
                    "customer_lon": 116.4622,
                    "appointment_at": "2026-12-04T04:30:00Z",
                    "duration_min": 60,
                    "surge_level": 0.2,
                },
            )
            self.assertEqual(code, 200)
            self.assertGreaterEqual(recall_body["bookable_count"], 1)

            fp_before = recall_body["versions"]["policy_fingerprint"]
            code, rev_body = route_http(
                gateway,
                "POST",
                "/api/license/revoke",
                {
                    "rule_id": "EMB-HTTP-101",
                    "tech_id": "TECH-BJ-101",
                    "category": "ac_repair",
                    "level": "manual_revoke",
                    "reason": "http_api_revoke",
                    "effective_from": "2026-12-01T00:00:00Z",
                    "effective_until": "2026-12-31T00:00:00Z",
                },
            )
            self.assertEqual(code, 200)
            self.assertNotEqual(rev_body["policy_fingerprint"], fp_before)

            code, roster_body = route_http(
                gateway,
                "POST",
                "/api/roster/update",
                {
                    "kind": "blackout",
                    "blackout_id": "BLK-HTTP-103",
                    "tech_id": "TECH-BJ-103",
                    "start_at": "2026-12-04T04:00:00Z",
                    "end_at": "2026-12-04T06:00:00Z",
                    "reason": "http_blackout",
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(roster_body["mutation"]["action"], "upsert_blackout")

            code, ledger_body = route_http(gateway, "GET", "/api/ledger?limit=5&city=BJ")
            self.assertEqual(code, 200)
            self.assertEqual(len(ledger_body["runs"]), 1)
        finally:
            storage.close()

    def test_e2e_http_route_returns_404_and_400_for_bad_requests(self) -> None:
        gateway, storage = build_dispatch_gateway(":memory:", CONFIG_PATH, FLEET_PATH, seed_database=True)
        try:
            code_404, _ = route_http(gateway, "GET", "/api/unknown")
            self.assertEqual(code_404, 404)
            code_400, err = route_http(gateway, "POST", "/api/recall", {"city_code": "BJ"})
            self.assertEqual(code_400, 400)
            self.assertEqual(err["error"], "invalid_request_payload")
        finally:
            storage.close()

    def test_e2e_cli_demo_exits_zero_and_emits_valid_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--db-path", ":memory:", "demo"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["scenario"], "demo_normal_and_revocation_propagation")
        self.assertTrue(parsed["version_transition"]["license_changed"])
        self.assertTrue(parsed["version_transition"]["roster_changed"])
        self.assertTrue(parsed["version_transition"]["policy_fingerprint_changed"])

    def test_e2e_cli_degraded_exits_zero_and_handles_all_dirty_cases(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--db-path", ":memory:", "degraded"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["scenario"], "degraded_dirty_inputs")
        self.assertEqual(parsed["case_count"], 4)
        by_id = {item["case_id"]: item for item in parsed["cases"]}
        self.assertFalse(by_id["DEG-OOD-COORDS"]["geo_in_zone"])
        self.assertTrue(by_id["DEG-CERT-OVERLAP"]["blocked"])
        self.assertEqual(by_id["DEG-ZERO-BOOKABLE"]["quality_metrics"]["metric_status"], "empty_both")


if __name__ == "__main__":
    unittest.main()
