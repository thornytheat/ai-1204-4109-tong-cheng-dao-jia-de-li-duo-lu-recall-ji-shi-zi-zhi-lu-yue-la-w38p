"""全链路同城到家服务派单召回编排门面服务。

M6 编排 M1/M2/M3/M4/M5/M7，并在候选进入评分前经由 M8
``technician_identity_resolution`` 完成别名身份合一、门店归属生效范围裁决、
跨别名班次延续与资质范围过滤；同时提供幂等预约交付入口与未履约画像联动失效。
"""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any

from local_service_dispatch.booking_funnel_ledger.contracts import (
    FunnelStageDrop,
    VersionChecksumBundle,
)
from local_service_dispatch.booking_funnel_ledger.service import BookingFunnelLedgerService
from local_service_dispatch.core.dispatch_db import (
    DispatchGatewayError,
    DispatchStorage,
    load_json_file,
)
from local_service_dispatch.dispatch_score_blender.bookable_ranker import (
    evaluate_dispatch_metrics_safe,
    score_bookable_candidates,
)
from local_service_dispatch.dispatch_score_blender.contracts import (
    BlendWeights,
    DispatchRecallRequest,
    DispatchRecallResult,
)
from local_service_dispatch.geo_grid_locator.contracts import (
    CityServiceZone,
    GeoPoint,
    ServiceBranchNode,
)
from local_service_dispatch.geo_grid_locator.service import GeoGridLocatorService
from local_service_dispatch.license_expiry_guard.contracts import (
    EmbargoRule,
    QualificationCert,
)
from local_service_dispatch.license_expiry_guard.service import LicenseExpiryGuardService
from local_service_dispatch.radius_sla_filter.contracts import (
    SlaPolicyConfig,
    StoreOperatingRule,
)
from local_service_dispatch.radius_sla_filter.service import RadiusSlaFilterService
from local_service_dispatch.service_branch_recall.contracts import (
    ChannelWeights,
    TechnicianRecallProfile,
)
from local_service_dispatch.service_branch_recall.service import ServiceBranchRecallService
from local_service_dispatch.technician_identity_resolution.contracts import (
    INVALIDATION_LATE_DISPATCH_BAN,
    INVALIDATION_STORE_AFFILIATION_UPDATE,
    IdempotentDeliverableRecord,
    IdentityAlias,
)
from local_service_dispatch.technician_identity_resolution.identity_resolver import (
    IdentityOccurrence,
)
from local_service_dispatch.technician_identity_resolution.service import (
    IdentityResolutionService,
)
from local_service_dispatch.technician_roster_gate.contracts import (
    BlackoutPeriod,
    ShiftSlot,
)
from local_service_dispatch.technician_roster_gate.service import TechnicianRosterGateService


class IdempotentReplayResult:
    """幂等重试命中的历史交付结果：不重新执行漏斗、不新增候选与台账。"""

    def __init__(self, record: IdempotentDeliverableRecord) -> None:
        self._record = record
        payload = dict(record.result)
        payload["idempotent_replay"] = True
        payload["idempotency_key"] = record.idempotency_key
        payload["replayed_run_id"] = record.run_id
        self._payload = payload
        self.run_id = record.run_id
        self.request_id = record.request_id

    def to_dict(self) -> dict[str, Any]:
        return dict(self._payload)


class DispatchScoreBlenderService:
    """编排地理网格定位、多路校准融合、门店 SLA、班次门禁、资质守护、身份裁决与账本归因。"""

    def __init__(
        self,
        geo_service: GeoGridLocatorService,
        recall_service: ServiceBranchRecallService,
        roster_service: TechnicianRosterGateService,
        license_service: LicenseExpiryGuardService,
        radius_service: RadiusSlaFilterService,
        ledger_service: BookingFunnelLedgerService,
        blend_weights: BlendWeights | None = None,
        identity_service: IdentityResolutionService | None = None,
    ) -> None:
        self.geo_service = geo_service
        self.recall_service = recall_service
        self.roster_service = roster_service
        self.license_service = license_service
        self.radius_service = radius_service
        self.ledger_service = ledger_service
        self.blend_weights = (blend_weights or BlendWeights()).normalized()
        self.identity_service = identity_service or IdentityResolutionService(
            DispatchStorage(":memory:")
        )
        self._idempotency_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _idempotency_lock(self, key: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._idempotency_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._idempotency_locks[key] = lock
            return lock

    @property
    def identity_resolution_service(self) -> IdentityResolutionService:
        """身份别名裁决门面的语义化别名（与 ``identity_service`` 同一实例）。"""
        return self.identity_service

    @property
    def identity_gate(self) -> IdentityResolutionService:
        """身份门禁的简短别名。"""
        return self.identity_service

    def _build_branch_nodes(self, city_code: str) -> list[ServiceBranchNode]:
        profiles = self.recall_service.list_profiles(city_code=city_code)
        return [
            ServiceBranchNode(
                node_id=prof.tech_id,
                store_id=prof.store_id,
                city_code=prof.city_code,
                lat=prof.lat,
                lon=prof.lon,
                service_categories=prof.skills,
            )
            for prof in profiles
        ]

    def _version_bundle(
        self,
        roster_state: Any,
        license_state: Any,
        identity_state: Any,
        policy_fingerprint: str,
    ) -> VersionChecksumBundle:
        return VersionChecksumBundle(
            roster_version=roster_state.roster_version,
            roster_checksum=roster_state.roster_checksum,
            license_version=license_state.license_version,
            license_checksum=license_state.license_checksum,
            policy_fingerprint=policy_fingerprint,
            identity_version=identity_state.identity_version,
            identity_checksum=identity_state.identity_checksum,
        )

    def execute_recall(self, request: DispatchRecallRequest) -> DispatchRecallResult:
        """执行完整派单召回漏斗并返回可预约召回单、剔除归因与版本快照。"""
        roster_state = self.roster_service.get_version_state()
        license_state = self.license_service.get_version_state()
        identity_state = self.identity_service.get_version_state()
        nodes = self._build_branch_nodes(request.city_code)

        geo_report = self.geo_service.locate_candidates(
            city_code=request.city_code,
            customer_point=GeoPoint(lat=request.customer_lat, lon=request.customer_lon),
            nodes=nodes,
            service_category=request.service_category,
            raise_on_ood=False,
        )

        drops: list[FunnelStageDrop] = []
        if not geo_report.in_service_zone:
            policy_fp = self.radius_service.get_active_fingerprint(
                roster_checksum=roster_state.roster_checksum,
                license_checksum=license_state.license_checksum,
                identity_checksum=identity_state.identity_checksum,
            )
            telemetry = self.radius_service.get_cache_telemetry(
                roster_checksum=roster_state.roster_checksum,
                license_checksum=license_state.license_checksum,
                identity_checksum=identity_state.identity_checksum,
            )
            drops.append(
                FunnelStageDrop(
                    stage="geo_grid_locator",
                    tech_id="*",
                    store_id="*",
                    reason=geo_report.ood_reason or "out_of_service_zone",
                    detail=f"centroid_dist_km={geo_report.centroid_distance_km}",
                )
            )
            metrics = evaluate_dispatch_metrics_safe(
                ranked_tech_ids=[],
                relevant_tech_ids=request.relevant_tech_ids,
                total_recalled_count=0,
                top_k=request.top_k,
            )
            versions = self._version_bundle(roster_state, license_state, identity_state, policy_fp)
            ledger_entry = self.ledger_service.record_dispatch_run(
                request_id=request.request_id,
                city_code=request.city_code,
                service_category=request.service_category,
                appointment_at=request.appointment_at,
                geo_in_zone=False,
                recalled_count=0,
                bookable_count=0,
                metric_status=metrics.metric_status,
                versions=versions,
                drops=drops,
            )
            return DispatchRecallResult(
                run_id=ledger_entry.run_id,
                request_id=request.request_id,
                city_code=request.city_code,
                service_category=request.service_category,
                appointment_at=request.appointment_at,
                geo_in_zone=False,
                ood_reason=geo_report.ood_reason,
                bookable_candidates=(),
                dropped_candidates=tuple(d.to_dict() for d in drops),
                quality_metrics=metrics,
                versions=versions.to_dict(),
                cache_telemetry=telemetry.to_dict(),
                identity_resolution={
                    "group_count": 0,
                    "merged_person_count": 0,
                    "singleton_count": 0,
                    "alias_occurrence_count": 0,
                    "duplicate_alias_count": 0,
                    "scope_excluded_count": 0,
                    "continued_shift_count": 0,
                    "groups": [],
                },
            )

        recall_bundle = self.recall_service.recall_and_fuse(
            city_code=request.city_code,
            service_category=request.service_category,
            located_hits=list(geo_report.located_hits),
        )
        recalled_candidates = list(recall_bundle.candidates)

        radius_summary = self.radius_service.filter_candidates(
            candidates=[(c.tech_id, c.store_id, c.distance_km) for c in recalled_candidates],
            service_category=request.service_category,
            appointment_at=request.appointment_at,
            surge_level=request.surge_level,
            roster_checksum=roster_state.roster_checksum,
            license_checksum=license_state.license_checksum,
            identity_checksum=identity_state.identity_checksum,
        )
        tech_ids = [c.tech_id for c in recalled_candidates]
        roster_verdicts = self.roster_service.gate_candidates(
            tech_ids=tech_ids,
            appointment_at=request.appointment_at,
            duration_min=request.duration_min,
        )
        license_verdicts = self.license_service.verify_batch(
            tech_ids=tech_ids,
            category=request.service_category,
            appointment_at=request.appointment_at,
        )

        # M8：把每个别名候选的四维漏斗事实打包，交由身份层做合一与生效范围裁决。
        occurrences: list[IdentityOccurrence] = []
        for cand in recalled_candidates:
            profile = self.recall_service.get_profile(cand.tech_id)
            occurrences.append(
                IdentityOccurrence(
                    alias_id=cand.tech_id,
                    tech_name=cand.tech_name,
                    store_id=cand.store_id,
                    distance_km=cand.distance_km,
                    fused_recall_score=cand.fused_score,
                    base_cert_trust=0.85 if profile is None else profile.base_cert_trust,
                    radius=radius_summary.decisions[cand.tech_id],
                    roster=roster_verdicts[cand.tech_id],
                    license=license_verdicts[cand.tech_id],
                )
            )

        arbitration = self.identity_service.arbitrate(
            occurrences=occurrences,
            appointment_at=request.appointment_at,
            category=request.service_category,
        )
        drops.extend(arbitration.drops)
        eligible_rows = arbitration.rows
        identity_report = arbitration.report.to_dict()

        ranked_bookable = score_bookable_candidates(
            eligible_rows=eligible_rows,
            weights=self.blend_weights,
            top_k=request.top_k,
        )
        relevant_ids = self.identity_service.canonicalize_tech_ids(
            request.relevant_tech_ids, request.appointment_at
        )
        metrics = evaluate_dispatch_metrics_safe(
            ranked_tech_ids=[item.tech_id for item in ranked_bookable],
            relevant_tech_ids=relevant_ids,
            total_recalled_count=len(recalled_candidates),
            top_k=request.top_k,
        )
        versions = self._version_bundle(
            roster_state, license_state, identity_state, radius_summary.policy_fingerprint
        )
        ledger_entry = self.ledger_service.record_dispatch_run(
            request_id=request.request_id,
            city_code=request.city_code,
            service_category=request.service_category,
            appointment_at=request.appointment_at,
            geo_in_zone=True,
            recalled_count=len(recalled_candidates),
            bookable_count=len(ranked_bookable),
            metric_status=metrics.metric_status,
            versions=versions,
            drops=drops,
        )
        return DispatchRecallResult(
            run_id=ledger_entry.run_id,
            request_id=request.request_id,
            city_code=request.city_code,
            service_category=request.service_category,
            appointment_at=request.appointment_at,
            geo_in_zone=True,
            ood_reason=None,
            bookable_candidates=tuple(ranked_bookable),
            dropped_candidates=tuple(d.to_dict() for d in drops),
            quality_metrics=metrics,
            versions=versions.to_dict(),
            cache_telemetry=radius_summary.telemetry.to_dict(),
            identity_resolution=identity_report,
        )

    # ------------------------------------------------- idempotent delivery entry

    def execute_deliverable_recall(
        self,
        request: DispatchRecallRequest,
        idempotency_key: str | None = None,
    ) -> DispatchRecallResult | IdempotentReplayResult:
        """预约交付可约清单的幂等入口。

        相同幂等键（或相同 request_id+请求体摘要）的重试直接返回首次结果，
        不再执行漏斗、不新增候选、不写入新的账本 run；键相同但请求体不同
        时抛出 ``idempotency_key_conflict``。
        """
        key = (idempotency_key or request.idempotency_key or "").strip()
        if not key:
            key = self.identity_service.derive_idempotency_key(request)

        existing = self.identity_service.get_idempotent_record(key)
        if existing is not None:
            if existing.request_digest != self.identity_service.request_digest(request):
                raise DispatchGatewayError(
                    f"Idempotency key {key} was reused with a different request payload",
                    code="idempotency_key_conflict",
                )
            return IdempotentReplayResult(existing)

        with self._idempotency_lock(key):
            existing = self.identity_service.get_idempotent_record(key)
            if existing is not None:
                if existing.request_digest != self.identity_service.request_digest(request):
                    raise DispatchGatewayError(
                        f"Idempotency key {key} was reused with a different request payload",
                        code="idempotency_key_conflict",
                    )
                return IdempotentReplayResult(existing)

            result = self.execute_recall(request)
            profiles = self.identity_service.snapshot_unfulfilled_profiles(
                request_id=request.request_id,
                run_id=result.run_id,
                bookable_candidates=result.bookable_candidates,
            )
            report = dict(result.identity_resolution)
            report["idempotency"] = {
                "key": key,
                "replayed": False,
                "profile_count": len(profiles),
            }
            result.identity_resolution.clear()
            result.identity_resolution.update(report)

            payload = result.to_dict()
            payload["idempotency_key"] = key
            payload["idempotent_replay"] = False
            self.identity_service.save_idempotent_record(
                key=key,
                request=request,
                run_id=result.run_id,
                result=payload,
            )
            return result

    #: 语义化别名，便于不同调用方按「提交预约交付」命名。
    submit_appointment_deliverable = execute_deliverable_recall
    execute_idempotent_recall = execute_deliverable_recall

    # ------------------------------------------------- identity invalidation API

    def _current_fingerprint_bundle(self) -> tuple[str, dict[str, Any]]:
        roster_state = self.roster_service.get_version_state()
        license_state = self.license_service.get_version_state()
        identity_state = self.identity_service.get_version_state()
        fingerprint = self.radius_service.get_active_fingerprint(
            roster_checksum=roster_state.roster_checksum,
            license_checksum=license_state.license_checksum,
            identity_checksum=identity_state.identity_checksum,
        )
        telemetry = self.radius_service.get_cache_telemetry(
            roster_checksum=roster_state.roster_checksum,
            license_checksum=license_state.license_checksum,
            identity_checksum=identity_state.identity_checksum,
        )
        return fingerprint, telemetry.to_dict()

    def register_identity_aliases(self, payload: dict[str, Any]) -> dict[str, Any]:
        """批量登记别名身份事实并返回身份版本与稳定身份聚合视图。"""
        raw_aliases = payload.get("aliases")
        if isinstance(raw_aliases, list):
            alias_payloads = raw_aliases
        else:
            alias_payloads = [payload]
        mutations = self.identity_service.seed_aliases(alias_payloads)
        return {
            "mutations": [mutation.to_dict() for mutation in mutations],
            "state": self.identity_service.get_version_state().to_dict(),
            "persons": self.identity_service.list_person_summaries(),
        }

    def apply_store_affiliation_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        """上游门店归属更新：落新别名归属事实，必要时热更新门店规则，
        并让该稳定身份全部未履约画像在同一事件下同时失效。"""
        alias_raw = payload.get("alias") if isinstance(payload.get("alias"), dict) else payload
        alias = IdentityAlias.from_dict(alias_raw)
        alias_mutation = self.identity_service.register_alias(alias)

        store_update: dict[str, Any] | None = None
        store_payload = payload.get("store")
        if isinstance(store_payload, dict) and store_payload:
            store_rule = StoreOperatingRule.from_dict(store_payload)
            new_fp = self.radius_service.update_store(store_rule)
            store_update = {"store_id": store_rule.store_id, "policy_fingerprint": new_fp}

        event_id = str(payload["event_id"]) if payload.get("event_id") else None
        invalidation = self.identity_service.invalidate_person(
            person_id=alias.person_id,
            event_kind=INVALIDATION_STORE_AFFILIATION_UPDATE,
            reason=str(payload.get("reason") or f"store_affiliation_update:{alias.store_id}"),
            source_ref=str(payload.get("source_ref") or event_id or ""),
            payload={
                "alias_id": alias.alias_id,
                "new_store_id": alias.store_id,
                "alias_kind": alias.alias_kind,
                "valid_from": alias.valid_from,
                "valid_until": alias.valid_until,
            },
            event_id=event_id,
        )
        fingerprint, telemetry = self._current_fingerprint_bundle()
        return {
            "alias_mutation": alias_mutation.to_dict(),
            "store_update": store_update,
            "invalidation": invalidation.to_dict(),
            "policy_fingerprint": fingerprint,
            "cache_telemetry": telemetry,
        }

    def apply_fulfillment_invalidation(
        self,
        *,
        person_id: str | None = None,
        tech_id: str | None = None,
        event_kind: str = "manual",
        reason: str = "",
        source_ref: str = "",
        event_id: str | None = None,
        start_at: str | None = None,
        end_at: str | None = None,
        blackout_reason: str | None = None,
        write_roster_blackout: bool | None = None,
    ) -> dict[str, Any]:
        """迟到禁派/人工风控：定位稳定身份 -> 失效全部未履约画像 ->
        （迟到禁派）向该人全部别名写入半开区间封禁，使后续召回同步拦截。"""
        if not person_id and not tech_id:
            raise DispatchGatewayError(
                "fulfillment invalidation requires person_id or tech_id",
                code="invalidation_target_required",
            )
        target_person = (
            person_id
            if person_id
            else self.identity_service.resolve_person_id(str(tech_id))
        )
        resolved_event_id = event_id or f"IDV-{uuid.uuid4().hex[:12].upper()}"
        is_late_ban = event_kind == INVALIDATION_LATE_DISPATCH_BAN
        should_blackout = is_late_ban if write_roster_blackout is None else bool(
            write_roster_blackout
        )

        blackout_mutations: list[dict[str, Any]] = []
        blackout_alias_ids: list[str] = []
        if should_blackout:
            if not start_at or not end_at:
                raise DispatchGatewayError(
                    "late_dispatch_ban invalidation requires start_at and end_at window",
                    code="invalid_invalidation_window",
                )
            aliases = self.identity_service.list_aliases(person_id=target_person)
            target_tech_ids = [alias.alias_id for alias in aliases]
            if not target_tech_ids:
                target_tech_ids = [str(tech_id or target_person)]
            for alias_tech_id in target_tech_ids:
                blackout_id = f"BLK-LATE-{resolved_event_id}-{alias_tech_id}"[:120]
                blackout = BlackoutPeriod(
                    blackout_id=blackout_id,
                    tech_id=alias_tech_id,
                    start_at=start_at,
                    end_at=end_at,
                    reason=blackout_reason or f"late_dispatch_ban:{reason or event_kind}",
                )
                mutation = self.roster_service.add_blackout(blackout)
                blackout_mutations.append(mutation.to_dict())
                blackout_alias_ids.append(alias_tech_id)

        invalidation = self.identity_service.invalidate_person(
            person_id=target_person,
            event_kind=event_kind,
            reason=reason or event_kind,
            source_ref=source_ref,
            payload={
                "requested_tech_id": tech_id,
                "start_at": start_at,
                "end_at": end_at,
                "blackout_alias_ids": blackout_alias_ids,
            },
            event_id=resolved_event_id,
        )
        fingerprint, telemetry = self._current_fingerprint_bundle()
        return {
            "target_person_id": target_person,
            "invalidation": invalidation.to_dict(),
            "roster_blackouts": blackout_mutations,
            "policy_fingerprint": fingerprint,
            "cache_telemetry": telemetry,
        }


def build_dispatch_gateway(
    db_path: str | Path,
    config_path: str | Path,
    fleet_path: str | Path,
    seed_database: bool = True,
) -> tuple[DispatchScoreBlenderService, DispatchStorage]:
    """从配置与样例车队文件组装完整的 8 模块同城派单召回网关实例。"""
    config_data = load_json_file(config_path)
    fleet_data = load_json_file(fleet_path)
    storage = DispatchStorage(db_path)

    zones = [CityServiceZone.from_dict(z) for z in config_data.get("city_zones", ())]
    geo_service = GeoGridLocatorService(
        city_zones=zones,
        grid_precision=int(config_data.get("grid_precision", 5)),
    )

    ch_raw = config_data.get("channel_weights", {})
    ch_weights = ChannelWeights(
        proximity=float(ch_raw.get("proximity", 0.45)),
        rating=float(ch_raw.get("rating", 0.30)),
        repeat_booking=float(ch_raw.get("repeat_booking", 0.25)),
    )
    profiles = [TechnicianRecallProfile.from_dict(t) for t in fleet_data.get("technicians", ())]
    recall_service = ServiceBranchRecallService(
        profiles=profiles,
        weights=ch_weights,
        rrf_k=int(config_data.get("rrf_k", 45)),
    )

    roster_service = TechnicianRosterGateService(storage)
    license_service = LicenseExpiryGuardService(storage)
    ledger_service = BookingFunnelLedgerService(storage)
    identity_service = IdentityResolutionService(storage)

    if seed_database:
        if roster_service.get_version_state().shift_count == 0:
            shifts = [ShiftSlot.from_dict(s) for s in fleet_data.get("shifts", ())]
            blackouts = [BlackoutPeriod.from_dict(b) for b in fleet_data.get("blackouts", ())]
            roster_service.seed_roster(shifts=shifts, blackouts=blackouts)
        if license_service.get_version_state().cert_count == 0:
            certs = [QualificationCert.from_dict(c) for c in fleet_data.get("certificates", ())]
            embargoes = [EmbargoRule.from_dict(e) for e in fleet_data.get("embargoes", ())]
            license_service.seed_licenses(certificates=certs, embargoes=embargoes, strict_overlap=True)
        identity_aliases = fleet_data.get("identity_aliases", ())
        if identity_aliases and identity_service.get_version_state().alias_count == 0:
            identity_service.seed_aliases(identity_aliases)

    sla_cfg = SlaPolicyConfig.from_dict(
        config_data.get("sla", {}),
        policy_version=str(config_data.get("policy_version", "sla-2026.12-r1")),
    )
    stores = [StoreOperatingRule.from_dict(s) for s in fleet_data.get("stores", ())]
    radius_service = RadiusSlaFilterService(
        policy=sla_cfg,
        stores=stores,
        roster_service=roster_service,
        license_service=license_service,
        identity_service=identity_service,
    )

    blend_weights = BlendWeights.from_dict(config_data.get("blend_weights", {}))
    gateway = DispatchScoreBlenderService(
        geo_service=geo_service,
        recall_service=recall_service,
        roster_service=roster_service,
        license_service=license_service,
        radius_service=radius_service,
        ledger_service=ledger_service,
        blend_weights=blend_weights,
        identity_service=identity_service,
    )
    return gateway, storage
