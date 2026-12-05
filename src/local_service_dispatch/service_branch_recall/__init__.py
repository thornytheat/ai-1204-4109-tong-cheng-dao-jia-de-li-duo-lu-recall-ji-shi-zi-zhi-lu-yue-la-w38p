"""M2: 距离、评分与复购三路异构召回通道分数校准与 RRF 融合模块。"""

from local_service_dispatch.service_branch_recall.contracts import (
    BranchRecallBundle,
    CalibratedChannelHit,
    ChannelWeights,
    FusedRecallCandidate,
    TechnicianRecallProfile,
)
from local_service_dispatch.service_branch_recall.service import ServiceBranchRecallService

__all__ = [
    "BranchRecallBundle",
    "CalibratedChannelHit",
    "ChannelWeights",
    "FusedRecallCandidate",
    "ServiceBranchRecallService",
    "TechnicianRecallProfile",
]
