"""可预约技师最终派单评分融合与零可预约/空相关集指标分母保护（TRAP-43）。"""

from __future__ import annotations

import math

from local_service_dispatch.dispatch_score_blender.contracts import (
    BlendWeights,
    BookableDispatchCandidate,
    DispatchQualityMetrics,
)


def compute_roster_slack_score(slack_minutes: float, remaining_capacity: int) -> float:
    """将班次剩余时间裕度与并发槽位余量映射到 [0, 1] 履约稳健度得分。"""
    time_factor = min(1.0, max(0.0, float(slack_minutes)) / 180.0)
    cap_factor = min(1.0, max(0, int(remaining_capacity)) / 2.0)
    return 0.60 * time_factor + 0.40 * cap_factor


def score_bookable_candidates(
    eligible_rows: list[dict[str, object]],
    weights: BlendWeights,
    top_k: int = 5,
) -> list[BookableDispatchCandidate]:
    """对通过门店、SLA、班次与资质四重过滤的候选计算综合派单分并截取 Top-K。"""
    norm_w = weights.normalized()
    scored: list[BookableDispatchCandidate] = []

    for row in eligible_rows:
        fused_score = float(row["fused_recall_score"])
        eta_headroom = max(0.0, min(1.0, float(row["eta_headroom_ratio"])))
        base_cert_trust = max(0.0, min(1.0, float(row["base_cert_trust"])))
        trust_mult = max(0.0, min(1.0, float(row["trust_multiplier"])))
        cert_trust = base_cert_trust * trust_mult
        roster_slack = compute_roster_slack_score(
            slack_minutes=float(row["slack_minutes"]),
            remaining_capacity=int(row["remaining_capacity"]),
        )
        final_score = (
            norm_w.fused_recall * fused_score
            + norm_w.eta_headroom * eta_headroom
            + norm_w.cert_trust * cert_trust
            + norm_w.roster_slack * roster_slack
        )
        scored.append(
            BookableDispatchCandidate(
                rank=0,
                tech_id=str(row["tech_id"]),
                tech_name=str(row["tech_name"]),
                store_id=str(row["store_id"]),
                distance_km=float(row["distance_km"]),
                estimated_eta_min=float(row["estimated_eta_min"]),
                fused_recall_score=fused_score,
                eta_headroom_ratio=eta_headroom,
                cert_trust_score=cert_trust,
                roster_slack_score=roster_slack,
                final_dispatch_score=final_score,
                active_cert_id=str(row["active_cert_id"]),
                matched_shift_id=str(row["matched_shift_id"]),
                applied_embargo_level=(
                    None if row.get("applied_embargo_level") is None else str(row["applied_embargo_level"])
                ),
                person_id=(None if row.get("person_id") is None else str(row["person_id"])),
                identity_alias_ids=tuple(str(item) for item in row.get("identity_alias_ids", ())),
                canonical_alias_kind=(
                    None
                    if row.get("canonical_alias_kind") is None
                    else str(row["canonical_alias_kind"])
                ),
                continued_shift_from=(
                    None
                    if row.get("continued_shift_from") is None
                    else str(row["continued_shift_from"])
                ),
                cert_source_alias=(
                    None if row.get("cert_source_alias") is None else str(row["cert_source_alias"])
                ),
            )
        )

    scored.sort(
        key=lambda item: (
            -round(item.final_dispatch_score, 8),
            item.estimated_eta_min,
            item.tech_id,
        )
    )
    limit = max(1, int(top_k))
    ranked: list[BookableDispatchCandidate] = []
    for idx, item in enumerate(scored[:limit], start=1):
        ranked.append(
            BookableDispatchCandidate(
                rank=idx,
                tech_id=item.tech_id,
                tech_name=item.tech_name,
                store_id=item.store_id,
                distance_km=item.distance_km,
                estimated_eta_min=item.estimated_eta_min,
                fused_recall_score=item.fused_recall_score,
                eta_headroom_ratio=item.eta_headroom_ratio,
                cert_trust_score=item.cert_trust_score,
                roster_slack_score=item.roster_slack_score,
                final_dispatch_score=item.final_dispatch_score,
                active_cert_id=item.active_cert_id,
                matched_shift_id=item.matched_shift_id,
                applied_embargo_level=item.applied_embargo_level,
                person_id=item.person_id,
                identity_alias_ids=item.identity_alias_ids,
                canonical_alias_kind=item.canonical_alias_kind,
                continued_shift_from=item.continued_shift_from,
                cert_source_alias=item.cert_source_alias,
            )
        )
    return ranked


def evaluate_dispatch_metrics_safe(
    ranked_tech_ids: list[str],
    relevant_tech_ids: tuple[str, ...] | list[str],
    total_recalled_count: int,
    top_k: int,
) -> DispatchQualityMetrics:
    """TRAP-43: 零可预约结果或空相关集时的离线召回指标安全计算。

    安全规则：
    1. 严禁出现除零异常（ZeroDivisionError）或 NaN/Inf；
    2. 当可预约集为空或标注相关集为空时，严禁伪造 precision=1.0 / recall=1.0 / ndcg=1.0；
    3. 明确输出 metric_status（ok / zero_bookable / empty_relevant / empty_both），
       分母为零的指标置为 None 并在账本中如实记录。
    """
    k_val = max(1, int(top_k))
    predicted = list(ranked_tech_ids[:k_val])
    relevant_set = {tid for tid in relevant_tech_ids if tid}
    bookable_count = len(predicted)
    relevant_count = len(relevant_set)
    survival_rate = (
        0.0
        if total_recalled_count <= 0
        else min(1.0, max(0.0, bookable_count / float(total_recalled_count)))
    )

    if bookable_count == 0 and relevant_count == 0:
        return DispatchQualityMetrics(
            metric_status="empty_both",
            bookable_count=0,
            relevant_count=0,
            precision_at_k=None,
            recall_at_k=None,
            ndcg_at_k=None,
            bookable_survival_rate=survival_rate,
        )

    if relevant_count == 0:
        return DispatchQualityMetrics(
            metric_status="empty_relevant",
            bookable_count=bookable_count,
            relevant_count=0,
            precision_at_k=None,
            recall_at_k=None,
            ndcg_at_k=None,
            bookable_survival_rate=survival_rate,
        )

    if bookable_count == 0:
        return DispatchQualityMetrics(
            metric_status="zero_bookable",
            bookable_count=0,
            relevant_count=relevant_count,
            precision_at_k=None,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            bookable_survival_rate=survival_rate,
        )

    hits = [1.0 if tid in relevant_set else 0.0 for tid in predicted]
    hit_sum = sum(hits)
    precision_k = hit_sum / float(bookable_count)
    recall_k = hit_sum / float(relevant_count)

    dcg = sum(rel / math.log2(idx + 1.0) for idx, rel in enumerate(hits, start=1) if rel > 0.0)
    ideal_hits = min(k_val, relevant_count)
    idcg = sum(1.0 / math.log2(idx + 1.0) for idx in range(1, ideal_hits + 1))
    ndcg_k = 0.0 if idcg <= 0.0 else (dcg / idcg)

    return DispatchQualityMetrics(
        metric_status="ok",
        bookable_count=bookable_count,
        relevant_count=relevant_count,
        precision_at_k=precision_k,
        recall_at_k=recall_k,
        ndcg_at_k=ndcg_k,
        bookable_survival_rate=survival_rate,
    )
