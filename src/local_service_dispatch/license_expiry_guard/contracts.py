"""技师资质证书、禁派规则优先级与窗口重叠冲突数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class QualificationCert:
    """技师专业服务资质证书（如高空作业证、制冷维修证、管道施工证）。"""

    cert_id: str
    tech_id: str
    category: str
    tier: str
    status: str
    valid_from: str
    valid_until: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> QualificationCert:
        return cls(
            cert_id=str(raw["cert_id"]),
            tech_id=str(raw["tech_id"]),
            category=str(raw["category"]),
            tier=str(raw.get("tier", "standard")),
            status=str(raw.get("status", "active")),
            valid_from=str(raw["valid_from"]),
            valid_until=str(raw["valid_until"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cert_id": self.cert_id,
            "tech_id": self.tech_id,
            "category": self.category,
            "tier": self.tier,
            "status": self.status,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
        }


@dataclass(frozen=True)
class EmbargoRule:
    """技师资质禁派或风控限流规则，按优先级决定最终生效策略。"""

    rule_id: str
    tech_id: str
    category: str
    level: str
    reason: str
    effective_from: str
    effective_until: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EmbargoRule:
        return cls(
            rule_id=str(raw["rule_id"]),
            tech_id=str(raw["tech_id"]),
            category=str(raw.get("category", "*")),
            level=str(raw["level"]),
            reason=str(raw.get("reason", "compliance_rule")),
            effective_from=str(raw["effective_from"]),
            effective_until=str(raw["effective_until"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "tech_id": self.tech_id,
            "category": self.category,
            "level": self.level,
            "reason": self.reason,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
        }


@dataclass(frozen=True)
class OverlapConflict:
    """同一技师同品类资质生效窗口重叠冲突记录。"""

    tech_id: str
    category: str
    existing_cert_id: str
    incoming_cert_id: str
    overlap_start: str
    overlap_end: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tech_id": self.tech_id,
            "category": self.category,
            "existing_cert_id": self.existing_cert_id,
            "incoming_cert_id": self.incoming_cert_id,
            "overlap_start": self.overlap_start,
            "overlap_end": self.overlap_end,
        }


@dataclass(frozen=True)
class LicenseVerdict:
    """单名技师在目标预约时刻的资质合规校验裁决。"""

    tech_id: str
    category: str
    permitted: bool
    block_reason: str | None
    active_cert_id: str | None
    applied_embargo_id: str | None
    applied_embargo_level: str | None
    trust_multiplier: float
    overlap_conflicts: tuple[OverlapConflict, ...]
    license_version: int
    license_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tech_id": self.tech_id,
            "category": self.category,
            "permitted": self.permitted,
            "block_reason": self.block_reason,
            "active_cert_id": self.active_cert_id,
            "applied_embargo_id": self.applied_embargo_id,
            "applied_embargo_level": self.applied_embargo_level,
            "trust_multiplier": round(self.trust_multiplier, 4),
            "overlap_conflicts": [c.to_dict() for c in self.overlap_conflicts],
            "license_version": self.license_version,
            "license_checksum": self.license_checksum,
        }


@dataclass(frozen=True)
class LicenseMutationResult:
    """证书或禁派规则变更后的版本回执。"""

    action: str
    record_id: str
    tech_id: str
    license_version: int
    license_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "record_id": self.record_id,
            "tech_id": self.tech_id,
            "license_version": self.license_version,
            "license_checksum": self.license_checksum,
        }


@dataclass(frozen=True)
class LicenseSnapshotState:
    """资质注册表当前版本、校验和与统计计数。"""

    license_version: int
    license_checksum: str
    cert_count: int
    embargo_count: int
