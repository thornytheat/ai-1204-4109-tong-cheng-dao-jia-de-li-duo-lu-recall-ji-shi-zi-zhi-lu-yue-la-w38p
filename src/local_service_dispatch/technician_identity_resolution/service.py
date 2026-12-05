"""M8 技师身份别名归一与生效范围裁决对外门面服务。

对上（M6 编排、HTTP/CLI）提供：
- 别名身份事实登记与稳定身份查询；
- 召回候选的身份归并/范围裁决；
- 未履约画像快照与上游事件联动批量失效；
- 同一预约请求的幂等记录读写。
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, replace
from typing import Any, Iterable

from local_service_dispatch.core.dispatch_db import DispatchStorage, compute_digest
from local_service_dispatch.technician_identity_resolution.contracts import (
    INVALIDATION_MANUAL,
    IdentityAlias,
    IdentityInvalidationEvent,
    IdentityMutationResult,
    IdentitySnapshotState,
    ProfileInvalidationResult,
    UnfulfilledProfile,
)
from local_service_dispatch.technician_identity_resolution.identity_resolver import (
    IdentityArbitration,
    IdentityOccurrence,
    arbitrate_occurrences,
    choose_canonical_alias,
)
from local_service_dispatch.technician_identity_resolution.identity_store import (
    IdentityResolutionStore,
)


class IdentityResolutionService:
    """管理别名身份事实、未履约画像失效与请求幂等，并执行身份裁决。"""

    def __init__(self, storage: DispatchStorage) -> None:
        self.storage = storage
        self._store = IdentityResolutionStore(storage)

    # ------------------------------------------------------------- identity facts

    def seed_aliases(
        self, aliases: Iterable[IdentityAlias | dict[str, Any]]
    ) -> list[IdentityMutationResult]:
        """批量登记别名身份事实（样例数据初始化用）。"""
        mutations: list[IdentityMutationResult] = []
        for raw in aliases:
            alias = raw if isinstance(raw, IdentityAlias) else IdentityAlias.from_dict(raw)
            mutations.append(self._store.upsert_alias(alias))
        return mutations

    def register_alias(
        self, alias: IdentityAlias | dict[str, Any]
    ) -> IdentityMutationResult:
        """登记或更新单条别名归属事实。"""
        resolved = alias if isinstance(alias, IdentityAlias) else IdentityAlias.from_dict(alias)
        if not resolved.alias_id or not resolved.person_id:
            raise ValueError("IdentityAlias requires alias_id and person_id")
        return self._store.upsert_alias(resolved)

    def get_alias(self, alias_id: str) -> IdentityAlias | None:
        return self._store.get_alias(alias_id)

    def list_aliases(self, person_id: str | None = None) -> list[IdentityAlias]:
        return self._store.list_aliases(person_id=person_id)

    def list_person_summaries(self) -> list[dict[str, Any]]:
        """按稳定身份聚合别名与当前活跃未履约画像数。"""
        aliases = self._store.list_aliases()
        active_profiles = self._store.list_profiles(status="active", limit=500)
        profile_counts: dict[str, int] = {}
        for profile in active_profiles:
            profile_counts[profile.person_id] = profile_counts.get(profile.person_id, 0) + 1
        grouped: dict[str, list[IdentityAlias]] = {}
        for alias in aliases:
            grouped.setdefault(alias.person_id, []).append(alias)
        summaries: list[dict[str, Any]] = []
        for person_id in sorted(grouped):
            person_aliases = grouped[person_id]
            canonical = choose_canonical_alias(person_aliases, _now_iso())
            summaries.append(
                {
                    "person_id": person_id,
                    "display_name": next(
                        (a.display_name for a in person_aliases if a.display_name), ""
                    ),
                    "alias_count": len(person_aliases),
                    "active_profile_count": profile_counts.get(person_id, 0),
                    "canonical_alias_id": canonical.alias_id if canonical else None,
                    "canonical_store_id": canonical.store_id if canonical else None,
                    "aliases": [a.to_dict() for a in sorted(person_aliases, key=lambda a: a.alias_id)],
                }
            )
        return summaries

    def get_version_state(self) -> IdentitySnapshotState:
        return self._store.snapshot_state()

    def resolve_person_id(self, tech_id: str) -> str:
        """将任意别名/外部 ID 解析为稳定 person_id；未登记时以自身为身份。"""
        return self._store.map_alias_to_person([tech_id]).get(tech_id, tech_id)

    def canonicalize_tech_ids(
        self, tech_ids: Iterable[str], appointment_at: str
    ) -> tuple[str, ...]:
        """把请求相关标注中的别名 ID 归一到预约时刻的规范别名 ID（指标计算用）。"""
        ids = tuple(str(item) for item in tech_ids if item)
        if not ids:
            return ()
        person_map = self._store.map_alias_to_person(ids)
        result: list[str] = []
        for tech_id in ids:
            person_id = person_map[tech_id]
            person_aliases = self._store.list_aliases(person_id=person_id)
            if not person_aliases:
                result.append(tech_id)
                continue
            canonical = choose_canonical_alias(person_aliases, appointment_at)
            result.append(canonical.alias_id if canonical is not None else tech_id)
        return tuple(result)

    # ------------------------------------------------------------- arbitration

    def arbitrate(
        self,
        occurrences: Iterable[IdentityOccurrence],
        appointment_at: str,
        category: str = "",
    ) -> IdentityArbitration:
        """装载别名事实后执行身份归并与生效范围裁决。"""
        occurrence_list = list(occurrences)
        person_map = self._store.map_alias_to_person([occ.alias_id for occ in occurrence_list])
        alias_ids = {
            occ.alias_id
            for occ in occurrence_list
            if self._store.get_alias(occ.alias_id) is not None
        }
        enriched: list[IdentityOccurrence] = []
        for occ in occurrence_list:
            alias = self._store.get_alias(occ.alias_id) if occ.alias_id in alias_ids else None
            enriched.append(
                replace(
                    occ,
                    person_id=person_map.get(occ.alias_id, occ.alias_id),
                    alias=alias,
                    linked=alias is not None,
                )
            )
        return arbitrate_occurrences(enriched, appointment_at=appointment_at, category=category)

    # ------------------------------------------------------------- profiles

    def snapshot_unfulfilled_profiles(
        self,
        *,
        request_id: str,
        run_id: str,
        bookable_candidates: Iterable[Any],
        list_digest: str | None = None,
    ) -> list[UnfulfilledProfile]:
        """为可约清单中每个稳定身份写入一条 active 未履约画像快照。"""
        profiles: list[UnfulfilledProfile] = []
        for candidate in bookable_candidates:
            candidate_dict = (
                candidate.to_dict() if hasattr(candidate, "to_dict") else dict(candidate)
            )
            person_id = str(candidate_dict.get("person_id") or candidate_dict.get("tech_id"))
            tech_id = str(candidate_dict.get("tech_id"))
            store_id = str(candidate_dict.get("store_id", ""))
            rank = int(candidate_dict.get("rank", len(profiles) + 1))
            digest = list_digest or compute_digest(candidate_dict, length=16)
            profile = UnfulfilledProfile(
                profile_id=f"PRF-{run_id}-{rank:02d}",
                request_id=request_id,
                run_id=run_id,
                person_id=person_id,
                canonical_tech_id=tech_id,
                canonical_store_id=store_id,
                rank=rank,
                list_digest=digest,
                snapshot=candidate_dict,
            )
            profiles.append(self._store.insert_profile(profile))
        return profiles

    def list_profiles(
        self,
        person_id: str | None = None,
        status: str | None = None,
        request_id: str | None = None,
        limit: int = 100,
    ) -> list[UnfulfilledProfile]:
        return self._store.list_profiles(
            person_id=person_id, status=status, request_id=request_id, limit=limit
        )

    # ------------------------------------------------------------- invalidation

    def invalidate_person(
        self,
        person_id: str,
        event_kind: str,
        reason: str,
        *,
        source_ref: str = "",
        payload: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> ProfileInvalidationResult:
        """写入失效事件并在同一链路中把该人全部 active 未履约画像同时置失效。"""
        event = self._store.insert_invalidation_event(
            person_id=person_id,
            event_kind=event_kind,
            reason=reason,
            source_ref=source_ref,
            payload=payload,
            event_id=event_id or f"IDV-{uuid.uuid4().hex[:12].upper()}",
        )
        return self._store.invalidate_active_profiles(person_id, event)

    def invalidate_for_tech(
        self,
        tech_id: str,
        event_kind: str,
        reason: str,
        *,
        source_ref: str = "",
        payload: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> ProfileInvalidationResult:
        """按任意别名/外部 ID 定位稳定身份并批量失效其未履约画像。"""
        person_id = self.resolve_person_id(tech_id)
        return self.invalidate_person(
            person_id,
            event_kind,
            reason,
            source_ref=source_ref,
            payload={"requested_tech_id": tech_id, **(payload or {})},
            event_id=event_id,
        )

    def list_invalidation_events(self, person_id: str | None = None) -> list[IdentityInvalidationEvent]:
        return self._store.list_invalidation_events(person_id)

    # ------------------------------------------------------------- idempotency

    @staticmethod
    def request_digest(request: Any) -> str:
        """对召回请求的规范化内容计算确定性摘要（元组/列表统一为列表）。"""
        payload = asdict(request) if hasattr(request, "__dataclass_fields__") else dict(request)
        return compute_digest(payload, length=20)

    @staticmethod
    def derive_idempotency_key(request: Any) -> str:
        """未显式提供幂等键时，以 request_id + 请求体摘要派生稳定重试键。"""
        request_id = str(getattr(request, "request_id", "REQ-ADHOC"))
        return f"IDEM-{request_id}-{IdentityResolutionService.request_digest(request)}"

    def get_idempotent_record(self, key: str):
        return self._store.get_idempotent_record(key)

    def save_idempotent_record(
        self,
        key: str,
        request: Any,
        run_id: str,
        result: dict[str, Any],
    ):
        return self._store.save_idempotent_record(
            key=key,
            request_id=str(getattr(request, "request_id", result.get("request_id", "REQ-ADHOC"))),
            request_digest=self.request_digest(request),
            run_id=run_id,
            result=result,
        )


def _now_iso() -> str:
    from local_service_dispatch.core.dispatch_db import format_utc_iso
    from datetime import datetime, timezone

    return format_utc_iso(datetime.now(timezone.utc))


#: 对外兼容别名：部分调用方可能按模块职责命名为 TechnicianIdentityResolutionService。
TechnicianIdentityResolutionService = IdentityResolutionService
__all__ = ["IdentityResolutionService", "TechnicianIdentityResolutionService"]
