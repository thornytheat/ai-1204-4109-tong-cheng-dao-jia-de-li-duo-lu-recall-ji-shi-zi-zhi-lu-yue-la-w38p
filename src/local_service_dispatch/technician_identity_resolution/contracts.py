"""M8 技师身份别名归一与生效范围裁决数据契约。

领域背景：同一物理技师可能同时以旧店工号、新店工号与迁移前员工号出现在
地理召回结果中。本模块定义稳定身份（person_id）、别名归属生效窗口、
未履约画像快照、身份失效事件与请求幂等记录等核心契约。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from local_service_dispatch.core.dispatch_db import parse_utc_iso

#: 别名来源类型：旧店身份、新店身份、迁移前工号、同店员工号或未知外部 ID。
ALIAS_KIND_OLD_STORE = "old_store"
ALIAS_KIND_NEW_STORE = "new_store"
ALIAS_KIND_LEGACY_EMPLOYEE_ID = "legacy_employee_id"
ALIAS_KIND_STORE_EMPLOYEE = "store_employee"
ALIAS_KIND_UNKNOWN = "unknown"

ALIAS_KINDS = frozenset(
    {
        ALIAS_KIND_OLD_STORE,
        ALIAS_KIND_NEW_STORE,
        ALIAS_KIND_LEGACY_EMPLOYEE_ID,
        ALIAS_KIND_STORE_EMPLOYEE,
        ALIAS_KIND_UNKNOWN,
    }
)

#: 别名/归属生命周期状态。
ALIAS_STATUS_ACTIVE = "active"
ALIAS_STATUS_SUPERSEDED = "superseded"
ALIAS_STATUS_RETIRED = "retired"
ALIAS_STATUS_MIGRATED = "migrated"

#: 未履约画像状态机。
PROFILE_STATUS_ACTIVE = "active"
PROFILE_STATUS_INVALIDATED = "invalidated"
PROFILE_STATUS_FULFILLED = "fulfilled"

#: 触发该人未履约画像整体失效的上游事件类型。
INVALIDATION_LATE_DISPATCH_BAN = "late_dispatch_ban"
INVALIDATION_STORE_AFFILIATION_UPDATE = "store_affiliation_update"
INVALIDATION_MANUAL = "manual"
INVALIDATION_ALIAS_MERGE = "alias_merge"

INVALIDATION_KINDS = frozenset(
    {
        INVALIDATION_LATE_DISPATCH_BAN,
        INVALIDATION_STORE_AFFILIATION_UPDATE,
        INVALIDATION_MANUAL,
        INVALIDATION_ALIAS_MERGE,
    }
)


def normalize_alias_kind(raw: str | None) -> str:
    """将外部传入的别名类型归一到受控词表，未知值降级为 ``unknown``。"""
    kind = str(raw or ALIAS_KIND_UNKNOWN).strip().lower()
    if kind in ALIAS_KINDS:
        return kind
    # 兼容中文/近义命名。
    aliases = {
        "old": ALIAS_KIND_OLD_STORE,
        "old_shop": ALIAS_KIND_OLD_STORE,
        "old_store_id": ALIAS_KIND_OLD_STORE,
        "旧店": ALIAS_KIND_OLD_STORE,
        "旧店工号": ALIAS_KIND_OLD_STORE,
        "new": ALIAS_KIND_NEW_STORE,
        "new_shop": ALIAS_KIND_NEW_STORE,
        "new_store_id": ALIAS_KIND_NEW_STORE,
        "新店": ALIAS_KIND_NEW_STORE,
        "新店工号": ALIAS_KIND_NEW_STORE,
        "legacy": ALIAS_KIND_LEGACY_EMPLOYEE_ID,
        "legacy_emp_id": ALIAS_KIND_LEGACY_EMPLOYEE_ID,
        "employee_no": ALIAS_KIND_LEGACY_EMPLOYEE_ID,
        "employee_id": ALIAS_KIND_LEGACY_EMPLOYEE_ID,
        "pre_migration_employee_id": ALIAS_KIND_LEGACY_EMPLOYEE_ID,
        "迁移前工号": ALIAS_KIND_LEGACY_EMPLOYEE_ID,
        "历史工号": ALIAS_KIND_LEGACY_EMPLOYEE_ID,
    }
    return aliases.get(kind, ALIAS_KIND_UNKNOWN)


@dataclass(frozen=True)
class IdentityAlias:
    """一个外部召回 ID（旧店/新店/迁移前工号）到稳定人员身份的别名事实。

    归属关系带半开生效窗口 ``[valid_from, valid_until)``；空字符串表示该侧
    边界开放。裁决以预约时刻是否落在窗口内判定该别名对应的门店归属是否仍有效。
    """

    alias_id: str
    person_id: str
    alias_kind: str = ALIAS_KIND_UNKNOWN
    store_id: str = ""
    display_name: str = ""
    valid_from: str = ""
    valid_until: str = ""
    status: str = ALIAS_STATUS_ACTIVE
    arbitration_priority: int = 0
    updated_at: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> IdentityAlias:
        return cls(
            alias_id=str(raw["alias_id"] or raw.get("tech_id") or raw.get("external_id")),
            person_id=str(raw["person_id"] or raw.get("stable_person_id") or raw.get("identity_id")),
            alias_kind=normalize_alias_kind(raw.get("alias_kind") or raw.get("id_type") or raw.get("kind")),
            store_id=str(raw.get("store_id", "") or ""),
            display_name=str(raw.get("display_name") or raw.get("tech_name") or ""),
            valid_from=str(raw.get("valid_from", "") or ""),
            valid_until=str(raw.get("valid_until", "") or ""),
            status=str(raw.get("status", ALIAS_STATUS_ACTIVE) or ALIAS_STATUS_ACTIVE),
            arbitration_priority=int(raw.get("arbitration_priority", raw.get("priority", 0)) or 0),
            updated_at=str(raw.get("updated_at", "") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias_id": self.alias_id,
            "person_id": self.person_id,
            "alias_kind": self.alias_kind,
            "store_id": self.store_id,
            "display_name": self.display_name,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "status": self.status,
            "arbitration_priority": self.arbitration_priority,
            "updated_at": self.updated_at,
        }

    def _bound_dt(self, value: str, *, is_start: bool):
        if not value:
            return None
        return parse_utc_iso(value)

    def effective_at(self, moment: str) -> bool:
        """判断别名归属在 ``moment``（ISO 时间）是否处于半开生效窗口内。"""
        check = parse_utc_iso(moment)
        if self.valid_from:
            if check < parse_utc_iso(self.valid_from):
                return False
        if self.valid_until:
            if check >= parse_utc_iso(self.valid_until):
                return False
        return True

    def is_current(self, moment: str) -> bool:
        """生效且未被标记为退役/被取代的当前归属别名。"""
        return self.effective_at(moment) and self.status not in (
            ALIAS_STATUS_RETIRED,
            ALIAS_STATUS_SUPERSEDED,
        )


@dataclass(frozen=True)
class IdentitySnapshotState:
    """身份别名命名空间当前版本、校验和与记录计数。"""

    identity_version: int
    identity_checksum: str
    alias_count: int
    person_count: int
    active_profile_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "identity_version": self.identity_version,
            "identity_checksum": self.identity_checksum,
            "alias_count": self.alias_count,
            "person_count": self.person_count,
            "active_profile_count": self.active_profile_count,
        }


@dataclass(frozen=True)
class IdentityMutationResult:
    """别名登记/归属更新后的版本回执。"""

    action: str
    record_id: str
    person_id: str
    alias_id: str
    identity_version: int
    identity_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "record_id": self.record_id,
            "person_id": self.person_id,
            "alias_id": self.alias_id,
            "identity_version": self.identity_version,
            "identity_checksum": self.identity_checksum,
        }


@dataclass(frozen=True)
class IdentityInvalidationEvent:
    """导致某稳定身份下全部未履约画像同时失效的上游事件。"""

    event_id: str
    person_id: str
    event_kind: str
    reason: str
    source_ref: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "person_id": self.person_id,
            "event_kind": self.event_kind,
            "reason": self.reason,
            "source_ref": self.source_ref,
            "payload": dict(self.payload),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class UnfulfilledProfile:
    """一次可约清单中某个稳定身份对应的未履约画像快照。"""

    profile_id: str
    request_id: str
    run_id: str
    person_id: str
    canonical_tech_id: str
    canonical_store_id: str
    rank: int
    list_digest: str
    status: str = PROFILE_STATUS_ACTIVE
    created_at: str = ""
    invalidated_at: str = ""
    invalidation_event_id: str = ""
    invalidation_reason: str = ""
    snapshot: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "request_id": self.request_id,
            "run_id": self.run_id,
            "person_id": self.person_id,
            "canonical_tech_id": self.canonical_tech_id,
            "canonical_store_id": self.canonical_store_id,
            "rank": self.rank,
            "list_digest": self.list_digest,
            "status": self.status,
            "created_at": self.created_at,
            "invalidated_at": self.invalidated_at,
            "invalidation_event_id": self.invalidation_event_id,
            "invalidation_reason": self.invalidation_reason,
            "snapshot": dict(self.snapshot),
        }


@dataclass(frozen=True)
class ProfileInvalidationResult:
    """一次身份失效事件的处理回执：事件 + 被同时失效的画像 ID 列表 + 新版本。"""

    event: IdentityInvalidationEvent
    invalidated_profile_ids: tuple[str, ...]
    identity_version: int
    identity_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": self.event.to_dict(),
            "invalidated_profile_ids": list(self.invalidated_profile_ids),
            "invalidated_profile_count": len(self.invalidated_profile_ids),
            "identity_version": self.identity_version,
            "identity_checksum": self.identity_checksum,
        }


@dataclass(frozen=True)
class IdempotentDeliverableRecord:
    """同一预约请求重试时命中的幂等交付记录。"""

    idempotency_key: str
    request_id: str
    request_digest: str
    run_id: str
    result: dict[str, Any]
    status: str = "completed"
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "idempotency_key": self.idempotency_key,
            "request_id": self.request_id,
            "request_digest": self.request_digest,
            "run_id": self.run_id,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "result": dict(self.result),
        }


@dataclass(frozen=True)
class IdentityResolutionReport:
    """单次召回的身份归并与生效范围裁决诊断报告。"""

    group_count: int
    merged_person_count: int
    singleton_count: int
    alias_occurrence_count: int
    duplicate_alias_count: int
    scope_excluded_count: int
    continued_shift_count: int
    groups: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_count": self.group_count,
            "merged_person_count": self.merged_person_count,
            "singleton_count": self.singleton_count,
            "alias_occurrence_count": self.alias_occurrence_count,
            "duplicate_alias_count": self.duplicate_alias_count,
            "scope_excluded_count": self.scope_excluded_count,
            "continued_shift_count": self.continued_shift_count,
            "groups": [dict(item) for item in self.groups],
        }
