"""M5 radius_sla_filter 单元测试（覆盖 TRAP-54 策略/门店/上游版本指纹缓存失效）。"""

from __future__ import annotations

import unittest

from local_service_dispatch.core.dispatch_db import DispatchStorage
from local_service_dispatch.license_expiry_guard.contracts import EmbargoRule, QualificationCert
from local_service_dispatch.license_expiry_guard.service import LicenseExpiryGuardService
from local_service_dispatch.radius_sla_filter.contracts import SlaPolicyConfig, StoreOperatingRule
from local_service_dispatch.radius_sla_filter.service import RadiusSlaFilterService
from local_service_dispatch.technician_roster_gate.contracts import BlackoutPeriod, ShiftSlot
from local_service_dispatch.technician_roster_gate.service import TechnicianRosterGateService


class TestRadiusSlaFilter(unittest.TestCase):
    def setUp(self) -> None:
        self.storage = DispatchStorage(":memory:")
        self.roster = TechnicianRosterGateService(self.storage)
        self.licenses = LicenseExpiryGuardService(self.storage)
        self.roster.register_shift(
            ShiftSlot("S1", "T1", "2026-12-04T01:00:00Z", "2026-12-04T12:00:00Z")
        )
        self.licenses.register_certificate(
            QualificationCert(
                "C1", "T1", "ac_repair", "senior", "active",
                "2025-01-01T00:00:00Z", "2027-01-01T00:00:00Z",
            )
        )
        self.policy = SlaPolicyConfig(
            policy_version="sla-test-v1",
            base_speed_kmph=24.0,
            dispatch_overhead_min=8.0,
            default_max_radius_km=12.0,
            default_max_eta_min=48.0,
            peak_hours_utc=(1, 2, 3),
            peak_traffic_multiplier=1.4,
            surge_radius_shrink_per_unit=0.25,
            min_surge_radius_km=4.0,
        )
        self.stores = [
            StoreOperatingRule(
                store_id="ST-OPEN",
                store_name="正常营业网点",
                city_code="BJ",
                status="open",
                max_service_radius_km=10.0,
                max_eta_min=45.0,
                service_categories=("ac_repair",),
                open_hour_utc=0,
                close_hour_utc=15,
            ),
            StoreOperatingRule(
                store_id="ST-CLOSED",
                store_name="停业检修网点",
                city_code="BJ",
                status="closed_maintenance",
                max_service_radius_km=10.0,
                max_eta_min=45.0,
                service_categories=("ac_repair",),
                open_hour_utc=0,
                close_hour_utc=15,
            ),
        ]
        self.service = RadiusSlaFilterService(
            policy=self.policy,
            stores=self.stores,
            roster_service=self.roster,
            license_service=self.licenses,
        )

    def tearDown(self) -> None:
        self.storage.close()

    def test_closed_store_is_rejected_immediately(self) -> None:
        summary = self.service.filter_candidates(
            [("T1", "ST-CLOSED", 1.5)], "ac_repair", "2026-12-04T05:00:00Z", surge_level=0.0
        )
        dec = summary.decisions["T1"]
        self.assertFalse(dec.eligible)
        self.assertEqual(dec.reject_reason, "store_closed:closed_maintenance")

    def test_surge_radius_shrinkage_blocks_far_candidate(self) -> None:
        # base 10.0 km, surge=2.0 -> shrink 1 - 0.5 = 0.5 -> eff_radius = 5.0 km
        summary = self.service.filter_candidates(
            [("T1", "ST-OPEN", 6.2)], "ac_repair", "2026-12-04T05:00:00Z", surge_level=2.0
        )
        dec = summary.decisions["T1"]
        self.assertFalse(dec.eligible)
        self.assertAlmostEqual(dec.effective_radius_km, 5.0, places=3)
        self.assertEqual(dec.reject_reason, "exceeds_surge_radius_limit")

    def test_peak_hour_traffic_multiplier_triggers_eta_sla_rejection(self) -> None:
        # distance 9.5 km within 10.0 km radius, during peak hour 02:00 UTC -> ETA > 45 min
        summary = self.service.filter_candidates(
            [("T1", "ST-OPEN", 9.5)], "ac_repair", "2026-12-04T02:00:00Z", surge_level=0.0
        )
        dec = summary.decisions["T1"]
        self.assertFalse(dec.eligible)
        self.assertEqual(dec.reject_reason, "exceeds_travel_eta_sla")
        self.assertGreater(dec.estimated_eta_min, dec.max_eta_min)

    def test_trap54_cache_hits_on_unchanged_fingerprint_and_invalidates_on_policy_update(self) -> None:
        """TRAP-54: 相同策略指纹下命中缓存，修改 SLA 参数或门店状态后立即失效旧缓存。"""
        first = self.service.filter_candidates(
            [("T1", "ST-OPEN", 4.0)], "ac_repair", "2026-12-04T05:00:00Z", surge_level=0.0
        )
        second = self.service.filter_candidates(
            [("T1", "ST-OPEN", 4.0)], "ac_repair", "2026-12-04T05:00:00Z", surge_level=0.0
        )
        self.assertFalse(first.decisions["T1"].from_cache)
        self.assertTrue(second.decisions["T1"].from_cache)
        self.assertEqual(second.telemetry.hits, 1)

        closed_now = StoreOperatingRule(
            store_id="ST-OPEN",
            store_name="正常营业网点",
            city_code="BJ",
            status="closed_holiday",
            max_service_radius_km=10.0,
            max_eta_min=45.0,
            service_categories=("ac_repair",),
            open_hour_utc=0,
            close_hour_utc=15,
        )
        self.service.update_store(closed_now)
        third = self.service.filter_candidates(
            [("T1", "ST-OPEN", 4.0)], "ac_repair", "2026-12-04T05:00:00Z", surge_level=0.0
        )
        self.assertFalse(third.decisions["T1"].from_cache)
        self.assertFalse(third.decisions["T1"].eligible)
        self.assertEqual(third.decisions["T1"].reject_reason, "store_closed:closed_holiday")
        self.assertEqual(third.telemetry.invalidations, 1)

    def test_trap54_license_revocation_and_roster_blackout_invalidate_radius_cache(self) -> None:
        """TRAP-54: 上游资质吊销或排班封禁改变校验和时，半径缓存指纹同步变化并触发自动清空。"""
        s1 = self.service.filter_candidates(
            [("T1", "ST-OPEN", 3.0)], "ac_repair", "2026-12-04T05:00:00Z", surge_level=0.0
        )
        self.licenses.apply_embargo(
            EmbargoRule(
                "EMB-1", "T1", "ac_repair", "manual_revoke", "audit_hold",
                "2026-12-01T00:00:00Z", "2026-12-31T00:00:00Z",
            )
        )
        s2 = self.service.filter_candidates(
            [("T1", "ST-OPEN", 3.0)], "ac_repair", "2026-12-04T05:00:00Z", surge_level=0.0
        )
        self.assertNotEqual(s1.policy_fingerprint, s2.policy_fingerprint)
        self.assertFalse(s2.decisions["T1"].from_cache)
        self.assertEqual(s2.telemetry.invalidations, 1)

        self.roster.add_blackout(
            BlackoutPeriod("BLK-X", "T1", "2026-12-04T04:00:00Z", "2026-12-04T06:00:00Z", "sick_leave")
        )
        s3 = self.service.filter_candidates(
            [("T1", "ST-OPEN", 3.0)], "ac_repair", "2026-12-04T05:00:00Z", surge_level=0.0
        )
        self.assertNotEqual(s2.policy_fingerprint, s3.policy_fingerprint)
        self.assertEqual(s3.telemetry.invalidations, 2)

    def test_outside_store_operating_hours_is_rejected(self) -> None:
        summary = self.service.filter_candidates(
            [("T1", "ST-OPEN", 2.0)], "ac_repair", "2026-12-04T18:00:00Z", surge_level=0.0
        )
        self.assertFalse(summary.decisions["T1"].eligible)
        self.assertEqual(summary.decisions["T1"].reject_reason, "store_outside_operating_hours")


if __name__ == "__main__":
    unittest.main()
