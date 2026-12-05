"""M1 geo_grid_locator 单元测试（覆盖 TRAP-44 服务区 OOD 坐标拦截）。"""

from __future__ import annotations

import math
import unittest

from local_service_dispatch.core.dispatch_db import OutOfServiceZoneError
from local_service_dispatch.geo_grid_locator.contracts import (
    CityServiceZone,
    GeoPoint,
    ServiceBranchNode,
)
from local_service_dispatch.geo_grid_locator.haversine_grid import (
    build_grid_ring,
    decode_grid_bounds,
    encode_grid_cell,
    haversine_km,
)
from local_service_dispatch.geo_grid_locator.service import GeoGridLocatorService


def _beijing_zone() -> CityServiceZone:
    return CityServiceZone(
        city_code="BJ",
        city_name="北京城区到家网格",
        center_lat=39.9219,
        center_lon=116.4435,
        min_lat=39.7500,
        max_lat=40.1200,
        min_lon=116.1800,
        max_lon=116.6800,
        max_zone_radius_km=28.0,
        calibrated_std_km=9.5,
        ood_z_threshold=3.0,
    )


class TestGeoGridLocator(unittest.TestCase):
    def setUp(self) -> None:
        self.service = GeoGridLocatorService([_beijing_zone()], grid_precision=5, max_search_km=25.0)
        self.nodes = [
            ServiceBranchNode("TECH-1", "ST-1", "BJ", 39.9012, 116.4581, ("ac_repair",)),
            ServiceBranchNode("TECH-2", "ST-2", "BJ", 39.9788, 116.4725, ("ac_repair",)),
            ServiceBranchNode("TECH-3", "ST-3", "SH", 31.2240, 121.5190, ("ac_repair",)),
        ]

    def test_haversine_distance_matches_known_beijing_span(self) -> None:
        dist = haversine_km(39.9042, 116.4074, 39.9924, 116.4809)
        self.assertGreater(dist, 10.5)
        self.assertLess(dist, 12.5)
        self.assertAlmostEqual(haversine_km(39.9, 116.4, 39.9, 116.4), 0.0, places=6)

    def test_geohash_encode_decode_and_nine_cell_ring(self) -> None:
        code, lat_span, lon_span = encode_grid_cell(39.9135, 116.4622, precision=5)
        self.assertEqual(len(code), 5)
        self.assertGreater(lat_span, 0.0)
        self.assertGreater(lon_span, 0.0)
        lat_min, lat_max, lon_min, lon_max = decode_grid_bounds(code)
        self.assertTrue(lat_min <= 39.9135 <= lat_max)
        self.assertTrue(lon_min <= 116.4622 <= lon_max)
        token = build_grid_ring(39.9135, 116.4622, precision=5)
        self.assertIn(code, token.ring_codes)
        self.assertEqual(len(token.ring_codes), 9)

    def test_trap44_rejects_ood_coordinates_outside_calibrated_zone(self) -> None:
        """TRAP-44: 坐标漂移至已校准北京服务网格外时必须明确拒绝，不得强行外推最近网点。"""
        ood_point = GeoPoint(lat=39.5120, lon=116.7250)
        report = self.service.locate_candidates("BJ", ood_point, self.nodes, "ac_repair")
        self.assertFalse(report.in_service_zone)
        self.assertEqual(report.ood_reason, "ood_outside_calibrated_bbox")
        self.assertEqual(len(report.located_hits), 0)
        self.assertIsNotNone(report.ood_z_score)
        self.assertGreater(report.ood_z_score or 0.0, 3.0)

        with self.assertRaises(OutOfServiceZoneError):
            self.service.locate_candidates(
                "BJ", ood_point, self.nodes, "ac_repair", raise_on_ood=True
            )

    def test_trap44_rejects_nan_and_null_island_coordinates(self) -> None:
        """TRAP-44: NaN 与 (0, 0) 零岛脏坐标必须在测距前被拦截。"""
        nan_report = self.service.locate_candidates(
            "BJ", GeoPoint(lat=math.nan, lon=116.45), self.nodes, "ac_repair"
        )
        self.assertFalse(nan_report.in_service_zone)
        self.assertEqual(nan_report.ood_reason, "non_finite_coordinate")

        null_report = self.service.locate_candidates(
            "BJ", GeoPoint(lat=0.0, lon=0.0), self.nodes, "ac_repair"
        )
        self.assertFalse(null_report.in_service_zone)
        self.assertEqual(null_report.ood_reason, "null_island_coordinate")

    def test_rejects_unconfigured_city_code(self) -> None:
        report = self.service.locate_candidates(
            "CD", GeoPoint(lat=30.6586, lon=104.0648), self.nodes, "ac_repair"
        )
        self.assertFalse(report.in_service_zone)
        self.assertEqual(report.ood_reason, "unconfigured_city_zone")

    def test_locates_same_city_candidates_sorted_by_distance(self) -> None:
        report = self.service.locate_candidates(
            "BJ", GeoPoint(lat=39.9135, lon=116.4622), self.nodes, "ac_repair"
        )
        self.assertTrue(report.in_service_zone)
        self.assertIsNone(report.ood_reason)
        self.assertEqual([h.node_id for h in report.located_hits], ["TECH-1", "TECH-2"])
        self.assertTrue(report.located_hits[0].in_primary_ring)
        self.assertLess(report.located_hits[0].distance_km, report.located_hits[1].distance_km)


if __name__ == "__main__":
    unittest.main()
