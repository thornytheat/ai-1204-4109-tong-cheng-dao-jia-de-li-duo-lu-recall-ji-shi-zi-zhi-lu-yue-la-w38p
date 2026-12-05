"""M8 身份别名归并与「身份合一、班次随人、资质按生效范围裁决」纯算法引擎。

裁决原则（对应需求中的身份事实取舍）：

1. **稳定身份合一**：同一 ``person_id`` 的多个别名召回出现只产出一条可预约
   占用，其余别名以 ``duplicate_identity_alias`` 归因剔除，杜绝重复占位。
2. **门店归属按生效窗口裁决**：以预约时刻落在 ``[valid_from, valid_until)``
   内且优先级最高的别名作为当前归属，候选门店、距离、ETA 与现场对齐；
   所有别名归属均已失效时拒绝以旧店身份交付。
3. **班次事实随人延续**：任意别名（含迁移前工号/旧店）上覆盖预约时段的
   半开区间班次都可作为该稳定身份的履约班次来源，实现历史班次延续；
   但任一别名上的人员级封禁（blackout）都跟随身份否决整个人。
4. **资质严格限定生效范围**：只有「归属在预约时刻有效且门店与当前归属一致」
   的别名所持证书可用于 canonical 行；已离开门店的旧证书即使窗口未过期
   也不得算到新单。监管禁派/安全暂停/人工吊销等硬禁派跟随身份跨别名否决，
   防止换别名规避；过期/重叠等单别名资质问题仍在原漏斗阶段归因。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from local_service_dispatch.booking_funnel_ledger.contracts import FunnelStageDrop
from local_service_dispatch.core.dispatch_db import parse_utc_iso
from local_service_dispatch.technician_identity_resolution.contracts import (
    ALIAS_STATUS_RETIRED,
    ALIAS_STATUS_SUPERSEDED,
    IdentityAlias,
    IdentityResolutionReport,
)

#: 跟随稳定身份跨别名生效的硬禁派等级（与 M4 EMBARGO_PRIORITY 硬阻断集合一致）。
PERSON_LEVEL_HARD_EMBARGO = frozenset(
    {"regulatory_ban", "safety_suspension", "manual_revoke"}
)

#: 别名类型的域内新鲜度排序：当前新店归属 > 同店员工号 > 旧店 > 迁移前工号。
#: 仅在仲裁优先级/时间窗口等显式事实持平时作为确定性兜底，呼应「最新门店归属对齐现场」。
ALIAS_KIND_RANK = {
    "new_store": 4,
    "store_employee": 3,
    "old_store": 2,
    "legacy_employee_id": 1,
    "unknown": 0,
}

_UTC_MIN = datetime.min.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class IdentityOccurrence:
    """一次地理召回候选在身份裁决时刻的完整漏斗事实包。"""

    alias_id: str
    tech_name: str
    store_id: str
    distance_km: float
    fused_recall_score: float
    base_cert_trust: float
    radius: Any
    roster: Any
    license: Any
    person_id: str | None = None
    alias: IdentityAlias | None = None
    linked: bool = False

    @property
    def resolved_person_id(self) -> str:
        return self.person_id or self.alias_id


@dataclass
class GroupArbitration:
    """单个稳定身份组的裁决结果：0/1 条评分行 + 归因明细 + 诊断。"""

    person_id: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    drops: list[FunnelStageDrop] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass
class IdentityArbitration:
    """整次召回的身份裁决结果。"""

    rows: list[dict[str, Any]]
    drops: list[FunnelStageDrop]
    report: IdentityResolutionReport


def alias_rank_key(alias: IdentityAlias, moment: str) -> tuple[Any, ...]:
    """构造别名仲裁排序键：当前有效 > 窗口有效 > 优先级 > 最新生效/更新时间。"""
    check = parse_utc_iso(moment)
    effective = alias.effective_at(moment)
    current = effective and alias.status not in (ALIAS_STATUS_RETIRED, ALIAS_STATUS_SUPERSEDED)
    valid_from_dt = parse_utc_iso(alias.valid_from) if alias.valid_from else _UTC_MIN
    updated_dt = parse_utc_iso(alias.updated_at) if alias.updated_at else valid_from_dt
    return (
        1 if current else 0,
        1 if effective else 0,
        int(alias.arbitration_priority),
        ALIAS_KIND_RANK.get(alias.alias_kind, 0),
        valid_from_dt,
        updated_dt,
        check,
    )


def choose_canonical_alias(
    aliases: list[IdentityAlias] | tuple[IdentityAlias, ...],
    moment: str,
) -> IdentityAlias | None:
    """选择预约时刻的规范归属别名（时间窗口 + 优先级 + 新鲜度确定性裁决）。"""
    if not aliases:
        return None
    ordered = sorted(
        aliases,
        key=lambda item: (alias_rank_key(item, moment), item.alias_id),
    )
    return ordered[-1]


def _radius_drop(occ: IdentityOccurrence) -> FunnelStageDrop:
    decision = occ.radius
    return FunnelStageDrop(
        stage="radius_sla_filter",
        tech_id=occ.alias_id,
        store_id=occ.store_id,
        reason=decision.reject_reason or "radius_sla_rejected",
        detail=f"dist_km={float(decision.distance_km):.2f},eta_min={float(decision.estimated_eta_min):.1f}",
    )


def _roster_drop(occ: IdentityOccurrence) -> FunnelStageDrop:
    eval_result = occ.roster
    return FunnelStageDrop(
        stage="technician_roster_gate",
        tech_id=occ.alias_id,
        store_id=occ.store_id,
        reason=eval_result.block_reason or "roster_unavailable",
        detail=f"roster_v={eval_result.roster_version}",
    )


def _license_drop(occ: IdentityOccurrence) -> FunnelStageDrop:
    verdict = occ.license
    return FunnelStageDrop(
        stage="license_expiry_guard",
        tech_id=occ.alias_id,
        store_id=occ.store_id,
        reason=verdict.block_reason or "license_blocked",
        detail=f"license_v={verdict.license_version}",
    )


def find_person_level_veto(
    occurrences: list[IdentityOccurrence],
) -> tuple[str, str, str, str] | None:
    """跨别名检查跟随稳定身份的人员级否决（封禁/硬禁派）。

    返回 ``(stage, reason, detail, blocking_alias_id)``；任一别名上的人员级
    封禁或高优硬禁派都会否决整个稳定身份，避免通过别名切换规避履约限制。
    """
    for occ in occurrences:
        roster_eval = occ.roster
        reason = getattr(roster_eval, "block_reason", None) or ""
        if not roster_eval.available and reason.startswith("roster_blackout"):
            return (
                "technician_roster_gate",
                f"person_identity_blocked:{reason}",
                f"person_level_blackout_follows_identity;blocking_alias={occ.alias_id};"
                f"blackout={getattr(roster_eval, 'blocking_blackout_id', None) or ''}",
                occ.alias_id,
            )

    for occ in occurrences:
        verdict = occ.license
        if verdict.permitted:
            continue
        reason = verdict.block_reason or ""
        if reason.startswith("license_embargo:"):
            parts = reason.split(":")
            level = parts[1] if len(parts) >= 2 else ""
            if level in PERSON_LEVEL_HARD_EMBARGO:
                return (
                    "license_expiry_guard",
                    f"person_identity_blocked:{reason}",
                    f"person_level_embargo_follows_identity;blocking_alias={occ.alias_id};"
                    f"rule={getattr(verdict, 'applied_embargo_id', None) or ''}",
                    occ.alias_id,
                )
    return None


def choose_roster_source(
    roster_pool: list[IdentityOccurrence],
    canonical_occ: IdentityOccurrence,
) -> IdentityOccurrence:
    """选择延续班次来源：优先规范别名自身班次，否则取裕度/余量最优的跨别名班次。"""
    if canonical_occ.roster.available:
        return canonical_occ
    ordered = sorted(
        roster_pool,
        key=lambda occ: (
            float(occ.roster.slack_minutes),
            int(occ.roster.remaining_capacity),
            occ.alias_id,
        ),
    )
    return ordered[-1]


def choose_license_source(
    in_scope: list[IdentityOccurrence],
    canonical_occ: IdentityOccurrence,
) -> IdentityOccurrence:
    """在生效范围内选择资质来源：优先规范别名，否则取信任系数最高的同范围别名。"""
    for occ in in_scope:
        if occ.alias_id == canonical_occ.alias_id:
            return occ
    ordered = sorted(
        in_scope,
        key=lambda occ: (
            float(occ.license.trust_multiplier),
            occ.license.active_cert_id or "",
            occ.alias_id,
        ),
    )
    return ordered[-1]


def build_scoring_row(
    geometry_occ: IdentityOccurrence,
    roster_occ: IdentityOccurrence,
    license_occ: IdentityOccurrence,
    *,
    person_id: str,
    alias_ids: list[str],
    canonical_alias_kind: str | None,
    continued_shift_from: str | None,
    cert_source_alias: str | None,
) -> dict[str, Any]:
    """构造与 M6 ``score_bookable_candidates`` 兼容的评分行，并附加身份谱系。"""
    radius = geometry_occ.radius
    roster_eval = roster_occ.roster
    license_verdict = license_occ.license
    return {
        "tech_id": geometry_occ.alias_id,
        "tech_name": geometry_occ.tech_name,
        "store_id": radius.store_id or geometry_occ.store_id,
        "distance_km": geometry_occ.distance_km,
        "estimated_eta_min": radius.estimated_eta_min,
        "fused_recall_score": geometry_occ.fused_recall_score,
        "eta_headroom_ratio": radius.eta_headroom_ratio,
        "base_cert_trust": geometry_occ.base_cert_trust,
        "trust_multiplier": license_verdict.trust_multiplier,
        "slack_minutes": roster_eval.slack_minutes,
        "remaining_capacity": roster_eval.remaining_capacity,
        "active_cert_id": license_verdict.active_cert_id or "",
        "matched_shift_id": roster_eval.matched_shift_id or "",
        "applied_embargo_level": license_verdict.applied_embargo_level,
        # --- M8 身份归并附加事实（评分器透传到候选契约）---
        "person_id": person_id,
        "identity_alias_ids": list(alias_ids),
        "canonical_alias_kind": canonical_alias_kind,
        "continued_shift_from": continued_shift_from,
        "cert_source_alias": cert_source_alias,
    }


def arbitrate_group(
    person_id: str,
    occurrences: list[IdentityOccurrence],
    moment: str,
    category: str = "",
) -> GroupArbitration:
    """对单个稳定身份组执行完整裁决，返回至多一条 canonical 评分行与归因明细。"""
    group = GroupArbitration(person_id=person_id)
    alias_ids = [occ.alias_id for occ in occurrences]
    diagnostics: dict[str, Any] = {
        "person_id": person_id,
        "alias_ids": alias_ids,
        "alias_kinds": [occ.alias.alias_kind if occ.alias else "unlinked" for occ in occurrences],
        "merged": len(occurrences) > 1,
        "category": category,
    }
    group.diagnostics = diagnostics

    # Phase A：每个别名独立按 门店/SLA -> 班次 -> 资质 的首失败阶段归因，
    # 与 M6 原有漏斗语义完全一致；通过三关的别名进入身份归并。
    clean: list[IdentityOccurrence] = []
    upstream_drop_by_alias: dict[str, FunnelStageDrop] = {}
    for occ in occurrences:
        if not occ.radius.eligible:
            drop = _radius_drop(occ)
            group.drops.append(drop)
            upstream_drop_by_alias[occ.alias_id] = drop
            continue
        if not occ.roster.available:
            drop = _roster_drop(occ)
            group.drops.append(drop)
            upstream_drop_by_alias[occ.alias_id] = drop
            continue
        if not occ.license.permitted:
            drop = _license_drop(occ)
            group.drops.append(drop)
            upstream_drop_by_alias[occ.alias_id] = drop
            continue
        clean.append(occ)

    # 未登记身份的单候选：保持原有逐候选放行路径，行为零变化。
    if len(occurrences) == 1 and not occurrences[0].linked:
        occ = occurrences[0]
        if occ in clean:
            group.rows.append(
                build_scoring_row(
                    occ,
                    occ,
                    occ,
                    person_id=person_id,
                    alias_ids=[occ.alias_id],
                    canonical_alias_kind=None,
                    continued_shift_from=None,
                    cert_source_alias=None,
                )
            )
            diagnostics.update(bookable=True, canonical_tech_id=occ.alias_id,
                               canonical_store_id=occ.store_id,
                               matched_shift_id=occ.roster.matched_shift_id,
                               active_cert_id=occ.license.active_cert_id)
        else:
            diagnostics.update(bookable=False, rejected="upstream_funnel_blocked")
        return group

    # Phase B1：规范归属选择（时间窗口 + 优先级仲裁）。
    registered_aliases = [occ.alias for occ in occurrences if occ.alias is not None]
    canonical_alias = choose_canonical_alias(registered_aliases, moment) if registered_aliases else None
    if canonical_alias is None:
        canonical_occ = occurrences[0]
        canonical_effective = True
    else:
        canonical_occ = next(
            occ for occ in occurrences if occ.alias_id == canonical_alias.alias_id
        )
        canonical_effective = canonical_alias.effective_at(moment)

    diagnostics.update(
        canonical_tech_id=canonical_occ.alias_id,
        canonical_store_id=canonical_occ.radius.store_id or canonical_occ.store_id,
        canonical_alias_kind=canonical_alias.alias_kind if canonical_alias else None,
        canonical_affiliation_effective=canonical_effective,
    )

    # Phase B1b：所有别名归属窗口在预约时刻均已失效（人已离开全部已知门店）时，
    # 不存在可对齐现场的当前归属，拒绝以旧店/旧工号身份交付。
    if registered_aliases and canonical_alias is not None and not canonical_effective:
        group.drops.append(
            FunnelStageDrop(
                stage="technician_identity_resolution",
                tech_id=canonical_occ.alias_id,
                store_id=canonical_occ.radius.store_id or canonical_occ.store_id,
                reason="identity_no_effective_store_affiliation",
                detail=(
                    f"person={person_id};canonical_alias={canonical_alias.alias_id};"
                    f"window=[{canonical_alias.valid_from},{canonical_alias.valid_until})"
                ),
            )
        )
        diagnostics.update(bookable=False, rejected="no_effective_store_affiliation")
        return group

    # Phase B2：人员级否决（封禁/硬禁派跨别名跟随身份）。
    veto = find_person_level_veto(occurrences)
    if veto is not None:
        stage, reason, detail, blocking_alias = veto
        # 若规范别名自身已在 Phase A 留下同链路拦截归因，则不重复记账；
        # 仅当规范别名本身通过独立漏斗、而否决事实来自其他别名时，补一条
        # 指向规范身份的跨别名否决归因。
        if canonical_occ.alias_id not in upstream_drop_by_alias:
            group.drops.append(
                FunnelStageDrop(
                    stage=stage,
                    tech_id=canonical_occ.alias_id,
                    store_id=canonical_occ.radius.store_id or canonical_occ.store_id,
                    reason=reason,
                    detail=detail,
                )
            )
        diagnostics.update(bookable=False, rejected=reason, blocking_alias=blocking_alias)
        return group

    # Phase B3：规范门店的门店/SLA 必须成立；不得借旧店几何绕开当前归属过滤。
    if not canonical_occ.radius.eligible:
        diagnostics.update(bookable=False, rejected="canonical_store_radius_sla_failed")
        return group

    # Phase B4：班次随人延续——任一名义别名上的覆盖班次均可作为该人履约班次。
    roster_pool = [occ for occ in occurrences if occ.roster.available]
    if not roster_pool:
        diagnostics.update(bookable=False, rejected="no_person_level_shift")
        return group
    roster_source = choose_roster_source(roster_pool, canonical_occ)
    continued_from = (
        roster_source.alias_id if roster_source.alias_id != canonical_occ.alias_id else None
    )

    # Phase B5：资质生效范围裁决。资质事实可与班次/几何来源不同别名组合，
    # 但证书所属别名必须在预约时刻归属有效且门店与当前规范归属一致；
    # 已离开门店的旧证书即使窗口未过期也不得算到新单。
    canonical_store = canonical_occ.radius.store_id or canonical_occ.store_id
    in_scope: list[IdentityOccurrence] = []
    out_of_scope: list[IdentityOccurrence] = []
    for occ in occurrences:
        if not occ.license.permitted:
            continue
        alias = occ.alias
        if alias is None:
            in_scope.append(occ)
            continue
        effective = alias.effective_at(moment)
        same_store = alias.store_id == canonical_store or (
            not alias.store_id and occ.store_id == canonical_store
        )
        if effective and same_store:
            in_scope.append(occ)
        else:
            out_of_scope.append(occ)

    if not in_scope:
        excluded_detail = ";".join(
            f"{occ.alias_id}(cert={occ.license.active_cert_id or '-'})"
            for occ in out_of_scope
        )
        reason = (
            "identity_qualification_out_of_scope"
            if out_of_scope
            else "identity_missing_in_scope_certificate"
        )
        group.drops.append(
            FunnelStageDrop(
                stage="technician_identity_resolution",
                tech_id=canonical_occ.alias_id,
                store_id=canonical_store,
                reason=reason,
                detail=(
                    f"person={person_id};canonical_store={canonical_store};"
                    f"excluded_alias_certs=[{excluded_detail}]"
                ),
            )
        )
        diagnostics.update(
            bookable=False,
            rejected=reason,
            scope_excluded=[occ.alias_id for occ in out_of_scope],
        )
        return group

    license_source = choose_license_source(in_scope, canonical_occ)
    cert_source_alias = (
        license_source.alias_id if license_source.alias_id != canonical_occ.alias_id else None
    )

    # Phase B6：其余通过独立漏斗的别名 occurrence 全部作为重复占用归因剔除。
    duplicate_count = 0
    for occ in occurrences:
        if occ is canonical_occ or occ not in clean:
            continue
        scope_state = (
            "affiliation_effective"
            if occ.alias is not None and occ.alias.effective_at(moment)
            else "affiliation_scope_expired"
        )
        kind = occ.alias.alias_kind if occ.alias is not None else "unlinked"
        group.drops.append(
            FunnelStageDrop(
                stage="technician_identity_resolution",
                tech_id=occ.alias_id,
                store_id=occ.store_id,
                reason=f"duplicate_identity_alias:{kind}",
                detail=(
                    f"person={person_id};canonical={canonical_occ.alias_id};"
                    f"scope={scope_state};single_occupancy=1"
                ),
            )
        )
        duplicate_count += 1

    row = build_scoring_row(
        canonical_occ,
        roster_source,
        license_source,
        person_id=person_id,
        alias_ids=alias_ids,
        canonical_alias_kind=canonical_alias.alias_kind if canonical_alias else None,
        continued_shift_from=continued_from,
        cert_source_alias=cert_source_alias,
    )
    group.rows.append(row)
    diagnostics.update(
        bookable=True,
        canonical_tech_id=canonical_occ.alias_id,
        canonical_store_id=canonical_store,
        duplicate_alias_count=duplicate_count,
        scope_excluded=[occ.alias_id for occ in out_of_scope],
        continued_shift_from=continued_from,
        cert_source_alias=cert_source_alias,
        matched_shift_id=roster_source.roster.matched_shift_id,
        shift_source_alias=roster_source.alias_id,
        active_cert_id=license_source.license.active_cert_id,
        cert_source_alias_resolved=license_source.alias_id,
    )
    return group


def arbitrate_occurrences(
    occurrences: list[IdentityOccurrence] | tuple[IdentityOccurrence, ...],
    appointment_at: str,
    category: str = "",
) -> IdentityArbitration:
    """按稳定身份分组并执行全量裁决，返回 canonical 评分行、归因与报告。"""
    groups_order: list[str] = []
    grouped: dict[str, list[IdentityOccurrence]] = {}
    for occ in occurrences:
        person_id = occ.resolved_person_id
        if person_id not in grouped:
            grouped[person_id] = []
            groups_order.append(person_id)
        grouped[person_id].append(occ)

    all_rows: list[dict[str, Any]] = []
    all_drops: list[FunnelStageDrop] = []
    group_diagnostics: list[dict[str, Any]] = []
    merged_person_count = 0
    singleton_count = 0
    duplicate_alias_count = 0
    scope_excluded_count = 0
    continued_shift_count = 0
    alias_occurrence_count = 0

    for person_id in groups_order:
        occs = grouped[person_id]
        alias_occurrence_count += sum(1 for occ in occs if occ.linked)
        result = arbitrate_group(person_id, occs, appointment_at, category=category)
        all_rows.extend(result.rows)
        all_drops.extend(result.drops)
        group_diagnostics.append(result.diagnostics)
        if len(occs) > 1:
            merged_person_count += 1
        else:
            singleton_count += 1
        duplicate_alias_count += sum(
            1 for drop in result.drops if drop.reason.startswith("duplicate_identity_alias:")
        )
        scope_excluded_count += len(result.diagnostics.get("scope_excluded", ()) or ())
        if result.diagnostics.get("continued_shift_from"):
            continued_shift_count += 1

    report = IdentityResolutionReport(
        group_count=len(groups_order),
        merged_person_count=merged_person_count,
        singleton_count=singleton_count,
        alias_occurrence_count=alias_occurrence_count,
        duplicate_alias_count=duplicate_alias_count,
        scope_excluded_count=scope_excluded_count,
        continued_shift_count=continued_shift_count,
        groups=tuple(group_diagnostics),
    )
    return IdentityArbitration(rows=all_rows, drops=all_drops, report=report)


class IdentityAliasResolver:
    """身份别名裁决器的面向对象入口（无状态纯算法包装，便于直接单测/注入）。

    持久化别名装载由 ``IdentityResolutionService.arbitrate`` 完成；本类只接收
    已带 ``IdentityAlias`` 事实的 ``IdentityOccurrence`` 并执行裁决。
    """

    def __init__(self) -> None:
        pass

    def choose_canonical(
        self,
        aliases: list[IdentityAlias] | tuple[IdentityAlias, ...],
        appointment_at: str,
    ) -> IdentityAlias | None:
        """选择预约时刻的规范归属别名。"""
        return choose_canonical_alias(aliases, appointment_at)

    def arbitrate(
        self,
        occurrences: list[IdentityOccurrence] | tuple[IdentityOccurrence, ...],
        appointment_at: str,
        category: str = "",
    ) -> IdentityArbitration:
        """执行分组归并与生效范围裁决。"""
        return arbitrate_occurrences(occurrences, appointment_at, category=category)

    #: 语义别名：部分调用方按「解析器」命名。
    resolve = arbitrate
