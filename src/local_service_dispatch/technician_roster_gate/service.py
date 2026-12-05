"""技师排班与临时封禁门禁对外门面服务。"""

from __future__ import annotations

from typing import Iterable

from local_service_dispatch.core.dispatch_db import DispatchStorage
from local_service_dispatch.technician_roster_gate.contracts import (
    BlackoutPeriod,
    RosterEvaluation,
    RosterMutationResult,
    RosterSnapshotState,
    ShiftSlot,
)
from local_service_dispatch.technician_roster_gate.shift_interval_engine import ShiftIntervalEngine


class TechnicianRosterGateService:
    """管理技师 SQLite WAL 班次与临时封禁，提供批量履约资格判定。"""

    def __init__(self, storage: DispatchStorage) -> None:
        self._engine = ShiftIntervalEngine(storage)

    def seed_roster(
        self,
        shifts: Iterable[ShiftSlot],
        blackouts: Iterable[BlackoutPeriod] = (),
    ) -> RosterSnapshotState:
        """批量初始化技师班次与封禁窗口。"""
        for shift in shifts:
            self._engine.upsert_shift(shift)
        for blackout in blackouts:
            self._engine.upsert_blackout(blackout)
        return self._engine.snapshot_state()

    def register_shift(self, shift: ShiftSlot) -> RosterMutationResult:
        """新增或修改技师班次。"""
        return self._engine.upsert_shift(shift)

    def add_blackout(self, blackout: BlackoutPeriod) -> RosterMutationResult:
        """对技师施加临时履约封禁窗口。"""
        return self._engine.upsert_blackout(blackout)

    def lift_blackout(self, blackout_id: str) -> RosterMutationResult:
        """移除指定临时履约封禁窗口。"""
        return self._engine.remove_blackout(blackout_id)

    def get_version_state(self) -> RosterSnapshotState:
        """获取当前排班版本序列与校验和，用于下游缓存失效与账本留痕。"""
        return self._engine.snapshot_state()

    def check_technician(
        self,
        tech_id: str,
        appointment_at: str,
        duration_min: int,
    ) -> RosterEvaluation:
        """检查单名技师在目标预约时段是否可履约。"""
        return self._engine.evaluate_technician(
            tech_id=tech_id,
            appointment_at=appointment_at,
            duration_min=duration_min,
        )

    def gate_candidates(
        self,
        tech_ids: Iterable[str],
        appointment_at: str,
        duration_min: int,
    ) -> dict[str, RosterEvaluation]:
        """批量判定候选技师排班履约资格。"""
        results: dict[str, RosterEvaluation] = {}
        for tech_id in tech_ids:
            results[tech_id] = self.check_technician(
                tech_id=tech_id,
                appointment_at=appointment_at,
                duration_min=duration_min,
            )
        return results
