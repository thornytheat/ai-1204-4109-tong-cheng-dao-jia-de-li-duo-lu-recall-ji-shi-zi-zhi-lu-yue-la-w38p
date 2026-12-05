"""SQLite WAL 技师班次存储与半开区间 [start, end) 边界校验引擎（TRAP-23）。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from local_service_dispatch.core.dispatch_db import (
    DispatchStorage,
    RosterBoundaryError,
    compute_digest,
    format_utc_iso,
    parse_utc_iso,
)
from local_service_dispatch.technician_roster_gate.contracts import (
    BlackoutPeriod,
    RosterEvaluation,
    RosterMutationResult,
    RosterSnapshotState,
    ShiftSlot,
)

ROSTER_NAMESPACE = "technician_roster"


def half_open_contains_interval(
    outer_start: datetime,
    outer_end: datetime,
    inner_start: datetime,
    inner_end: datetime,
) -> bool:
    """TRAP-23: 判断预约时段 [inner_start, inner_end) 是否严格包含在班次 [outer_start, outer_end) 内。

    右端点采用开区间：inner_start == outer_end 必然返回 False，避免班次交接时刻误派单。
    """
    if outer_end <= outer_start:
        return False
    if inner_end < inner_start:
        return False
    if inner_start < outer_start or inner_start >= outer_end:
        return False
    return inner_end <= outer_end


def half_open_overlaps(
    a_start: datetime,
    a_end: datetime,
    b_start: datetime,
    b_end: datetime,
) -> bool:
    """TRAP-23: 判断两个左闭右开半开区间 [a_start, a_end) 与 [b_start, b_end) 是否存在非空交集。

    当预约起点恰等于封禁终点（a_start == b_end）或预约终点恰等于封禁起点（a_end == b_start）时无交集。
    """
    if a_end <= a_start or b_end <= b_start:
        return False
    return a_start < b_end and b_start < a_end


class ShiftIntervalEngine:
    """负责 SQLite WAL 班次/封禁读写、半开区间判定与版本校验和推进。"""

    def __init__(self, storage: DispatchStorage) -> None:
        self.storage = storage
        self._init_schema()

    def _init_schema(self) -> None:
        with self.storage.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS technician_shifts (
                    shift_id TEXT PRIMARY KEY,
                    tech_id TEXT NOT NULL,
                    start_at TEXT NOT NULL,
                    end_at TEXT NOT NULL,
                    max_concurrent_jobs INTEGER NOT NULL,
                    assigned_jobs INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS technician_blackouts (
                    blackout_id TEXT PRIMARY KEY,
                    tech_id TEXT NOT NULL,
                    start_at TEXT NOT NULL,
                    end_at TEXT NOT NULL,
                    reason TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_shifts_tech ON technician_shifts(tech_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_blackouts_tech ON technician_blackouts(tech_id)"
            )

    def _validate_interval(self, start_at: str, end_at: str, label: str) -> tuple[str, str]:
        start_dt = parse_utc_iso(start_at)
        end_dt = parse_utc_iso(end_at)
        if end_dt <= start_dt:
            raise RosterBoundaryError(
                f"{label} interval must satisfy start_at < end_at, got [{start_at}, {end_at})"
            )
        return format_utc_iso(start_dt), format_utc_iso(end_dt)

    def _recompute_checksum(self, conn: sqlite3.Connection) -> str:
        shift_rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT shift_id, tech_id, start_at, end_at, max_concurrent_jobs, assigned_jobs
                FROM technician_shifts
                ORDER BY shift_id
                """
            ).fetchall()
        ]
        blackout_rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT blackout_id, tech_id, start_at, end_at, reason
                FROM technician_blackouts
                ORDER BY blackout_id
                """
            ).fetchall()
        ]
        return compute_digest({"shifts": shift_rows, "blackouts": blackout_rows})

    def upsert_shift(self, shift: ShiftSlot) -> RosterMutationResult:
        """写入或更新技师班次并推进排班版本校验和。"""
        start_norm, end_norm = self._validate_interval(shift.start_at, shift.end_at, "Shift")
        if shift.max_concurrent_jobs < 1:
            raise RosterBoundaryError("max_concurrent_jobs must be >= 1")
        if shift.assigned_jobs < 0:
            raise RosterBoundaryError("assigned_jobs cannot be negative")

        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO technician_shifts (
                    shift_id, tech_id, start_at, end_at, max_concurrent_jobs, assigned_jobs
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(shift_id) DO UPDATE SET
                    tech_id = excluded.tech_id,
                    start_at = excluded.start_at,
                    end_at = excluded.end_at,
                    max_concurrent_jobs = excluded.max_concurrent_jobs,
                    assigned_jobs = excluded.assigned_jobs
                """,
                (
                    shift.shift_id,
                    shift.tech_id,
                    start_norm,
                    end_norm,
                    shift.max_concurrent_jobs,
                    shift.assigned_jobs,
                ),
            )
            checksum = self._recompute_checksum(conn)
            version_seq, checksum = self.storage.bump_namespace_version(
                conn, ROSTER_NAMESPACE, checksum
            )
        return RosterMutationResult(
            action="upsert_shift",
            record_id=shift.shift_id,
            tech_id=shift.tech_id,
            roster_version=version_seq,
            roster_checksum=checksum,
        )

    def upsert_blackout(self, blackout: BlackoutPeriod) -> RosterMutationResult:
        """写入或更新技师封禁窗口并推进排班版本校验和。"""
        start_norm, end_norm = self._validate_interval(
            blackout.start_at, blackout.end_at, "Blackout"
        )
        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO technician_blackouts (
                    blackout_id, tech_id, start_at, end_at, reason
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(blackout_id) DO UPDATE SET
                    tech_id = excluded.tech_id,
                    start_at = excluded.start_at,
                    end_at = excluded.end_at,
                    reason = excluded.reason
                """,
                (
                    blackout.blackout_id,
                    blackout.tech_id,
                    start_norm,
                    end_norm,
                    blackout.reason,
                ),
            )
            checksum = self._recompute_checksum(conn)
            version_seq, checksum = self.storage.bump_namespace_version(
                conn, ROSTER_NAMESPACE, checksum
            )
        return RosterMutationResult(
            action="upsert_blackout",
            record_id=blackout.blackout_id,
            tech_id=blackout.tech_id,
            roster_version=version_seq,
            roster_checksum=checksum,
        )

    def remove_blackout(self, blackout_id: str) -> RosterMutationResult:
        """解除指定封禁窗口并推进排班版本。"""
        with self.storage.transaction() as conn:
            row = conn.execute(
                "SELECT tech_id FROM technician_blackouts WHERE blackout_id = ?",
                (blackout_id,),
            ).fetchone()
            tech_id = str(row["tech_id"]) if row is not None else "unknown"
            conn.execute(
                "DELETE FROM technician_blackouts WHERE blackout_id = ?",
                (blackout_id,),
            )
            checksum = self._recompute_checksum(conn)
            version_seq, checksum = self.storage.bump_namespace_version(
                conn, ROSTER_NAMESPACE, checksum
            )
        return RosterMutationResult(
            action="remove_blackout",
            record_id=blackout_id,
            tech_id=tech_id,
            roster_version=version_seq,
            roster_checksum=checksum,
        )

    def snapshot_state(self) -> RosterSnapshotState:
        """返回排班表当前版本与记录计数。"""
        version_seq, checksum = self.storage.read_namespace_version(ROSTER_NAMESPACE)
        with self.storage.connection() as conn:
            shift_cnt = int(conn.execute("SELECT COUNT(*) FROM technician_shifts").fetchone()[0])
            blk_cnt = int(conn.execute("SELECT COUNT(*) FROM technician_blackouts").fetchone()[0])
        return RosterSnapshotState(
            roster_version=version_seq,
            roster_checksum=checksum,
            shift_count=shift_cnt,
            blackout_count=blk_cnt,
        )

    def evaluate_technician(
        self,
        tech_id: str,
        appointment_at: str,
        duration_min: int,
    ) -> RosterEvaluation:
        """执行单名技师的半开区间班次匹配、封禁冲突检查与并发余量校验。"""
        if duration_min <= 0:
            raise RosterBoundaryError("duration_min must be a positive integer")
        appt_start = parse_utc_iso(appointment_at)
        appt_end = appt_start + timedelta(minutes=int(duration_min))
        version_seq, checksum = self.storage.read_namespace_version(ROSTER_NAMESPACE)

        with self.storage.connection() as conn:
            shift_rows = conn.execute(
                """
                SELECT shift_id, start_at, end_at, max_concurrent_jobs, assigned_jobs
                FROM technician_shifts
                WHERE tech_id = ?
                ORDER BY start_at ASC, shift_id ASC
                """,
                (tech_id,),
            ).fetchall()
            blackout_rows = conn.execute(
                """
                SELECT blackout_id, start_at, end_at, reason
                FROM technician_blackouts
                WHERE tech_id = ?
                ORDER BY start_at ASC, blackout_id ASC
                """,
                (tech_id,),
            ).fetchall()

        for blk in blackout_rows:
            blk_start = parse_utc_iso(str(blk["start_at"]))
            blk_end = parse_utc_iso(str(blk["end_at"]))
            if half_open_overlaps(appt_start, appt_end, blk_start, blk_end):
                return RosterEvaluation(
                    tech_id=tech_id,
                    available=False,
                    block_reason=f"roster_blackout:{blk['reason']}",
                    matched_shift_id=None,
                    blocking_blackout_id=str(blk["blackout_id"]),
                    remaining_capacity=0,
                    slack_minutes=0.0,
                    roster_version=version_seq,
                    roster_checksum=checksum,
                )

        if not shift_rows:
            return RosterEvaluation(
                tech_id=tech_id,
                available=False,
                block_reason="no_active_shift",
                matched_shift_id=None,
                blocking_blackout_id=None,
                remaining_capacity=0,
                slack_minutes=0.0,
                roster_version=version_seq,
                roster_checksum=checksum,
            )

        boundary_touched = False
        capacity_exhausted = False
        for row in shift_rows:
            sh_start = parse_utc_iso(str(row["start_at"]))
            sh_end = parse_utc_iso(str(row["end_at"]))
            if appt_start == sh_end:
                boundary_touched = True
            if not half_open_contains_interval(sh_start, sh_end, appt_start, appt_end):
                continue
            rem_cap = int(row["max_concurrent_jobs"]) - int(row["assigned_jobs"])
            if rem_cap <= 0:
                capacity_exhausted = True
                continue
            slack_min = (sh_end - appt_end).total_seconds() / 60.0
            return RosterEvaluation(
                tech_id=tech_id,
                available=True,
                block_reason=None,
                matched_shift_id=str(row["shift_id"]),
                blocking_blackout_id=None,
                remaining_capacity=rem_cap,
                slack_minutes=max(0.0, slack_min),
                roster_version=version_seq,
                roster_checksum=checksum,
            )

        if capacity_exhausted:
            reason = "shift_capacity_exhausted"
        elif boundary_touched:
            reason = "outside_half_open_shift_end_boundary"
        else:
            reason = "appointment_outside_shift_window"
        return RosterEvaluation(
            tech_id=tech_id,
            available=False,
            block_reason=reason,
            matched_shift_id=None,
            blocking_blackout_id=None,
            remaining_capacity=0,
            slack_minutes=0.0,
            roster_version=version_seq,
            roster_checksum=checksum,
        )
