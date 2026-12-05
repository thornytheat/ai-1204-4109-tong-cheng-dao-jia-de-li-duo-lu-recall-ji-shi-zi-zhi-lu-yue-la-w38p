"""门店停业、高峰缩圈、通勤 ETA 估算与策略指纹缓存失效引擎（TRAP-54）。"""

from __future__ import annotations

import threading

from local_service_dispatch.core.dispatch_db import compute_digest, parse_utc_iso
from local_service_dispatch.radius_sla_filter.contracts import (
    CacheTelemetry,
    RadiusEligibilityDecision,
    SlaPolicyConfig,
    StoreOperatingRule,
)


def compute_effective_surge_radius(
    base_radius_km: float,
    surge_level: float,
    shrink_per_unit: float,
    min_radius_km: float,
) -> float:
    """按高峰供需紧张度动态收缩有效服务半径，防止高峰远程派单导致集体超时。"""
    clamped_surge = max(0.0, min(3.0, float(surge_level)))
    shrink_factor = max(0.25, 1.0 - clamped_surge * max(0.0, shrink_per_unit))
    shrunk = base_radius_km * shrink_factor
    return max(min(base_radius_km, min_radius_km), shrunk)


def estimate_travel_eta_minutes(
    distance_km: float,
    appointment_hour_utc: int,
    policy: SlaPolicyConfig,
    surge_level: float,
) -> float:
    """结合球面道路折算系数、高峰拥堵倍率与派单准备时长估算上门 ETA（分钟）。"""
    road_circuity_factor = 1.24
    road_km = max(0.0, float(distance_km)) * road_circuity_factor
    traffic_mult = policy.peak_traffic_multiplier if appointment_hour_utc in policy.peak_hours_utc else 1.0
    surge_mult = 1.0 + 0.12 * max(0.0, min(3.0, float(surge_level)))
    speed_kmph = max(6.0, policy.base_speed_kmph / (traffic_mult * surge_mult))
    travel_min = (road_km / speed_kmph) * 60.0
    return policy.dispatch_overhead_min + travel_min


def build_composite_policy_fingerprint(
    policy: SlaPolicyConfig,
    stores: dict[str, StoreOperatingRule],
    roster_checksum: str,
    license_checksum: str,
    identity_checksum: str | None = None,
) -> str:
    """TRAP-54: 构造覆盖 SLA 策略、门店停业状态、排班校验和、资质校验和与
    身份别名归属校验和的复合指纹。

    任何上游策略修改、门店停业切换、技师封禁、资质吊销或身份归属更新都会改变
    指纹，确保缓存强制失效。
    """
    store_payload = [stores[sid].to_dict() for sid in sorted(stores)]
    return compute_digest(
        {
            "policy": policy.to_dict(),
            "stores": store_payload,
            "roster_checksum": roster_checksum,
            "license_checksum": license_checksum,
            "identity_checksum": identity_checksum or "identity-unbound",
        },
        length=20,
    )


class PolicyFingerprintedCacheFilter:
    """带复合策略指纹自动失效机制的门店/半径/SLA 资格过滤器（TRAP-54）。"""

    def __init__(
        self,
        policy: SlaPolicyConfig,
        stores: dict[str, StoreOperatingRule],
    ) -> None:
        self._lock = threading.RLock()
        self._policy = policy
        self._stores: dict[str, StoreOperatingRule] = dict(stores)
        self._cache: dict[tuple[str, str, str, str, float, float], RadiusEligibilityDecision] = {}
        self._active_fingerprint: str = ""
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    def update_policy(self, policy: SlaPolicyConfig) -> None:
        """热更新 SLA 参数（下一次评估因指纹变化自动清空旧缓存）。"""
        with self._lock:
            self._policy = policy

    def update_store(self, store: StoreOperatingRule) -> None:
        """热更新门店营业状态或服务半径上限。"""
        with self._lock:
            self._stores[store.store_id] = store

    def current_fingerprint(
        self,
        roster_checksum: str,
        license_checksum: str,
        identity_checksum: str | None = None,
    ) -> str:
        """计算当前全链路策略与上下游状态的复合指纹。"""
        with self._lock:
            return build_composite_policy_fingerprint(
                policy=self._policy,
                stores=self._stores,
                roster_checksum=roster_checksum,
                license_checksum=license_checksum,
                identity_checksum=identity_checksum,
            )

    def _sync_cache_epoch(self, fingerprint: str) -> None:
        """TRAP-54: 若复合策略指纹与缓存纪元不一致，立即失效并清空全部历史判定缓存。"""
        if self._active_fingerprint and self._active_fingerprint != fingerprint:
            self._cache.clear()
            self._invalidations += 1
        self._active_fingerprint = fingerprint

    def evaluate_candidate(
        self,
        tech_id: str,
        store_id: str,
        service_category: str,
        distance_km: float,
        appointment_at: str,
        surge_level: float,
        roster_checksum: str,
        license_checksum: str,
        identity_checksum: str | None = None,
    ) -> RadiusEligibilityDecision:
        """执行门店营业、半径收缩与通勤 SLA 过滤，并使用策略指纹保护缓存一致性。"""
        appt_dt = parse_utc_iso(appointment_at)
        hour_utc = appt_dt.hour
        rounded_dist = round(float(distance_km), 3)
        rounded_surge = round(float(surge_level), 2)

        with self._lock:
            fingerprint = build_composite_policy_fingerprint(
                policy=self._policy,
                stores=self._stores,
                roster_checksum=roster_checksum,
                license_checksum=license_checksum,
                identity_checksum=identity_checksum,
            )
            self._sync_cache_epoch(fingerprint)
            cache_key = (
                fingerprint,
                tech_id,
                store_id,
                f"{service_category}@{hour_utc}",
                rounded_dist,
                rounded_surge,
            )
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._hits += 1
                return RadiusEligibilityDecision(
                    tech_id=cached.tech_id,
                    store_id=cached.store_id,
                    eligible=cached.eligible,
                    reject_reason=cached.reject_reason,
                    distance_km=cached.distance_km,
                    effective_radius_km=cached.effective_radius_km,
                    estimated_eta_min=cached.estimated_eta_min,
                    max_eta_min=cached.max_eta_min,
                    eta_headroom_ratio=cached.eta_headroom_ratio,
                    policy_fingerprint=fingerprint,
                    from_cache=True,
                )

            self._misses += 1
            decision = self._compute_decision(
                tech_id=tech_id,
                store_id=store_id,
                service_category=service_category,
                distance_km=rounded_dist,
                hour_utc=hour_utc,
                surge_level=rounded_surge,
                fingerprint=fingerprint,
            )
            self._cache[cache_key] = decision
            return decision

    def _compute_decision(
        self,
        tech_id: str,
        store_id: str,
        service_category: str,
        distance_km: float,
        hour_utc: int,
        surge_level: float,
        fingerprint: str,
    ) -> RadiusEligibilityDecision:
        store = self._stores.get(store_id)
        if store is None:
            return RadiusEligibilityDecision(
                tech_id=tech_id,
                store_id=store_id,
                eligible=False,
                reject_reason="unknown_service_store",
                distance_km=distance_km,
                effective_radius_km=0.0,
                estimated_eta_min=0.0,
                max_eta_min=self._policy.default_max_eta_min,
                eta_headroom_ratio=0.0,
                policy_fingerprint=fingerprint,
                from_cache=False,
            )

        base_radius = min(store.max_service_radius_km, self._policy.default_max_radius_km)
        eff_radius = compute_effective_surge_radius(
            base_radius_km=base_radius,
            surge_level=surge_level,
            shrink_per_unit=self._policy.surge_radius_shrink_per_unit,
            min_radius_km=self._policy.min_surge_radius_km,
        )
        max_eta = min(store.max_eta_min, self._policy.default_max_eta_min)
        est_eta = estimate_travel_eta_minutes(
            distance_km=distance_km,
            appointment_hour_utc=hour_utc,
            policy=self._policy,
            surge_level=surge_level,
        )

        reject_reason: str | None = None
        if store.status != "open":
            reject_reason = f"store_closed:{store.status}"
        elif not (store.open_hour_utc <= hour_utc < store.close_hour_utc):
            reject_reason = "store_outside_operating_hours"
        elif service_category and store.service_categories and service_category not in store.service_categories:
            reject_reason = "store_category_unsupported"
        elif distance_km > eff_radius:
            reject_reason = "exceeds_surge_radius_limit"
        elif est_eta > max_eta:
            reject_reason = "exceeds_travel_eta_sla"

        headroom = 0.0 if reject_reason is not None else max(0.0, (max_eta - est_eta) / max(max_eta, 1.0))
        return RadiusEligibilityDecision(
            tech_id=tech_id,
            store_id=store_id,
            eligible=(reject_reason is None),
            reject_reason=reject_reason,
            distance_km=distance_km,
            effective_radius_km=eff_radius,
            estimated_eta_min=est_eta,
            max_eta_min=max_eta,
            eta_headroom_ratio=headroom,
            policy_fingerprint=fingerprint,
            from_cache=False,
        )

    def telemetry(
        self,
        roster_checksum: str,
        license_checksum: str,
        identity_checksum: str | None = None,
    ) -> CacheTelemetry:
        """导出缓存命中、未命中与策略指纹失效统计。"""
        with self._lock:
            fp = build_composite_policy_fingerprint(
                policy=self._policy,
                stores=self._stores,
                roster_checksum=roster_checksum,
                license_checksum=license_checksum,
                identity_checksum=identity_checksum,
            )
            return CacheTelemetry(
                active_fingerprint=fp,
                hits=self._hits,
                misses=self._misses,
                invalidations=self._invalidations,
                entry_count=len(self._cache),
            )
