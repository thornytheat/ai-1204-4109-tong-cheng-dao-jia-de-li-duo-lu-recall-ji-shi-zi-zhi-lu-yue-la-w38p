"""地理网格定位模块数据契约定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class GeoPoint:
    """WGS-84 经纬度坐标点。"""

    lat: float
    lon: float

    def to_dict(self) -> dict[str, float]:
        return {"lat": round(self.lat, 6), "lon": round(self.lon, 6)}


@dataclass(frozen=True)
class CityServiceZone:
    """经过历史订单分布校准的城市到家服务网格边界与离群阈值。"""

    city_code: str
    city_name: str
    center_lat: float
    center_lon: float
    min_lat: float
    max_lat: float
    min_lon: float
    max_lon: float
    max_zone_radius_km: float
    calibrated_std_km: float = 8.5
    ood_z_threshold: float = 3.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CityServiceZone:
        return cls(
            city_code=str(raw["city_code"]).upper(),
            city_name=str(raw["city_name"]),
            center_lat=float(raw["center_lat"]),
            center_lon=float(raw["center_lon"]),
            min_lat=float(raw["min_lat"]),
            max_lat=float(raw["max_lat"]),
            min_lon=float(raw["min_lon"]),
            max_lon=float(raw["max_lon"]),
            max_zone_radius_km=float(raw["max_zone_radius_km"]),
            calibrated_std_km=float(raw.get("calibrated_std_km", 8.5)),
            ood_z_threshold=float(raw.get("ood_z_threshold", 3.0)),
        )


@dataclass(frozen=True)
class GridCellToken:
    """基于 Base32 Geohash 编码的网格单元及相邻八邻域令牌。"""

    center_code: str
    precision: int
    ring_codes: tuple[str, ...]
    lat_span_deg: float
    lon_span_deg: float


@dataclass(frozen=True)
class ServiceBranchNode:
    """带地理坐标的服务网点或驻点技师节点。"""

    node_id: str
    store_id: str
    city_code: str
    lat: float
    lon: float
    service_categories: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class LocatedBranchHit:
    """通过网格粗筛并完成 Haversine 球面测距的候选网点命中结果。"""

    node_id: str
    store_id: str
    city_code: str
    grid_code: str
    distance_km: float
    in_primary_ring: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "store_id": self.store_id,
            "city_code": self.city_code,
            "grid_code": self.grid_code,
            "distance_km": round(self.distance_km, 4),
            "in_primary_ring": self.in_primary_ring,
        }


@dataclass(frozen=True)
class GeoLocatorReport:
    """单次地理定位与服务区 OOD 校准校验输出报告。"""

    city_code: str
    customer_point: GeoPoint
    in_service_zone: bool
    ood_reason: str | None
    centroid_distance_km: float | None
    ood_z_score: float | None
    grid_token: GridCellToken | None
    located_hits: tuple[LocatedBranchHit, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "city_code": self.city_code,
            "customer_point": self.customer_point.to_dict(),
            "in_service_zone": self.in_service_zone,
            "ood_reason": self.ood_reason,
            "centroid_distance_km": (
                None if self.centroid_distance_km is None else round(self.centroid_distance_km, 4)
            ),
            "ood_z_score": None if self.ood_z_score is None else round(self.ood_z_score, 4),
            "grid_code": None if self.grid_token is None else self.grid_token.center_code,
            "ring_size": 0 if self.grid_token is None else len(self.grid_token.ring_codes),
            "located_hits": [hit.to_dict() for hit in self.located_hits],
        }
