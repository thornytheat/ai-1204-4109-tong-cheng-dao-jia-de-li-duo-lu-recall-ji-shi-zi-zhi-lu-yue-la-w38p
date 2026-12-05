"""SQLite WAL 预约漏斗折损归因存储与跨模块版本校验和追踪引擎。"""

from __future__ import annotations

from datetime import datetime, timezone

from local_service_dispatch.booking_funnel_ledger.contracts import (
    AttributionSummary,
    DispatchLedgerEntry,
    FunnelStageDrop,
    VersionChecksumBundle,
    VersionTransitionDiff,
)
from local_service_dispatch.core.dispatch_db import (
    DispatchGatewayError,
    DispatchStorage,
    compute_digest,
    format_utc_iso,
)


class FunnelAttributionStore:
    """持久化每次召回漏斗各阶段拦截明细及三模块版本校验和。"""

    def __init__(self, storage: DispatchStorage) -> None:
        self.storage = storage
        self._init_schema()

    def _init_schema(self) -> None:
        with self.storage.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dispatch_runs (
                    run_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    city_code TEXT NOT NULL,
                    service_category TEXT NOT NULL,
                    appointment_at TEXT NOT NULL,
                    geo_in_zone INTEGER NOT NULL,
                    recalled_count INTEGER NOT NULL,
                    bookable_count INTEGER NOT NULL,
                    dropped_count INTEGER NOT NULL,
                    metric_status TEXT NOT NULL,
                    roster_version INTEGER NOT NULL,
                    roster_checksum TEXT NOT NULL,
                    license_version INTEGER NOT NULL,
                    license_checksum TEXT NOT NULL,
                    policy_fingerprint TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS funnel_drop_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    tech_id TEXT NOT NULL,
                    store_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES dispatch_runs(run_id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS version_audit_trail (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    roster_checksum TEXT NOT NULL,
                    license_checksum TEXT NOT NULL,
                    policy_fingerprint TEXT NOT NULL,
                    bundle_digest TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_req ON dispatch_runs(request_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_drops_run ON funnel_drop_events(run_id)"
            )

    def insert_run(self, entry: DispatchLedgerEntry) -> DispatchLedgerEntry:
        """在单个 WAL 事务内原子写入运行摘要、阶段剔除事件与跨模块版本审计记录。"""
        recorded_at = entry.recorded_at or format_utc_iso(datetime.now(timezone.utc))
        bundle_digest = compute_digest(entry.versions.to_dict())

        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO dispatch_runs (
                    run_id, request_id, city_code, service_category, appointment_at,
                    geo_in_zone, recalled_count, bookable_count, dropped_count,
                    metric_status, roster_version, roster_checksum,
                    license_version, license_checksum, policy_fingerprint, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.run_id,
                    entry.request_id,
                    entry.city_code,
                    entry.service_category,
                    entry.appointment_at,
                    1 if entry.geo_in_zone else 0,
                    entry.recalled_count,
                    entry.bookable_count,
                    entry.dropped_count,
                    entry.metric_status,
                    entry.versions.roster_version,
                    entry.versions.roster_checksum,
                    entry.versions.license_version,
                    entry.versions.license_checksum,
                    entry.versions.policy_fingerprint,
                    recorded_at,
                ),
            )
            for drop in entry.drops:
                conn.execute(
                    """
                    INSERT INTO funnel_drop_events (run_id, stage, tech_id, store_id, reason, detail)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.run_id,
                        drop.stage,
                        drop.tech_id,
                        drop.store_id,
                        drop.reason,
                        drop.detail,
                    ),
                )
            conn.execute(
                """
                INSERT INTO version_audit_trail (
                    run_id, roster_checksum, license_checksum, policy_fingerprint, bundle_digest, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.run_id,
                    entry.versions.roster_checksum,
                    entry.versions.license_checksum,
                    entry.versions.policy_fingerprint,
                    bundle_digest,
                    recorded_at,
                ),
            )

        return DispatchLedgerEntry(
            run_id=entry.run_id,
            request_id=entry.request_id,
            city_code=entry.city_code,
            service_category=entry.service_category,
            appointment_at=entry.appointment_at,
            geo_in_zone=entry.geo_in_zone,
            recalled_count=entry.recalled_count,
            bookable_count=entry.bookable_count,
            dropped_count=entry.dropped_count,
            metric_status=entry.metric_status,
            versions=entry.versions,
            drops=entry.drops,
            recorded_at=recorded_at,
        )

    def _hydrate_entry(self, conn, row) -> DispatchLedgerEntry:
        drop_rows = conn.execute(
            """
            SELECT stage, tech_id, store_id, reason, detail
            FROM funnel_drop_events
            WHERE run_id = ?
            ORDER BY event_id ASC
            """,
            (row["run_id"],),
        ).fetchall()
        drops = tuple(
            FunnelStageDrop(
                stage=str(d["stage"]),
                tech_id=str(d["tech_id"]),
                store_id=str(d["store_id"]),
                reason=str(d["reason"]),
                detail=str(d["detail"]),
            )
            for d in drop_rows
        )
        return DispatchLedgerEntry(
            run_id=str(row["run_id"]),
            request_id=str(row["request_id"]),
            city_code=str(row["city_code"]),
            service_category=str(row["service_category"]),
            appointment_at=str(row["appointment_at"]),
            geo_in_zone=bool(row["geo_in_zone"]),
            recalled_count=int(row["recalled_count"]),
            bookable_count=int(row["bookable_count"]),
            dropped_count=int(row["dropped_count"]),
            metric_status=str(row["metric_status"]),
            versions=VersionChecksumBundle(
                roster_version=int(row["roster_version"]),
                roster_checksum=str(row["roster_checksum"]),
                license_version=int(row["license_version"]),
                license_checksum=str(row["license_checksum"]),
                policy_fingerprint=str(row["policy_fingerprint"]),
            ),
            drops=drops,
            recorded_at=str(row["recorded_at"]),
        )

    def fetch_run(self, run_id: str) -> DispatchLedgerEntry | None:
        """按 run_id 查询单次召回账本记录及折损明细。"""
        with self.storage.connection() as conn:
            row = conn.execute(
                "SELECT * FROM dispatch_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_entry(conn, row)

    def list_runs(self, limit: int = 20, city_code: str | None = None) -> list[DispatchLedgerEntry]:
        """按记录顺序倒序查询近期派单召回账本记录。"""
        safe_limit = max(1, min(200, int(limit)))
        with self.storage.connection() as conn:
            if city_code:
                rows = conn.execute(
                    """
                    SELECT * FROM dispatch_runs
                    WHERE city_code = ?
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (city_code.upper(), safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM dispatch_runs ORDER BY rowid DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            return [self._hydrate_entry(conn, row) for row in rows]

    def aggregate_attribution(self, city_code: str | None = None) -> AttributionSummary:
        """汇总全部或指定城市的漏斗各阶段剔除统计与零可预约频次。"""
        with self.storage.connection() as conn:
            if city_code:
                runs = conn.execute(
                    "SELECT * FROM dispatch_runs WHERE city_code = ?",
                    (city_code.upper(),),
                ).fetchall()
                drop_rows = conn.execute(
                    """
                    SELECT e.stage, e.reason
                    FROM funnel_drop_events e
                    JOIN dispatch_runs r ON r.run_id = e.run_id
                    WHERE r.city_code = ?
                    """,
                    (city_code.upper(),),
                ).fetchall()
            else:
                runs = conn.execute("SELECT * FROM dispatch_runs").fetchall()
                drop_rows = conn.execute("SELECT stage, reason FROM funnel_drop_events").fetchall()

        stage_counts: dict[str, int] = {}
        reason_counts: dict[str, int] = {}
        for row in drop_rows:
            stage = str(row["stage"])
            reason = str(row["reason"])
            stage_counts[stage] = stage_counts.get(stage, 0) + 1
            reason_counts[reason] = reason_counts.get(reason, 0) + 1

        return AttributionSummary(
            total_runs=len(runs),
            zero_bookable_runs=sum(1 for r in runs if int(r["bookable_count"]) == 0),
            ood_rejected_runs=sum(1 for r in runs if int(r["geo_in_zone"]) == 0),
            total_recalled=sum(int(r["recalled_count"]) for r in runs),
            total_bookable=sum(int(r["bookable_count"]) for r in runs),
            total_dropped=sum(int(r["dropped_count"]) for r in runs),
            drops_by_stage=dict(sorted(stage_counts.items())),
            drops_by_reason=dict(sorted(reason_counts.items())),
        )

    def compare_runs(self, before_run_id: str, after_run_id: str) -> VersionTransitionDiff:
        """对比两次召回执行之间的三模块版本校验和变化及可预约单量变动。"""
        before = self.fetch_run(before_run_id)
        after = self.fetch_run(after_run_id)
        if before is None or after is None:
            raise DispatchGatewayError(
                f"Cannot compare runs: missing run_id ({before_run_id}, {after_run_id})",
                code="ledger_run_not_found",
            )
        return VersionTransitionDiff(
            before_run_id=before_run_id,
            after_run_id=after_run_id,
            roster_changed=(before.versions.roster_checksum != after.versions.roster_checksum),
            license_changed=(before.versions.license_checksum != after.versions.license_checksum),
            policy_fingerprint_changed=(
                before.versions.policy_fingerprint != after.versions.policy_fingerprint
            ),
            bookable_delta=after.bookable_count - before.bookable_count,
            dropped_delta=after.dropped_count - before.dropped_count,
        )
