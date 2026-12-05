"""门店停业规则、通勤 SLA 参数与策略指纹缓存判定契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class StoreOperatingRule:
    """服务网点营业状态、覆盖半径上限与通勤时效约束。"""

    store_id: str
    store_name: str
    city_code: str
    status: str
    max_service_radius_km: float
    max_eta_min: float
    service_categories: tuple[str, ...] = field(default_factory=tuple)
    open_hour_utc: int = 0
    close_hour_utc: int = 16

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StoreOperatingRule:
        return cls(
            store_id=str(raw["store_id"]),
            store_name=str(raw["store_name"]),
            city_code=str(raw["city_code"]).upper(),
            status=str(raw.get("status", "open")),
            max_service_radius_km=float(raw.get("max_service_radius_km", 12.0)),
            max_eta_min=float(raw.get("max_eta_min", 55.0)),
            service_categories=tuple(str(item) for item in raw.get("service_categories", ())),
            open_hour_utc=int(raw.get("open_hour_utc", 0)),
            close_hour_utc=int(raw.get("close_hour_utc", 16)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_id": self.store_id,
            "store_name": self.store_name,
            "city_code": self.city_code,
            "status": self.status,
            "max_service_radius_km": self.max_service_radius_km,
            "max_eta_min": self.max_eta_min,
            "service_categories": list(self.service_categories),
            "open_hour_utc": self.open_hour_utc,
            "close_hour_utc": self.close_hour_utc,
        }


@dataclass(frozen=True)
class SlaPolicyConfig:
    """同城到家通勤 ETA 估算与高峰动态缩圈策略参数。"""

    policy_version: str = "sla-2026.12-r1"
    base_speed_kmph: float = 24.0
    dispatch_overhead_min: float = 8.0
    default_max_radius_km: float = 12.0
    default_max_eta_min: float = 55.0
    peak_hours_utc: tuple[int, ...] = (1, 2, 3, 10, 11, 12)
    peak_traffic_multiplier: float = 1.35
    surge_radius_shrink_per_unit: float = 0.18
    min_surge_radius_km: float = 3.5

    @classmethod
    def from_dict(cls, raw: dict[str, Any], policy_version: str = "sla-2026.12-r1") -> SlaPolicyConfig:
        return cls(
            policy_version=str(raw.get("policy_version", policy_version)),
            base_speed_kmph=float(raw.get("base_speed_kmph", 24.0)),
            dispatch_overhead_min=float(raw.get("dispatch_overhead_min", 8.0)),
            default_max_radius_km=float(raw.get("default_max_radius_km", 12.0)),
            default_max_eta_min=float(raw.get("default_max_eta_min", 55.0)),
            peak_hours_utc=tuple(int(h) for h in raw.get("peak_hours_utc", (1, 2, 3, 10, 11, 12))),
            peak_traffic_multiplier=float(raw.get("peak_traffic_multiplier", 1.35)),
            surge_radius_shrink_per_unit=float(raw.get("surge_radius_shrink_per_unit", 0.18)),
            min_surge_radius_km=float(raw.get("min_surge_radius_km", 3.5)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_version": self.policy_version,
            "base_speed_kmph": self.base_speed_kmph,
            "dispatch_overhead_min": self.dispatch_overhead_min,
            "default_max_radius_km": self.default_max_radius_km,
            "default_max_eta_min": self.default_max_eta_min,
            "peak_hours_utc": list(self.peak_hours_utc),
            "peak_traffic_multiplier": self.peak_traffic_multiplier,
            "surge_radius_shrink_per_unit": self.surge_radius_shrink_per_unit,
            "min_surge_radius_km": self.min_surge_radius_km,
        }


@dataclass(frozen=True)
class RadiusEligibilityDecision:
    """单条候选的门店营业、超距缩圈与通勤时效判定结果。"""

    tech_id: str
    store_id: str
    eligible: bool
    reject_reason: str | None
    distance_km: float
    effective_radius_km: float
    estimated_eta_min: float
    max_eta_min: float
    eta_headroom_ratio: float
    policy_fingerprint: str
    from_cache: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "tech_id": self.tech_id,
            "store_id": self.store_id,
            "eligible": self.eligible,
            "reject_reason": self.reject_reason,
            "distance_km": round(self.distance_km, 4),
            "effective_radius_km": round(self.effective_radius_km, 4),
            "estimated_eta_min": round(self.estimated_eta_min, 2),
            "max_eta_min": round(self.max_eta_min, 2),
            "eta_headroom_ratio": round(self.eta_headroom_ratio, 4),
            "policy_fingerprint": self.policy_fingerprint,
            "from_cache": self.from_cache,
        }


@dataclass(frozen=True)
class CacheTelemetry:
    """策略指纹缓存命中、失效与当前指纹遥测。"""

    active_fingerprint: str
    hits: int
    misses: int
    invalidations: int
    entry_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_fingerprint": self.active_fingerprint,
            "hits": self.hits,
            "misses": self.misses,
            "invalidations": self.invalidations,
            "entry_count": self.entry_count,
        }


@dataclass(frozen=True)
class RadiusFilterSummary:
    """批量半径与 SLA 过滤汇总。"""

    policy_fingerprint: str
    decisions: dict[str, RadiusEligibilityDecision]
    telemetry: CacheTelemetry
