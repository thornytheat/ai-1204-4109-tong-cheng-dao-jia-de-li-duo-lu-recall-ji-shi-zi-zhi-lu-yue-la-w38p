"""Haversine 球面距离、Base32 地理网格编码与城市服务区 OOD 离群拒绝算法（TRAP-44）。"""

from __future__ import annotations

import math

from local_service_dispatch.geo_grid_locator.contracts import (
    CityServiceZone,
    GeoPoint,
    GridCellToken,
    LocatedBranchHit,
    ServiceBranchNode,
)

EARTH_MEAN_RADIUS_KM = 6371.0088
GEOHASH_BASE32 = "0123456789bcdefghjkmnpqrstuvwxyz"
_BASE32_DECODE = {ch: idx for idx, ch in enumerate(GEOHASH_BASE32)}


def validate_wgs84_coordinate(point: GeoPoint) -> tuple[bool, str | None]:
    """检查经纬度是否为有限数值且落在 WGS-84 合法范围。"""
    if not (math.isfinite(point.lat) and math.isfinite(point.lon)):
        return False, "non_finite_coordinate"
    if not (-90.0 <= point.lat <= 90.0):
        return False, "latitude_out_of_range"
    if not (-180.0 <= point.lon <= 180.0):
        return False, "longitude_out_of_range"
    if abs(point.lat) < 1e-7 and abs(point.lon) < 1e-7:
        return False, "null_island_coordinate"
    return True, None


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """使用数值稳定的 Haversine 公式计算两点间球面大圆距离（千米）。"""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lam = math.radians(lon2 - lon1)
    sin_half_phi = math.sin(delta_phi * 0.5)
    sin_half_lam = math.sin(delta_lam * 0.5)
    chord_sq = sin_half_phi * sin_half_phi + math.cos(phi1) * math.cos(phi2) * sin_half_lam * sin_half_lam
    clamped = min(1.0, max(0.0, chord_sq))
    central_angle = 2.0 * math.atan2(math.sqrt(clamped), math.sqrt(max(0.0, 1.0 - clamped)))
    return EARTH_MEAN_RADIUS_KM * central_angle


def encode_grid_cell(lat: float, lon: float, precision: int = 5) -> tuple[str, float, float]:
    """将 WGS-84 坐标编码为指定精度的 Base32 地理网格码，并返回单元格经纬度跨度。"""
    if precision < 1 or precision > 9:
        raise ValueError("Grid precision must be between 1 and 9")
    lat_min, lat_max = -90.0, 90.0
    lon_min, lon_max = -180.0, 180.0
    is_lon_bit = True
    bit_cursor = 0
    char_bits = 0
    encoded: list[str] = []

    while len(encoded) < precision:
        if is_lon_bit:
            mid = (lon_min + lon_max) * 0.5
            if lon >= mid:
                char_bits = (char_bits << 1) | 1
                lon_min = mid
            else:
                char_bits = char_bits << 1
                lon_max = mid
        else:
            mid = (lat_min + lat_max) * 0.5
            if lat >= mid:
                char_bits = (char_bits << 1) | 1
                lat_min = mid
            else:
                char_bits = char_bits << 1
                lat_max = mid
        is_lon_bit = not is_lon_bit
        bit_cursor += 1
        if bit_cursor == 5:
            encoded.append(GEOHASH_BASE32[char_bits])
            bit_cursor = 0
            char_bits = 0

    return "".join(encoded), (lat_max - lat_min), (lon_max - lon_min)


def decode_grid_bounds(code: str) -> tuple[float, float, float, float]:
    """将 Base32 地理网格码反向解码为 (min_lat, max_lat, min_lon, max_lon)。"""
    lat_min, lat_max = -90.0, 90.0
    lon_min, lon_max = -180.0, 180.0
    is_lon_bit = True
    for ch in code:
        if ch not in _BASE32_DECODE:
            raise ValueError(f"Unsupported geohash character: {ch}")
        val = _BASE32_DECODE[ch]
        for shift in (4, 3, 2, 1, 0):
            bit = (val >> shift) & 1
            if is_lon_bit:
                mid = (lon_min + lon_max) * 0.5
                if bit:
                    lon_min = mid
                else:
                    lon_max = mid
            else:
                mid = (lat_min + lat_max) * 0.5
                if bit:
                    lat_min = mid
                else:
                    lat_max = mid
            is_lon_bit = not is_lon_bit
    return lat_min, lat_max, lon_min, lon_max


def build_grid_ring(lat: float, lon: float, precision: int = 5) -> GridCellToken:
    """生成中心网格单元及其 8 个邻接网格，避免跨网格边界漏召回。"""
    center_code, lat_span, lon_span = encode_grid_cell(lat, lon, precision=precision)
    lat_min, lat_max, lon_min, lon_max = decode_grid_bounds(center_code)
    center_lat = (lat_min + lat_max) * 0.5
    center_lon = (lon_min + lon_max) * 0.5

    neighbors: set[str] = {center_code}
    for d_lat in (-1, 0, 1):
        for d_lon in (-1, 0, 1):
            n_lat = min(89.999999, max(-89.999999, center_lat + d_lat * lat_span))
            n_lon = center_lon + d_lon * lon_span
            if n_lon > 180.0:
                n_lon -= 360.0
            elif n_lon < -180.0:
                n_lon += 360.0
            n_code, _, _ = encode_grid_cell(n_lat, n_lon, precision=precision)
            neighbors.add(n_code)

    return GridCellToken(
        center_code=center_code,
        precision=precision,
        ring_codes=tuple(sorted(neighbors)),
        lat_span_deg=lat_span,
        lon_span_deg=lon_span,
    )


def evaluate_service_zone_ood(
    point: GeoPoint,
    zone: CityServiceZone | None,
) -> tuple[bool, str | None, float | None, float | None]:
    """TRAP-44: 基于校准城市服务网格与径向 z-score 的 OOD 坐标拒绝判定。

    拒绝条件：
    1. 非法或零岛坐标；
    2. 未配置服务区城市；
    3. 坐标越出校准经纬度包围盒；
    4. 到城区质心的 Haversine 距离超过 max_zone_radius_km 或标准化径向 z-score 超过 ood_z_threshold。
    """
    valid, invalid_reason = validate_wgs84_coordinate(point)
    if not valid:
        return False, invalid_reason, None, None
    if zone is None:
        return False, "unconfigured_city_zone", None, None

    centroid_dist = haversine_km(point.lat, point.lon, zone.center_lat, zone.center_lon)
    std_km = max(zone.calibrated_std_km, 0.5)
    radial_z = centroid_dist / std_km

    if not (zone.min_lat <= point.lat <= zone.max_lat and zone.min_lon <= point.lon <= zone.max_lon):
        return False, "ood_outside_calibrated_bbox", centroid_dist, radial_z
    if centroid_dist > zone.max_zone_radius_km:
        return False, "ood_exceeds_service_zone_radius", centroid_dist, radial_z
    if radial_z > zone.ood_z_threshold:
        return False, "ood_radial_z_score_rejected", centroid_dist, radial_z

    return True, None, centroid_dist, radial_z


def rank_nodes_by_geo_grid(
    customer_point: GeoPoint,
    city_code: str,
    grid_token: GridCellToken,
    nodes: list[ServiceBranchNode],
    service_category: str,
    max_search_km: float = 25.0,
) -> list[LocatedBranchHit]:
    """对同城同品类服务节点计算 Haversine 距离并标记是否落入主九宫格。"""
    ring_set = set(grid_token.ring_codes)
    normalized_city = city_code.upper()
    hits: list[LocatedBranchHit] = []

    for node in nodes:
        if node.city_code.upper() != normalized_city:
            continue
        if service_category and node.service_categories and service_category not in node.service_categories:
            continue
        node_point = GeoPoint(lat=node.lat, lon=node.lon)
        valid_node, _ = validate_wgs84_coordinate(node_point)
        if not valid_node:
            continue
        dist_km = haversine_km(customer_point.lat, customer_point.lon, node.lat, node.lon)
        if dist_km > max_search_km:
            continue
        node_grid, _, _ = encode_grid_cell(node.lat, node.lon, precision=grid_token.precision)
        hits.append(
            LocatedBranchHit(
                node_id=node.node_id,
                store_id=node.store_id,
                city_code=normalized_city,
                grid_code=node_grid,
                distance_km=dist_km,
                in_primary_ring=node_grid in ring_set,
            )
        )

    hits.sort(key=lambda item: (item.distance_km, item.node_id))
    return hits
