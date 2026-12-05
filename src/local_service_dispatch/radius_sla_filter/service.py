"""门店营业、超距缩圈与通勤 SLA 过滤器对外门面服务。"""

from __future__ import annotations

from typing import Iterable

from local_service_dispatch.license_expiry_guard.service import LicenseExpiryGuardService
from local_service_dispatch.radius_sla_filter.contracts import (
    CacheTelemetry,
    RadiusEligibilityDecision,
    RadiusFilterSummary,
    SlaPolicyConfig,
    StoreOperatingRule,
)
from local_service_dispatch.radius_sla_filter.policy_cache_filter import (
    PolicyFingerprintedCacheFilter,
)
from local_service_dispatch.technician_roster_gate.service import TechnicianRosterGateService


class RadiusSlaFilterService:
    """结合上游排班与资质版本校验和执行带策略指纹失效保护的门店与 SLA 过滤。"""

    def __init__(
        self,
        policy: SlaPolicyConfig,
        stores: Iterable[StoreOperatingRule],
        roster_service: TechnicianRosterGateService | None = None,
        license_service: LicenseExpiryGuardService | None = None,
    ) -> None:
        store_map = {store.store_id: store for store in stores}
        self._engine = PolicyFingerprintedCacheFilter(policy=policy, stores=store_map)
        self._roster_service = roster_service
        self._license_service = license_service

    def _resolve_upstream_checksums(
        self,
        roster_checksum: str | None = None,
        license_checksum: str | None = None,
    ) -> tuple[str, str]:
        r_sum = roster_checksum
        if r_sum is None:
            r_sum = (
                self._roster_service.get_version_state().roster_checksum
                if self._roster_service is not None
                else "standalone-roster"
            )
        l_sum = license_checksum
        if l_sum is None:
            l_sum = (
                self._license_service.get_version_state().license_checksum
                if self._license_service is not None
                else "standalone-license"
            )
        return r_sum, l_sum

    def update_policy(self, policy: SlaPolicyConfig) -> str:
        """热更新 SLA 参数并返回新复合策略指纹。"""
        self._engine.update_policy(policy)
        r_sum, l_sum = self._resolve_upstream_checksums()
        return self._engine.current_fingerprint(r_sum, l_sum)

    def update_store(self, store: StoreOperatingRule) -> str:
        """热更新门店停业/营业规则并返回新复合策略指纹。"""
        self._engine.update_store(store)
        r_sum, l_sum = self._resolve_upstream_checksums()
        return self._engine.current_fingerprint(r_sum, l_sum)

    def get_active_fingerprint(
        self,
        roster_checksum: str | None = None,
        license_checksum: str | None = None,
    ) -> str:
        """计算当前策略 + 门店 + 上游状态复合指纹。"""
        r_sum, l_sum = self._resolve_upstream_checksums(roster_checksum, license_checksum)
        return self._engine.current_fingerprint(r_sum, l_sum)

    def get_cache_telemetry(
        self,
        roster_checksum: str | None = None,
        license_checksum: str | None = None,
    ) -> CacheTelemetry:
        """读取缓存命中率与指纹失效遥测。"""
        r_sum, l_sum = self._resolve_upstream_checksums(roster_checksum, license_checksum)
        return self._engine.telemetry(r_sum, l_sum)

    def filter_candidates(
        self,
        candidates: Iterable[tuple[str, str, float]],
        service_category: str,
        appointment_at: str,
        surge_level: float = 0.0,
        roster_checksum: str | None = None,
        license_checksum: str | None = None,
    ) -> RadiusFilterSummary:
        """批量执行门店营业、动态半径与通勤 ETA 资格判定。"""
        r_sum, l_sum = self._resolve_upstream_checksums(roster_checksum, license_checksum)
        decisions: dict[str, RadiusEligibilityDecision] = {}
        for tech_id, store_id, distance_km in candidates:
            decisions[tech_id] = self._engine.evaluate_candidate(
                tech_id=tech_id,
                store_id=store_id,
                service_category=service_category,
                distance_km=distance_km,
                appointment_at=appointment_at,
                surge_level=surge_level,
                roster_checksum=r_sum,
                license_checksum=l_sum,
            )
        telemetry = self._engine.telemetry(r_sum, l_sum)
        return RadiusFilterSummary(
            policy_fingerprint=telemetry.active_fingerprint,
            decisions=decisions,
            telemetry=telemetry,
        )
