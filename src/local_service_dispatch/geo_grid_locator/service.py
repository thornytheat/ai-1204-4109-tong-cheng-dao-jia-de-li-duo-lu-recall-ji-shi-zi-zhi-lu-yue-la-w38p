"""地理网格定位与城市服务区 OOD 拒绝门面服务。"""

from __future__ import annotations

from typing import Iterable

from local_service_dispatch.core.dispatch_db import OutOfServiceZoneError
from local_service_dispatch.geo_grid_locator.contracts import (
    CityServiceZone,
    GeoLocatorReport,
    GeoPoint,
    ServiceBranchNode,
)
from local_service_dispatch.geo_grid_locator.haversine_grid import (
    build_grid_ring,
    evaluate_service_zone_ood,
    haversine_km,
    rank_nodes_by_geo_grid,
)


class GeoGridLocatorService:
    """负责城市服务区校准检查、Geohash 九宫格扩展与候选网点球面测距。"""

    def __init__(
        self,
        city_zones: Iterable[CityServiceZone],
        grid_precision: int = 5,
        max_search_km: float = 25.0,
    ) -> None:
        self._zones: dict[str, CityServiceZone] = {
            zone.city_code.upper(): zone for zone in city_zones
        }
        self.grid_precision = grid_precision
        self.max_search_km = max_search_km

    def get_zone(self, city_code: str) -> CityServiceZone | None:
        """查询指定城市的校准服务区定义。"""
        return self._zones.get(city_code.upper())

    def measure_distance_km(self, point_a: GeoPoint, point_b: GeoPoint) -> float:
        """对外暴露 Haversine 球面测距（千米）。"""
        return haversine_km(point_a.lat, point_a.lon, point_b.lat, point_b.lon)

    def locate_candidates(
        self,
        city_code: str,
        customer_point: GeoPoint,
        nodes: list[ServiceBranchNode],
        service_category: str,
        raise_on_ood: bool = False,
    ) -> GeoLocatorReport:
        """执行服务区 OOD 拦截与同城候选节点地理召回。"""
        normalized_city = city_code.upper()
        zone = self._zones.get(normalized_city)
        in_zone, ood_reason, centroid_dist, z_score = evaluate_service_zone_ood(
            customer_point,
            zone,
        )
        if not in_zone:
            if raise_on_ood:
                raise OutOfServiceZoneError(
                    f"Customer point {customer_point.to_dict()} rejected for {normalized_city}: {ood_reason}"
                )
            return GeoLocatorReport(
                city_code=normalized_city,
                customer_point=customer_point,
                in_service_zone=False,
                ood_reason=ood_reason,
                centroid_distance_km=centroid_dist,
                ood_z_score=z_score,
                grid_token=None,
                located_hits=(),
            )

        grid_token = build_grid_ring(
            customer_point.lat,
            customer_point.lon,
            precision=self.grid_precision,
        )
        located_hits = rank_nodes_by_geo_grid(
            customer_point=customer_point,
            city_code=normalized_city,
            grid_token=grid_token,
            nodes=nodes,
            service_category=service_category,
            max_search_km=self.max_search_km,
        )
        return GeoLocatorReport(
            city_code=normalized_city,
            customer_point=customer_point,
            in_service_zone=True,
            ood_reason=None,
            centroid_distance_km=centroid_dist,
            ood_z_score=z_score,
            grid_token=grid_token,
            located_hits=tuple(located_hits),
        )
