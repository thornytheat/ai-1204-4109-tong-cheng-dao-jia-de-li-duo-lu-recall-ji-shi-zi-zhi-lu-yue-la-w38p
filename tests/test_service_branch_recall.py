"""M2 service_branch_recall 单元测试（覆盖 TRAP-50 多路异构分数校准与 RRF 融合）。"""

from __future__ import annotations

import unittest

from local_service_dispatch.geo_grid_locator.contracts import LocatedBranchHit
from local_service_dispatch.service_branch_recall.channel_calibrator import (
    compute_bayesian_rating_raw,
    compute_wilson_repeat_raw,
)
from local_service_dispatch.service_branch_recall.contracts import (
    ChannelWeights,
    TechnicianRecallProfile,
)
from local_service_dispatch.service_branch_recall.service import ServiceBranchRecallService


class TestServiceBranchRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.profiles = [
            TechnicianRecallProfile(
                tech_id="T-NEAR",
                tech_name="近距稳健技师",
                store_id="ST-1",
                city_code="BJ",
                lat=39.91,
                lon=116.46,
                skills=("ac_repair",),
                rating_avg=4.88,
                rating_count=260,
                repeat_orders=95,
                completed_orders=250,
            ),
            TechnicianRecallProfile(
                tech_id="T-LOWVOL-5STAR",
                tech_name="小样本满分技师",
                store_id="ST-1",
                city_code="BJ",
                lat=39.93,
                lon=116.47,
                skills=("ac_repair",),
                rating_avg=5.00,
                rating_count=2,
                repeat_orders=1,
                completed_orders=2,
            ),
            TechnicianRecallProfile(
                tech_id="T-FAR-LOYAL",
                tech_name="高复购中远技师",
                store_id="ST-2",
                city_code="BJ",
                lat=39.97,
                lon=116.48,
                skills=("ac_repair", "plumbing"),
                rating_avg=4.95,
                rating_count=340,
                repeat_orders=165,
                completed_orders=330,
            ),
        ]
        self.service = ServiceBranchRecallService(
            profiles=self.profiles,
            weights=ChannelWeights(proximity=0.45, rating=0.30, repeat_booking=0.25),
            rrf_k=45,
        )
        self.hits = [
            LocatedBranchHit("T-NEAR", "ST-1", "BJ", "wx4g0", 1.2, True),
            LocatedBranchHit("T-LOWVOL-5STAR", "ST-1", "BJ", "wx4g0", 3.1, True),
            LocatedBranchHit("T-FAR-LOYAL", "ST-2", "BJ", "wx4g2", 7.8, False),
        ]

    def test_bayesian_rating_shrinks_small_sample_five_star(self) -> None:
        small_sample = compute_bayesian_rating_raw(5.0, 2)
        mature_high = compute_bayesian_rating_raw(4.88, 260)
        self.assertGreater(mature_high, small_sample)

    def test_wilson_repeat_penalizes_low_order_count(self) -> None:
        tiny = compute_wilson_repeat_raw(1, 2)
        proven = compute_wilson_repeat_raw(165, 330)
        self.assertGreater(proven, tiny)
        self.assertEqual(compute_wilson_repeat_raw(0, 0), 0.0)

    def test_trap50_channel_calibration_is_invariant_to_linear_scale_inflation(self) -> None:
        """TRAP-50: 对某路通道原始分做 1000 倍量纲放大后，校准分与排名必须完全不变。"""
        base_cal, _ = self.service.calibrate_single_channel(
            "rating", [("A", 4.9), ("B", 4.7), ("C", 4.2)]
        )
        scaled_cal, _ = self.service.calibrate_single_channel(
            "rating", [("A", 4900.0), ("B", 4700.0), ("C", 4200.0)]
        )
        self.assertEqual([h.tech_id for h in base_cal], [h.tech_id for h in scaled_cal])
        for left, right in zip(base_cal, scaled_cal):
            self.assertAlmostEqual(left.calibrated_score, right.calibrated_score, places=6)
            self.assertTrue(0.0 <= left.calibrated_score <= 1.0)

    def test_trap50_heterogeneous_rrf_fusion_outputs_bounded_scores_and_ranks(self) -> None:
        """TRAP-50: 距离/评分/复购三路融合产出有界 [0, 1] 综合分与完整通道排名。"""
        bundle = self.service.recall_and_fuse("BJ", "ac_repair", self.hits)
        self.assertEqual(len(bundle.candidates), 3)
        for cand in bundle.candidates:
            self.assertTrue(0.0 <= cand.rrf_score <= 1.0)
            self.assertTrue(0.0 <= cand.calibrated_blend_score <= 1.0)
            self.assertTrue(0.0 <= cand.fused_score <= 1.0)
            self.assertEqual(set(cand.channel_ranks.keys()), {"proximity", "rating", "repeat_booking"})
        self.assertEqual(bundle.candidates[0].tech_id, "T-NEAR")

    def test_skill_category_filters_mismatched_profiles(self) -> None:
        bundle = self.service.recall_and_fuse("BJ", "plumbing", self.hits)
        self.assertEqual([c.tech_id for c in bundle.candidates], ["T-FAR-LOYAL"])

    def test_constant_channel_values_avoid_zero_std_division(self) -> None:
        cal_hits, diag = self.service.calibrate_single_channel(
            "proximity", [("A", 0.5), ("B", 0.5), ("C", 0.5)]
        )
        self.assertEqual(diag["std"], 0.0)
        self.assertEqual(len(cal_hits), 3)
        for item in cal_hits:
            self.assertTrue(0.0 <= item.calibrated_score <= 1.0)


if __name__ == "__main__":
    unittest.main()
