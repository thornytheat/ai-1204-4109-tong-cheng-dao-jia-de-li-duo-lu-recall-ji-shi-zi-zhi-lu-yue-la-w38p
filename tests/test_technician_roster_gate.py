"""M3 technician_roster_gate 单元测试（覆盖 TRAP-23 半开区间 [start, end) 班次边界）。"""

from __future__ import annotations

import unittest

from local_service_dispatch.core.dispatch_db import DispatchStorage, RosterBoundaryError
from local_service_dispatch.technician_roster_gate.contracts import (
    BlackoutPeriod,
    ShiftSlot,
)
from local_service_dispatch.technician_roster_gate.service import TechnicianRosterGateService


class TestTechnicianRosterGate(unittest.TestCase):
    def setUp(self) -> None:
        self.storage = DispatchStorage(":memory:")
        self.service = TechnicianRosterGateService(self.storage)
        self.service.seed_roster(
            shifts=[
                ShiftSlot(
                    shift_id="SHF-1",
                    tech_id="TECH-1",
                    start_at="2026-12-04T01:00:00Z",
                    end_at="2026-12-04T05:00:00Z",
                    max_concurrent_jobs=2,
                    assigned_jobs=0,
                ),
                ShiftSlot(
                    shift_id="SHF-FULL",
                    tech_id="TECH-FULL",
                    start_at="2026-12-04T01:00:00Z",
                    end_at="2026-12-04T09:00:00Z",
                    max_concurrent_jobs=1,
                    assigned_jobs=1,
                ),
            ],
            blackouts=[
                BlackoutPeriod(
                    blackout_id="BLK-1",
                    tech_id="TECH-1",
                    start_at="2026-12-04T02:00:00Z",
                    end_at="2026-12-04T03:00:00Z",
                    reason="vehicle_inspection",
                )
            ],
        )

    def tearDown(self) -> None:
        self.storage.close()

    def test_trap23_appointment_starting_at_shift_end_is_rejected(self) -> None:
        """TRAP-23: 班次为半开区间 [01:00, 05:00)，预约起点恰为 05:00:00Z 必须拦截。"""
        ev = self.service.check_technician("TECH-1", "2026-12-04T05:00:00Z", duration_min=30)
        self.assertFalse(ev.available)
        self.assertEqual(ev.block_reason, "outside_half_open_shift_end_boundary")

    def test_trap23_appointment_starting_at_blackout_end_is_allowed(self) -> None:
        """TRAP-23: 封禁窗口 [02:00, 03:00) 右端点开区间，03:00:00Z 起预约不被封禁拦截。"""
        ev = self.service.check_technician("TECH-1", "2026-12-04T03:00:00Z", duration_min=60)
        self.assertTrue(ev.available)
        self.assertIsNone(ev.block_reason)
        self.assertEqual(ev.matched_shift_id, "SHF-1")
        self.assertAlmostEqual(ev.slack_minutes, 60.0, places=2)

    def test_trap23_appointment_ending_at_exact_shift_end_is_admitted(self) -> None:
        """TRAP-23: 04:00 起时长 60 分钟，区间 [04:00, 05:00) 完全落入 [01:00, 05:00) 允许接单。"""
        ev = self.service.check_technician("TECH-1", "2026-12-04T04:00:00Z", duration_min=60)
        self.assertTrue(ev.available)
        self.assertAlmostEqual(ev.slack_minutes, 0.0, places=2)

    def test_overlapping_blackout_blocks_dispatch(self) -> None:
        ev = self.service.check_technician("TECH-1", "2026-12-04T01:30:00Z", duration_min=60)
        self.assertFalse(ev.available)
        self.assertEqual(ev.blocking_blackout_id, "BLK-1")
        self.assertEqual(ev.block_reason, "roster_blackout:vehicle_inspection")

    def test_exhausted_shift_capacity_is_rejected(self) -> None:
        ev = self.service.check_technician("TECH-FULL", "2026-12-04T03:00:00Z", duration_min=60)
        self.assertFalse(ev.available)
        self.assertEqual(ev.block_reason, "shift_capacity_exhausted")

    def test_blackout_mutation_advances_version_checksum_and_invalid_interval_fails(self) -> None:
        before = self.service.get_version_state()
        mut = self.service.add_blackout(
            BlackoutPeriod("BLK-2", "TECH-1", "2026-12-04T03:30:00Z", "2026-12-04T04:00:00Z", "manual_hold")
        )
        after = self.service.get_version_state()
        self.assertGreater(mut.roster_version, before.roster_version)
        self.assertNotEqual(before.roster_checksum, after.roster_checksum)

        with self.assertRaises(RosterBoundaryError):
            self.service.register_shift(
                ShiftSlot("SHF-BAD", "TECH-1", "2026-12-04T06:00:00Z", "2026-12-04T06:00:00Z")
            )


if __name__ == "__main__":
    unittest.main()
