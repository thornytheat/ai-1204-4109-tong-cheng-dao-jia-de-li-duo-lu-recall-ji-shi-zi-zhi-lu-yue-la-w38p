"""M3: 基于 SQLite WAL 与半开区间班次边界校验的技师排班履约封禁门禁模块。"""

from local_service_dispatch.technician_roster_gate.contracts import (
    BlackoutPeriod,
    RosterEvaluation,
    RosterMutationResult,
    RosterSnapshotState,
    ShiftSlot,
)
from local_service_dispatch.technician_roster_gate.service import TechnicianRosterGateService

__all__ = [
    "BlackoutPeriod",
    "RosterEvaluation",
    "RosterMutationResult",
    "RosterSnapshotState",
    "ShiftSlot",
    "TechnicianRosterGateService",
]
