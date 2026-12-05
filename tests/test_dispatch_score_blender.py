"""M6 dispatch_score_blender 单元测试（覆盖 TRAP-43 零可预约与空相关集指标分母安全）。"""

from __future__ import annotations

import math
import unittest

from local_service_dispatch.dispatch_score_blender.bookable_ranker import (
    compute_roster_slack_score,
    evaluate_dispatch_metrics_safe,
    score_bookable_candidates,
)
from local_service_dispatch.dispatch_score_blender.contracts import BlendWeights


class TestDispatchScoreBlender(unittest.TestCase):
    def test_trap43_zero_bookable_metrics_avoid_zero_division_and_fake_precision(self) -> None:
        """TRAP-43: 当全部技师被封禁/无证导致零可预约时，precision 必须为 None 而非除零或伪造 1.0。"""
        metrics = evaluate_dispatch_metrics_safe(
            ranked_tech_ids=[],
            relevant_tech_ids=("TECH-1", "TECH-2"),
            total_recalled_count=4,
            top_k=5,
        )
        self.assertEqual(metrics.metric_status, "zero_bookable")
        self.assertEqual(metrics.bookable_count, 0)
        self.assertEqual(metrics.relevant_count, 2)
        self.assertIsNone(metrics.precision_at_k)
        self.assertEqual(metrics.recall_at_k, 0.0)
        self.assertEqual(metrics.ndcg_at_k, 0.0)
        self.assertEqual(metrics.bookable_survival_rate, 0.0)

    def test_trap43_empty_relevant_set_returns_explicit_empty_relevant_status(self) -> None:
        """TRAP-43: 相关标注集为空时，precision/recall/ndcg 均置为 None 并显式标记 empty_relevant。"""
        metrics = evaluate_dispatch_metrics_safe(
            ranked_tech_ids=["TECH-1", "TECH-2"],
            relevant_tech_ids=(),
            total_recalled_count=3,
            top_k=5,
        )
        self.assertEqual(metrics.metric_status, "empty_relevant")
        self.assertIsNone(metrics.precision_at_k)
        self.assertIsNone(metrics.recall_at_k)
        self.assertIsNone(metrics.ndcg_at_k)
        self.assertAlmostEqual(metrics.bookable_survival_rate, 2.0 / 3.0, places=5)

    def test_trap43_empty_both_sets_returns_empty_both_without_nan(self) -> None:
        """TRAP-43: 可预约集与相关集均为空时不得产出 NaN 或 Inf。"""
        metrics = evaluate_dispatch_metrics_safe(
            ranked_tech_ids=[],
            relevant_tech_ids=[],
            total_recalled_count=0,
            top_k=5,
        )
        self.assertEqual(metrics.metric_status, "empty_both")
        self.assertIsNone(metrics.precision_at_k)
        self.assertIsNone(metrics.recall_at_k)
        self.assertIsNone(metrics.ndcg_at_k)
        self.assertTrue(math.isfinite(metrics.bookable_survival_rate))

    def test_valid_metrics_compute_exact_precision_recall_and_ndcg(self) -> None:
        metrics = evaluate_dispatch_metrics_safe(
            ranked_tech_ids=["T1", "T9", "T2"],
            relevant_tech_ids=("T1", "T2"),
            total_recalled_count=5,
            top_k=3,
        )
        self.assertEqual(metrics.metric_status, "ok")
        self.assertAlmostEqual(metrics.precision_at_k or 0.0, 2.0 / 3.0, places=5)
        self.assertAlmostEqual(metrics.recall_at_k or 0.0, 1.0, places=5)
        expected_dcg = 1.0 / math.log2(2.0) + 1.0 / math.log2(4.0)
        expected_idcg = 1.0 / math.log2(2.0) + 1.0 / math.log2(3.0)
        self.assertAlmostEqual(metrics.ndcg_at_k or 0.0, expected_dcg / expected_idcg, places=5)

    def test_score_bookable_candidates_orders_by_blended_score_and_respects_top_k(self) -> None:
        rows = [
            {
                "tech_id": "T-A",
                "tech_name": "甲技师",
                "store_id": "ST-1",
                "distance_km": 2.0,
                "estimated_eta_min": 18.0,
                "fused_recall_score": 0.90,
                "eta_headroom_ratio": 0.62,
                "base_cert_trust": 0.95,
                "trust_multiplier": 1.0,
                "slack_minutes": 180.0,
                "remaining_capacity": 2,
                "active_cert_id": "C-A",
                "matched_shift_id": "S-A",
            },
            {
                "tech_id": "T-B",
                "tech_name": "乙技师",
                "store_id": "ST-1",
                "distance_km": 4.5,
                "estimated_eta_min": 31.0,
                "fused_recall_score": 0.72,
                "eta_headroom_ratio": 0.35,
                "base_cert_trust": 0.85,
                "trust_multiplier": 0.72,
                "slack_minutes": 30.0,
                "remaining_capacity": 1,
                "active_cert_id": "C-B",
                "matched_shift_id": "S-B",
                "applied_embargo_level": "probation_cap",
            },
            {
                "tech_id": "T-C",
                "tech_name": "丙技师",
                "store_id": "ST-2",
                "distance_km": 3.0,
                "estimated_eta_min": 24.0,
                "fused_recall_score": 0.81,
                "eta_headroom_ratio": 0.50,
                "base_cert_trust": 0.90,
                "trust_multiplier": 1.0,
                "slack_minutes": 90.0,
                "remaining_capacity": 2,
                "active_cert_id": "C-C",
                "matched_shift_id": "S-C",
            },
        ]
        ranked = score_bookable_candidates(rows, BlendWeights(), top_k=2)
        self.assertEqual(len(ranked), 2)
        self.assertEqual([c.tech_id for c in ranked], ["T-A", "T-C"])
        self.assertEqual([c.rank for c in ranked], [1, 2])
        self.assertGreater(ranked[0].final_dispatch_score, ranked[1].final_dispatch_score)

    def test_roster_slack_score_is_bounded_between_zero_and_one(self) -> None:
        self.assertEqual(compute_roster_slack_score(0.0, 0), 0.0)
        self.assertEqual(compute_roster_slack_score(500.0, 10), 1.0)
        mid = compute_roster_slack_score(90.0, 1)
        self.assertAlmostEqual(mid, 0.5, places=4)


if __name__ == "__main__":
    unittest.main()
