"""多路异构通道召回与分数校准融合契约定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TechnicianRecallProfile:
    """参与多路召回的技师与所属网点画像。"""

    tech_id: str
    tech_name: str
    store_id: str
    city_code: str
    lat: float
    lon: float
    skills: tuple[str, ...]
    rating_avg: float
    rating_count: int
    repeat_orders: int
    completed_orders: int
    base_cert_trust: float = 0.85

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TechnicianRecallProfile:
        return cls(
            tech_id=str(raw["tech_id"]),
            tech_name=str(raw["tech_name"]),
            store_id=str(raw["store_id"]),
            city_code=str(raw["city_code"]).upper(),
            lat=float(raw["lat"]),
            lon=float(raw["lon"]),
            skills=tuple(str(item) for item in raw.get("skills", ())),
            rating_avg=float(raw.get("rating_avg", 4.5)),
            rating_count=int(raw.get("rating_count", 0)),
            repeat_orders=int(raw.get("repeat_orders", 0)),
            completed_orders=int(raw.get("completed_orders", 0)),
            base_cert_trust=float(raw.get("base_cert_trust", 0.85)),
        )


@dataclass(frozen=True)
class ChannelWeights:
    """距离、评分、复购三路异构通道融合权重。"""

    proximity: float = 0.45
    rating: float = 0.30
    repeat_booking: float = 0.25

    def normalized(self) -> ChannelWeights:
        total = max(self.proximity + self.rating + self.repeat_booking, 1e-9)
        return ChannelWeights(
            proximity=self.proximity / total,
            rating=self.rating / total,
            repeat_booking=self.repeat_booking / total,
        )


@dataclass(frozen=True)
class CalibratedChannelHit:
    """单路通道内完成量纲校准后的候选得分与排名。"""

    channel_name: str
    tech_id: str
    raw_metric: float
    calibrated_score: float
    rank_pos: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_name": self.channel_name,
            "tech_id": self.tech_id,
            "raw_metric": round(self.raw_metric, 5),
            "calibrated_score": round(self.calibrated_score, 5),
            "rank_pos": self.rank_pos,
        }


@dataclass(frozen=True)
class FusedRecallCandidate:
    """完成三路异构分数校准与 RRF 融合的技师候选对象。"""

    tech_id: str
    tech_name: str
    store_id: str
    distance_km: float
    in_primary_ring: bool
    rrf_score: float
    calibrated_blend_score: float
    fused_score: float
    channel_ranks: dict[str, int] = field(default_factory=dict)
    channel_scores: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tech_id": self.tech_id,
            "tech_name": self.tech_name,
            "store_id": self.store_id,
            "distance_km": round(self.distance_km, 4),
            "in_primary_ring": self.in_primary_ring,
            "rrf_score": round(self.rrf_score, 6),
            "calibrated_blend_score": round(self.calibrated_blend_score, 6),
            "fused_score": round(self.fused_score, 6),
            "channel_ranks": dict(self.channel_ranks),
            "channel_scores": {k: round(v, 5) for k, v in self.channel_scores.items()},
        }


@dataclass(frozen=True)
class BranchRecallBundle:
    """多路召回与异构通道校准融合结果包。"""

    city_code: str
    service_category: str
    rrf_k: int
    candidates: tuple[FusedRecallCandidate, ...]
    channel_diagnostics: dict[str, dict[str, float]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "city_code": self.city_code,
            "service_category": self.service_category,
            "rrf_k": self.rrf_k,
            "candidate_count": len(self.candidates),
            "candidates": [cand.to_dict() for cand in self.candidates],
            "channel_diagnostics": self.channel_diagnostics,
        }
