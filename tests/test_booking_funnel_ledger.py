"""M7 booking_funnel_ledger 单元测试（验证 SQLite WAL 折损归因与三模块校验和追踪）。"""

from __future__ import annotations

import unittest

from local_service_dispatch.booking_funnel_ledger.contracts import (
    FunnelStageDrop,
    VersionChecksumBundle,
)
from local_service_dispatch.booking_funnel_ledger.service import BookingFunnelLedgerService
from local_service_dispatch.core.dispatch_db import DispatchGatewayError, DispatchStorage


class TestBookingFunnelLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.storage = DispatchStorage(":memory:")
        self.ledger = BookingFunnelLedgerService(self.storage)

    def tearDown(self) -> None:
        self.storage.close()

    def test_record_and_fetch_run_preserves_drops_and_version_checksums(self) -> None:
        versions = VersionChecksumBundle(
            roster_version=2,
            roster_checksum="rost_aaa111",
            license_version=3,
            license_checksum="lic_bbb222",
            policy_fingerprint="fp_ccc333",
        )
        drops = [
            FunnelStageDrop("radius_sla_filter", "T-4", "ST-3", "store_closed:closed_maintenance", "closed"),
            FunnelStageDrop("license_expiry_guard", "T-5", "ST-4", "certificate_expired", "expired"),
        ]
        saved = self.ledger.record_dispatch_run(
            run_id="RUN-UNIT-01",
            request_id="REQ-1",
            city_code="BJ",
            service_category="ac_repair",
            appointment_at="2026-12-04T04:30:00Z",
            geo_in_zone=True,
            recalled_count=5,
            bookable_count=3,
            metric_status="ok",
            versions=versions,
            drops=drops,
        )
        fetched = self.ledger.get_run(saved.run_id)
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched.bookable_count, 3)
        self.assertEqual(fetched.dropped_count, 2)
        self.assertEqual(fetched.versions.roster_checksum, "rost_aaa111")
        self.assertEqual(fetched.versions.license_checksum, "lic_bbb222")
        self.assertEqual(fetched.versions.policy_fingerprint, "fp_ccc333")
        self.assertEqual(len(fetched.drops), 2)

    def test_aggregate_attribution_breaks_down_by_stage_and_reason(self) -> None:
        v1 = VersionChecksumBundle(1, "r1", 1, "l1", "p1")
        self.ledger.record_dispatch_run(
            run_id="RUN-AGG-1",
            request_id="REQ-A",
            city_code="BJ",
            service_category="ac_repair",
            appointment_at="2026-12-04T04:30:00Z",
            geo_in_zone=True,
            recalled_count=4,
            bookable_count=2,
            metric_status="ok",
            versions=v1,
            drops=[
                FunnelStageDrop("technician_roster_gate", "T-2", "ST-1", "roster_blackout:training"),
                FunnelStageDrop("license_expiry_guard", "T-5", "ST-4", "certificate_expired"),
            ],
        )
        self.ledger.record_dispatch_run(
            run_id="RUN-AGG-2",
            request_id="REQ-B",
            city_code="BJ",
            service_category="ac_repair",
            appointment_at="2026-12-04T04:30:00Z",
            geo_in_zone=False,
            recalled_count=0,
            bookable_count=0,
            metric_status="empty_both",
            versions=v1,
            drops=[FunnelStageDrop("geo_grid_locator", "*", "*", "ood_outside_calibrated_bbox")],
        )
        summary = self.ledger.summarize_attribution(city_code="BJ")
        self.assertEqual(summary.total_runs, 2)
        self.assertEqual(summary.zero_bookable_runs, 1)
        self.assertEqual(summary.ood_rejected_runs, 1)
        self.assertEqual(summary.drops_by_stage["geo_grid_locator"], 1)
        self.assertEqual(summary.drops_by_stage["license_expiry_guard"], 1)
        self.assertEqual(summary.drops_by_reason["certificate_expired"], 1)

    def test_diff_version_transition_detects_cross_module_changes(self) -> None:
        v_before = VersionChecksumBundle(1, "r_v1", 1, "l_v1", "fp_v1")
        v_after = VersionChecksumBundle(2, "r_v2", 2, "l_v2", "fp_v2")
        self.ledger.record_dispatch_run(
            run_id="RUN-T1",
            request_id="REQ-1",
            city_code="BJ",
            service_category="ac_repair",
            appointment_at="2026-12-04T04:30:00Z",
            geo_in_zone=True,
            recalled_count=5,
            bookable_count=3,
            metric_status="ok",
            versions=v_before,
            drops=[FunnelStageDrop("radius_sla_filter", "T-4", "ST-3", "store_closed")],
        )
        self.ledger.record_dispatch_run(
            run_id="RUN-T2",
            request_id="REQ-1",
            city_code="BJ",
            service_category="ac_repair",
            appointment_at="2026-12-04T04:30:00Z",
            geo_in_zone=True,
            recalled_count=5,
            bookable_count=1,
            metric_status="ok",
            versions=v_after,
            drops=[
                FunnelStageDrop("radius_sla_filter", "T-4", "ST-3", "store_closed"),
                FunnelStageDrop("license_expiry_guard", "T-1", "ST-1", "license_embargo:regulatory_ban"),
                FunnelStageDrop("technician_roster_gate", "T-3", "ST-2", "roster_blackout:recall"),
            ],
        )
        diff = self.ledger.diff_version_transition("RUN-T1", "RUN-T2")
        self.assertTrue(diff.roster_changed)
        self.assertTrue(diff.license_changed)
        self.assertTrue(diff.policy_fingerprint_changed)
        self.assertEqual(diff.bookable_delta, -2)
        self.assertEqual(diff.dropped_delta, 2)

    def test_list_recent_runs_respects_city_filter_and_reverse_order(self) -> None:
        v = VersionChecksumBundle(1, "r1", 1, "l1", "p1")
        self.ledger.record_dispatch_run("R1", "BJ", "ac_repair", "2026-12-04T04:00:00Z", True, 2, 2, "ok", v, (), run_id="RUN-1")
        self.ledger.record_dispatch_run("R2", "SH", "plumbing", "2026-12-04T05:00:00Z", True, 2, 2, "ok", v, (), run_id="RUN-2")
        self.ledger.record_dispatch_run("R3", "BJ", "ac_repair", "2026-12-04T06:00:00Z", True, 2, 1, "ok", v, (), run_id="RUN-3")
        bj_runs = self.ledger.list_recent_runs(limit=10, city_code="BJ")
        self.assertEqual([r.run_id for r in bj_runs], ["RUN-3", "RUN-1"])

    def test_compare_missing_run_raises_gateway_error(self) -> None:
        with self.assertRaises(DispatchGatewayError):
            self.ledger.diff_version_transition("RUN-MISSING-A", "RUN-MISSING-B")

    def test_get_unknown_run_returns_none(self) -> None:
        self.assertIsNone(self.ledger.get_run("RUN-DOES-NOT-EXIST"))


if __name__ == "__main__":
    unittest.main()
