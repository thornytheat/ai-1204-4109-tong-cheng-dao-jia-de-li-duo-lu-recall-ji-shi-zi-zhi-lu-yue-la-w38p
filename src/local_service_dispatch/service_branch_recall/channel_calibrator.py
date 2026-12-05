"""距离/评分/复购三路异构通道分数校准与 RRF 融合算法（TRAP-50）。"""

from __future__ import annotations

import math

from local_service_dispatch.geo_grid_locator.contracts import LocatedBranchHit
from local_service_dispatch.service_branch_recall.contracts import (
    CalibratedChannelHit,
    ChannelWeights,
    FusedRecallCandidate,
    TechnicianRecallProfile,
)


def compute_proximity_raw(distance_km: float, in_primary_ring: bool, decay_km: float = 5.5) -> float:
    """将球面距离转为连续衰减相似度，并对主九宫格内节点施加温和加权。"""
    safe_dist = max(0.0, float(distance_km))
    base_decay = math.exp(-safe_dist / max(decay_km, 0.5))
    ring_bonus = 1.08 if in_primary_ring else 1.0
    return base_decay * ring_bonus


def compute_bayesian_rating_raw(
    rating_avg: float,
    rating_count: int,
    prior_mean: float = 4.65,
    prior_weight: float = 25.0,
) -> float:
    """使用贝叶斯收缩平滑服务评分，防止小样本 5.0 满分扭曲召回排序。"""
    clamped_avg = min(5.0, max(1.0, float(rating_avg)))
    count = max(0, int(rating_count))
    return (clamped_avg * count + prior_mean * prior_weight) / (count + prior_weight)


def compute_wilson_repeat_raw(
    repeat_orders: int,
    completed_orders: int,
    z_value: float = 1.645,
) -> float:
    """使用 Wilson 置信区间下界计算复购留存强度，抑制低单量偶发复购抖动。"""
    n = max(0, int(completed_orders))
    if n == 0:
        return 0.0
    k = min(n, max(0, int(repeat_orders)))
    p_hat = k / n
    z_sq = z_value * z_value
    denom = 1.0 + z_sq / n
    center = p_hat + z_sq / (2.0 * n)
    margin = z_value * math.sqrt((p_hat * (1.0 - p_hat) + z_sq / (4.0 * n)) / n)
    return max(0.0, (center - margin) / denom)


def calibrate_channel_scores(
    channel_name: str,
    raw_pairs: list[tuple[str, float]],
) -> tuple[list[CalibratedChannelHit], dict[str, float]]:
    """TRAP-50: 对单路异构原始指标进行 z-score Sigmoid + 排名百分位双重无量纲校准。

    严禁直接把距离千米数、5 分制评分、百分比复购率相加；统一映射到 [0, 1] 区间后参与融合。
    """
    if not raw_pairs:
        return [], {"count": 0.0, "mean": 0.0, "std": 0.0, "min": 0.0, "max": 0.0}

    ordered = sorted(raw_pairs, key=lambda pair: (-pair[1], pair[0]))
    values = [val for _, val in ordered]
    count = len(values)
    mean_val = sum(values) / count
    variance = sum((val - mean_val) ** 2 for val in values) / count
    std_val = math.sqrt(variance)

    hits: list[CalibratedChannelHit] = []
    for idx, (tech_id, raw_val) in enumerate(ordered, start=1):
        if std_val > 1e-9:
            z_norm = max(-8.0, min(8.0, (raw_val - mean_val) / std_val))
            sigmoid_score = 1.0 / (1.0 + math.exp(-z_norm))
        else:
            sigmoid_score = 0.5
        if count == 1:
            rank_pct = 1.0
        else:
            rank_pct = 1.0 - ((idx - 1) / (count - 1))
        calibrated = 0.65 * sigmoid_score + 0.35 * rank_pct
        hits.append(
            CalibratedChannelHit(
                channel_name=channel_name,
                tech_id=tech_id,
                raw_metric=raw_val,
                calibrated_score=calibrated,
                rank_pos=idx,
            )
        )

    diagnostics = {
        "count": float(count),
        "mean": round(mean_val, 5),
        "std": round(std_val, 5),
        "min": round(min(values), 5),
        "max": round(max(values), 5),
    }
    return hits, diagnostics


def fuse_heterogeneous_channels(
    located_hits: list[LocatedBranchHit],
    profiles_by_id: dict[str, TechnicianRecallProfile],
    weights: ChannelWeights,
    rrf_k: int = 45,
) -> tuple[list[FusedRecallCandidate], dict[str, dict[str, float]]]:
    """TRAP-50: 执行三路异构校准通道的加权 RRF + 校准分融合。"""
    norm_w = weights.normalized()
    k_val = max(1, int(rrf_k))

    prox_pairs: list[tuple[str, float]] = []
    rating_pairs: list[tuple[str, float]] = []
    repeat_pairs: list[tuple[str, float]] = []
    hit_by_id: dict[str, LocatedBranchHit] = {}

    for hit in located_hits:
        profile = profiles_by_id.get(hit.node_id)
        if profile is None:
            continue
        hit_by_id[hit.node_id] = hit
        prox_pairs.append((hit.node_id, compute_proximity_raw(hit.distance_km, hit.in_primary_ring)))
        rating_pairs.append((hit.node_id, compute_bayesian_rating_raw(profile.rating_avg, profile.rating_count)))
        repeat_pairs.append((hit.node_id, compute_wilson_repeat_raw(profile.repeat_orders, profile.completed_orders)))

    prox_cal, prox_diag = calibrate_channel_scores("proximity", prox_pairs)
    rating_cal, rating_diag = calibrate_channel_scores("rating", rating_pairs)
    repeat_cal, repeat_diag = calibrate_channel_scores("repeat_booking", repeat_pairs)

    channel_maps: dict[str, dict[str, CalibratedChannelHit]] = {
        "proximity": {item.tech_id: item for item in prox_cal},
        "rating": {item.tech_id: item for item in rating_cal},
        "repeat_booking": {item.tech_id: item for item in repeat_cal},
    }
    weight_map = {
        "proximity": norm_w.proximity,
        "rating": norm_w.rating,
        "repeat_booking": norm_w.repeat_booking,
    }
    max_possible_rrf = sum(w / (k_val + 1.0) for w in weight_map.values())

    fused: list[FusedRecallCandidate] = []
    for tech_id, hit in hit_by_id.items():
        profile = profiles_by_id[tech_id]
        rrf_raw = 0.0
        cal_blend = 0.0
        ranks: dict[str, int] = {}
        scores: dict[str, float] = {}

        for ch_name, ch_weight in weight_map.items():
            ch_hit = channel_maps[ch_name].get(tech_id)
            if ch_hit is None:
                continue
            ranks[ch_name] = ch_hit.rank_pos
            scores[ch_name] = ch_hit.calibrated_score
            rrf_raw += ch_weight / (k_val + ch_hit.rank_pos)
            cal_blend += ch_weight * ch_hit.calibrated_score

        rrf_normalized = rrf_raw / max(max_possible_rrf, 1e-9)
        fused_score = 0.55 * rrf_normalized + 0.45 * cal_blend
        fused.append(
            FusedRecallCandidate(
                tech_id=tech_id,
                tech_name=profile.tech_name,
                store_id=profile.store_id,
                distance_km=hit.distance_km,
                in_primary_ring=hit.in_primary_ring,
                rrf_score=rrf_normalized,
                calibrated_blend_score=cal_blend,
                fused_score=fused_score,
                channel_ranks=ranks,
                channel_scores=scores,
            )
        )

    fused.sort(key=lambda item: (-round(item.fused_score, 8), item.distance_km, item.tech_id))
    diagnostics = {
        "proximity": prox_diag,
        "rating": rating_diag,
        "repeat_booking": repeat_diag,
    }
    return fused, diagnostics
