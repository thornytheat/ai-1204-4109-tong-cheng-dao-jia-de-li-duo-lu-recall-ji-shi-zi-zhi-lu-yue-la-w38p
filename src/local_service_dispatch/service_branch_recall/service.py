"""多路地理/评分/复购异构召回门面服务。"""

from __future__ import annotations

from typing import Iterable

from local_service_dispatch.geo_grid_locator.contracts import LocatedBranchHit
from local_service_dispatch.service_branch_recall.channel_calibrator import (
    calibrate_channel_scores,
    fuse_heterogeneous_channels,
)
from local_service_dispatch.service_branch_recall.contracts import (
    BranchRecallBundle,
    CalibratedChannelHit,
    ChannelWeights,
    TechnicianRecallProfile,
)


class ServiceBranchRecallService:
    """接收地理定位候选集，执行三路异构通道校准与加权 RRF 融合。"""

    def __init__(
        self,
        profiles: Iterable[TechnicianRecallProfile],
        weights: ChannelWeights | None = None,
        rrf_k: int = 45,
    ) -> None:
        self._profiles: dict[str, TechnicianRecallProfile] = {
            prof.tech_id: prof for prof in profiles
        }
        self.weights = (weights or ChannelWeights()).normalized()
        self.rrf_k = max(1, int(rrf_k))

    def get_profile(self, tech_id: str) -> TechnicianRecallProfile | None:
        """按技师 ID 查询召回画像。"""
        return self._profiles.get(tech_id)

    def list_profiles(self, city_code: str | None = None) -> list[TechnicianRecallProfile]:
        """列出全部或指定城市的技师画像。"""
        if not city_code:
            return sorted(self._profiles.values(), key=lambda p: p.tech_id)
        upper = city_code.upper()
        return sorted(
            (p for p in self._profiles.values() if p.city_code == upper),
            key=lambda p: p.tech_id,
        )

    def calibrate_single_channel(
        self,
        channel_name: str,
        raw_pairs: list[tuple[str, float]],
    ) -> tuple[list[CalibratedChannelHit], dict[str, float]]:
        """对外暴露单路通道分数校准接口，便于离线诊断与单元测试验证。"""
        return calibrate_channel_scores(channel_name, raw_pairs)

    def recall_and_fuse(
        self,
        city_code: str,
        service_category: str,
        located_hits: list[LocatedBranchHit],
        channel_weights: ChannelWeights | None = None,
    ) -> BranchRecallBundle:
        """对匹配技能品类的地理命中候选执行多路校准与 RRF 融合。"""
        eligible_hits = [
            hit
            for hit in located_hits
            if hit.node_id in self._profiles
            and (
                not service_category
                or service_category in self._profiles[hit.node_id].skills
            )
        ]
        active_weights = (channel_weights or self.weights).normalized()
        fused_candidates, diagnostics = fuse_heterogeneous_channels(
            located_hits=eligible_hits,
            profiles_by_id=self._profiles,
            weights=active_weights,
            rrf_k=self.rrf_k,
        )
        return BranchRecallBundle(
            city_code=city_code.upper(),
            service_category=service_category,
            rrf_k=self.rrf_k,
            candidates=tuple(fused_candidates),
            channel_diagnostics=diagnostics,
        )
