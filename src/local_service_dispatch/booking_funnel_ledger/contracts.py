"""预约召回漏斗折损归因账本与跨模块版本校验和契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class VersionChecksumBundle:
    """跨至少三个业务模块的实时版本校验和快照（排班、资质、策略指纹、身份）。"""

    roster_version: int
    roster_checksum: str
    license_version: int
    license_checksum: str
    policy_fingerprint: str
    identity_version: int = 0
    identity_checksum: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "roster_version": self.roster_version,
            "roster_checksum": self.roster_checksum,
            "license_version": self.license_version,
            "license_checksum": self.license_checksum,
            "policy_fingerprint": self.policy_fingerprint,
            "identity_version": self.identity_version,
            "identity_checksum": self.identity_checksum,
        }


@dataclass(frozen=True)
class FunnelStageDrop:
    """单条候选在召回漏斗某阶段被剔除的归因明细。"""

    stage: str
    tech_id: str
    store_id: str
    reason: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "tech_id": self.tech_id,
            "store_id": self.store_id,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DispatchLedgerEntry:
    """单次同城派单召回执行的账本记录。"""

    run_id: str
    request_id: str
    city_code: str
    service_category: str
    appointment_at: str
    geo_in_zone: bool
    recalled_count: int
    bookable_count: int
    dropped_count: int
    metric_status: str
    versions: VersionChecksumBundle
    drops: tuple[FunnelStageDrop, ...] = field(default_factory=tuple)
    recorded_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "request_id": self.request_id,
            "city_code": self.city_code,
            "service_category": self.service_category,
            "appointment_at": self.appointment_at,
            "geo_in_zone": self.geo_in_zone,
            "recalled_count": self.recalled_count,
            "bookable_count": self.bookable_count,
            "dropped_count": self.dropped_count,
            "metric_status": self.metric_status,
            "versions": self.versions.to_dict(),
            "drops": [drop.to_dict() for drop in self.drops],
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class AttributionSummary:
    """跨运行批次的各阶段拦截分布与可预约转化统计。"""

    total_runs: int
    zero_bookable_runs: int
    ood_rejected_runs: int
    total_recalled: int
    total_bookable: int
    total_dropped: int
    drops_by_stage: dict[str, int]
    drops_by_reason: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_runs": self.total_runs,
            "zero_bookable_runs": self.zero_bookable_runs,
            "ood_rejected_runs": self.ood_rejected_runs,
            "total_recalled": self.total_recalled,
            "total_bookable": self.total_bookable,
            "total_dropped": self.total_dropped,
            "drops_by_stage": dict(self.drops_by_stage),
            "drops_by_reason": dict(self.drops_by_reason),
        }


@dataclass(frozen=True)
class VersionTransitionDiff:
    """两次派单召回之间排班、资质与策略指纹的变化比对。"""

    before_run_id: str
    after_run_id: str
    roster_changed: bool
    license_changed: bool
    policy_fingerprint_changed: bool
    bookable_delta: int
    dropped_delta: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "before_run_id": self.before_run_id,
            "after_run_id": self.after_run_id,
            "roster_changed": self.roster_changed,
            "license_changed": self.license_changed,
            "policy_fingerprint_changed": self.policy_fingerprint_changed,
            "bookable_delta": self.bookable_delta,
            "dropped_delta": self.dropped_delta,
        }
