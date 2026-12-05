"""技师排班班次、临时封禁窗口与门禁判定数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ShiftSlot:
    """技师值班班次，采用左闭右开半开时间区间 [start_at, end_at)。"""

    shift_id: str
    tech_id: str
    start_at: str
    end_at: str
    max_concurrent_jobs: int = 2
    assigned_jobs: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ShiftSlot:
        return cls(
            shift_id=str(raw["shift_id"]),
            tech_id=str(raw["tech_id"]),
            start_at=str(raw["start_at"]),
            end_at=str(raw["end_at"]),
            max_concurrent_jobs=int(raw.get("max_concurrent_jobs", 2)),
            assigned_jobs=int(raw.get("assigned_jobs", 0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "shift_id": self.shift_id,
            "tech_id": self.tech_id,
            "start_at": self.start_at,
            "end_at": self.end_at,
            "max_concurrent_jobs": self.max_concurrent_jobs,
            "assigned_jobs": self.assigned_jobs,
        }


@dataclass(frozen=True)
class BlackoutPeriod:
    """技师临时封禁/停派窗口，采用左闭右开半开时间区间 [start_at, end_at)。"""

    blackout_id: str
    tech_id: str
    start_at: str
    end_at: str
    reason: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BlackoutPeriod:
        return cls(
            blackout_id=str(raw["blackout_id"]),
            tech_id=str(raw["tech_id"]),
            start_at=str(raw["start_at"]),
            end_at=str(raw["end_at"]),
            reason=str(raw.get("reason", "operational_blackout")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "blackout_id": self.blackout_id,
            "tech_id": self.tech_id,
            "start_at": self.start_at,
            "end_at": self.end_at,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RosterEvaluation:
    """单名技师在目标预约时段下的班次履约判定结果。"""

    tech_id: str
    available: bool
    block_reason: str | None
    matched_shift_id: str | None
    blocking_blackout_id: str | None
    remaining_capacity: int
    slack_minutes: float
    roster_version: int
    roster_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tech_id": self.tech_id,
            "available": self.available,
            "block_reason": self.block_reason,
            "matched_shift_id": self.matched_shift_id,
            "blocking_blackout_id": self.blocking_blackout_id,
            "remaining_capacity": self.remaining_capacity,
            "slack_minutes": round(self.slack_minutes, 2),
            "roster_version": self.roster_version,
            "roster_checksum": self.roster_checksum,
        }


@dataclass(frozen=True)
class RosterMutationResult:
    """班次或封禁变更后的版本回执。"""

    action: str
    record_id: str
    tech_id: str
    roster_version: int
    roster_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "record_id": self.record_id,
            "tech_id": self.tech_id,
            "roster_version": self.roster_version,
            "roster_checksum": self.roster_checksum,
        }


@dataclass(frozen=True)
class RosterSnapshotState:
    """当前 SQLite WAL 排班表版本与校验和快照。"""

    roster_version: int
    roster_checksum: str
    shift_count: int
    blackout_count: int
