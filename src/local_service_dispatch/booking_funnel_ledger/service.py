"""预约召回漏斗折损归因账本对外门面服务。"""

from __future__ import annotations

import uuid
from typing import Iterable

from local_service_dispatch.booking_funnel_ledger.contracts import (
    AttributionSummary,
    DispatchLedgerEntry,
    FunnelStageDrop,
    VersionChecksumBundle,
    VersionTransitionDiff,
)
from local_service_dispatch.booking_funnel_ledger.funnel_attribution_store import (
    FunnelAttributionStore,
)
from local_service_dispatch.core.dispatch_db import DispatchStorage


class BookingFunnelLedgerService:
    """记录每笔同城派单召回的阶段折损归因与排班/资质/策略三模块版本校验和。"""

    def __init__(self, storage: DispatchStorage) -> None:
        self._store = FunnelAttributionStore(storage)

    def record_dispatch_run(
        self,
        request_id: str,
        city_code: str,
        service_category: str,
        appointment_at: str,
        geo_in_zone: bool,
        recalled_count: int,
        bookable_count: int,
        metric_status: str,
        versions: VersionChecksumBundle,
        drops: Iterable[FunnelStageDrop],
        run_id: str | None = None,
    ) -> DispatchLedgerEntry:
        """写入一次派单召回漏斗执行账本与全部拦截明细。"""
        drop_tuple = tuple(drops)
        resolved_run_id = run_id or f"RUN-{uuid.uuid4().hex[:12].upper()}"
        entry = DispatchLedgerEntry(
            run_id=resolved_run_id,
            request_id=request_id,
            city_code=city_code.upper(),
            service_category=service_category,
            appointment_at=appointment_at,
            geo_in_zone=geo_in_zone,
            recalled_count=recalled_count,
            bookable_count=bookable_count,
            dropped_count=len(drop_tuple),
            metric_status=metric_status,
            versions=versions,
            drops=drop_tuple,
        )
        return self._store.insert_run(entry)

    def get_run(self, run_id: str) -> DispatchLedgerEntry | None:
        """按运行编号检索账本记录。"""
        return self._store.fetch_run(run_id)

    def list_recent_runs(
        self,
        limit: int = 20,
        city_code: str | None = None,
    ) -> list[DispatchLedgerEntry]:
        """列出近期召回账本记录。"""
        return self._store.list_runs(limit=limit, city_code=city_code)

    def summarize_attribution(self, city_code: str | None = None) -> AttributionSummary:
        """生成各阶段剔除原因分布汇总。"""
        return self._store.aggregate_attribution(city_code=city_code)

    def diff_version_transition(
        self,
        before_run_id: str,
        after_run_id: str,
    ) -> VersionTransitionDiff:
        """比对两次召回之间的跨模块校验和变迁与结果差值。"""
        return self._store.compare_runs(before_run_id=before_run_id, after_run_id=after_run_id)
