"""可预约服务召回融合与质量指标安全评估数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BlendWeights:
    """最终可预约派单排序四维权重。"""

    fused_recall: float = 0.50
    eta_headroom: float = 0.25
    cert_trust: float = 0.15
    roster_slack: float = 0.10

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BlendWeights:
        return cls(
            fused_recall=float(raw.get("fused_recall", 0.50)),
            eta_headroom=float(raw.get("eta_headroom", 0.25)),
            cert_trust=float(raw.get("cert_trust", 0.15)),
            roster_slack=float(raw.get("roster_slack", 0.10)),
        )

    def normalized(self) -> BlendWeights:
        total = max(self.fused_recall + self.eta_headroom + self.cert_trust + self.roster_slack, 1e-9)
        return BlendWeights(
            fused_recall=self.fused_recall / total,
            eta_headroom=self.eta_headroom / total,
            cert_trust=self.cert_trust / total,
            roster_slack=self.roster_slack / total,
        )


@dataclass(frozen=True)
class DispatchRecallRequest:
    """单次同城到家服务召回请求契约。"""

    request_id: str
    city_code: str
    service_category: str
    customer_lat: float
    customer_lon: float
    appointment_at: str
    duration_min: int = 60
    surge_level: float = 0.0
    top_k: int = 5
    relevant_tech_ids: tuple[str, ...] = field(default_factory=tuple)
    idempotency_key: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DispatchRecallRequest:
        return cls(
            request_id=str(raw.get("request_id", "REQ-ADHOC")),
            city_code=str(raw["city_code"]).upper(),
            service_category=str(raw["service_category"]),
            customer_lat=float(raw["customer_lat"]),
            customer_lon=float(raw["customer_lon"]),
            appointment_at=str(raw["appointment_at"]),
            duration_min=int(raw.get("duration_min", 60)),
            surge_level=float(raw.get("surge_level", 0.0)),
            top_k=int(raw.get("top_k", 5)),
            relevant_tech_ids=tuple(str(item) for item in raw.get("relevant_tech_ids", ())),
            idempotency_key=str(raw.get("idempotency_key", "") or ""),
        )


@dataclass(frozen=True)
class BookableDispatchCandidate:
    """剔除停业、超距、无班次与无证技师后保留的可预约服务召回单条目。"""

    rank: int
    tech_id: str
    tech_name: str
    store_id: str
    distance_km: float
    estimated_eta_min: float
    fused_recall_score: float
    eta_headroom_ratio: float
    cert_trust_score: float
    roster_slack_score: float
    final_dispatch_score: float
    active_cert_id: str
    matched_shift_id: str
    applied_embargo_level: str | None = None
    # M8 身份归并谱系：person_id 为稳定身份，identity_alias_ids 记录被合一的全部别名。
    person_id: str | None = None
    identity_alias_ids: tuple[str, ...] = field(default_factory=tuple)
    canonical_alias_kind: str | None = None
    continued_shift_from: str | None = None
    cert_source_alias: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "tech_id": self.tech_id,
            "person_id": self.person_id or self.tech_id,
            "identity_alias_ids": list(self.identity_alias_ids) or [self.tech_id],
            "canonical_alias_kind": self.canonical_alias_kind,
            "continued_shift_from": self.continued_shift_from,
            "cert_source_alias": self.cert_source_alias,
            "tech_name": self.tech_name,
            "store_id": self.store_id,
            "distance_km": round(self.distance_km, 4),
            "estimated_eta_min": round(self.estimated_eta_min, 2),
            "fused_recall_score": round(self.fused_recall_score, 6),
            "eta_headroom_ratio": round(self.eta_headroom_ratio, 4),
            "cert_trust_score": round(self.cert_trust_score, 4),
            "roster_slack_score": round(self.roster_slack_score, 4),
            "final_dispatch_score": round(self.final_dispatch_score, 6),
            "active_cert_id": self.active_cert_id,
            "matched_shift_id": self.matched_shift_id,
            "applied_embargo_level": self.applied_embargo_level,
        }


@dataclass(frozen=True)
class DispatchQualityMetrics:
    """TRAP-43: 具备零可预约与空相关集分母保护的召回质量指标。"""

    metric_status: str
    bookable_count: int
    relevant_count: int
    precision_at_k: float | None
    recall_at_k: float | None
    ndcg_at_k: float | None
    bookable_survival_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_status": self.metric_status,
            "bookable_count": self.bookable_count,
            "relevant_count": self.relevant_count,
            "precision_at_k": None if self.precision_at_k is None else round(self.precision_at_k, 5),
            "recall_at_k": None if self.recall_at_k is None else round(self.recall_at_k, 5),
            "ndcg_at_k": None if self.ndcg_at_k is None else round(self.ndcg_at_k, 5),
            "bookable_survival_rate": round(self.bookable_survival_rate, 5),
        }


@dataclass(frozen=True)
class DispatchRecallResult:
    """单次同城到家服务派单召回完整返回体。"""

    run_id: str
    request_id: str
    city_code: str
    service_category: str
    appointment_at: str
    geo_in_zone: bool
    ood_reason: str | None
    bookable_candidates: tuple[BookableDispatchCandidate, ...]
    dropped_candidates: tuple[dict[str, Any], ...]
    quality_metrics: DispatchQualityMetrics
    versions: dict[str, Any]
    cache_telemetry: dict[str, Any]
    identity_resolution: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "request_id": self.request_id,
            "city_code": self.city_code,
            "service_category": self.service_category,
            "appointment_at": self.appointment_at,
            "geo_in_zone": self.geo_in_zone,
            "ood_reason": self.ood_reason,
            "bookable_count": len(self.bookable_candidates),
            "dropped_count": len(self.dropped_candidates),
            "bookable_candidates": [c.to_dict() for c in self.bookable_candidates],
            "dropped_candidates": list(self.dropped_candidates),
            "quality_metrics": self.quality_metrics.to_dict(),
            "versions": dict(self.versions),
            "cache_telemetry": dict(self.cache_telemetry),
            "identity_resolution": dict(self.identity_resolution),
        }
