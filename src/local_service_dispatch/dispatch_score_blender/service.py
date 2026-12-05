"""全链路同城到家服务派单召回编排门面服务。"""

from __future__ import annotations

from pathlib import Path

from local_service_dispatch.booking_funnel_ledger.contracts import (
    FunnelStageDrop,
    VersionChecksumBundle,
)
from local_service_dispatch.booking_funnel_ledger.service import BookingFunnelLedgerService
from local_service_dispatch.core.dispatch_db import DispatchStorage, load_json_file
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
from local_service_dispatch.technician_roster_gate.contracts import (
    BlackoutPeriod,
    ShiftSlot,
)
from local_service_dispatch.technician_roster_gate.service import TechnicianRosterGateService


class DispatchScoreBlenderService:
    """编排地理网格定位、多路校准融合、门店 SLA、班次门禁、资质守护与账本归因。"""

    def __init__(
        self,
        geo_service: GeoGridLocatorService,
        recall_service: ServiceBranchRecallService,
        roster_service: TechnicianRosterGateService,
        license_service: LicenseExpiryGuardService,
        radius_service: RadiusSlaFilterService,
        ledger_service: BookingFunnelLedgerService,
        blend_weights: BlendWeights | None = None,
    ) -> None:
        self.geo_service = geo_service
        self.recall_service = recall_service
        self.roster_service = roster_service
        self.license_service = license_service
        self.radius_service = radius_service
        self.ledger_service = ledger_service
        self.blend_weights = (blend_weights or BlendWeights()).normalized()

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

    def execute_recall(self, request: DispatchRecallRequest) -> DispatchRecallResult:
        """执行完整派单召回漏斗并返回可预约召回单、剔除归因与版本快照。"""
        roster_state = self.roster_service.get_version_state()
        license_state = self.license_service.get_version_state()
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
            )
            telemetry = self.radius_service.get_cache_telemetry(
                roster_checksum=roster_state.roster_checksum,
                license_checksum=license_state.license_checksum,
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
            versions = VersionChecksumBundle(
                roster_version=roster_state.roster_version,
                roster_checksum=roster_state.roster_checksum,
                license_version=license_state.license_version,
                license_checksum=license_state.license_checksum,
                policy_fingerprint=policy_fp,
            )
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

        eligible_rows: list[dict[str, object]] = []
        for cand in recalled_candidates:
            r_dec = radius_summary.decisions[cand.tech_id]
            if not r_dec.eligible:
                drops.append(
                    FunnelStageDrop(
                        stage="radius_sla_filter",
                        tech_id=cand.tech_id,
                        store_id=cand.store_id,
                        reason=r_dec.reject_reason or "radius_sla_rejected",
                        detail=f"dist_km={r_dec.distance_km:.2f},eta_min={r_dec.estimated_eta_min:.1f}",
                    )
                )
                continue

            roster_eval = roster_verdicts[cand.tech_id]
            if not roster_eval.available:
                drops.append(
                    FunnelStageDrop(
                        stage="technician_roster_gate",
                        tech_id=cand.tech_id,
                        store_id=cand.store_id,
                        reason=roster_eval.block_reason or "roster_unavailable",
                        detail=f"roster_v={roster_eval.roster_version}",
                    )
                )
                continue

            lic_eval = license_verdicts[cand.tech_id]
            if not lic_eval.permitted:
                drops.append(
                    FunnelStageDrop(
                        stage="license_expiry_guard",
                        tech_id=cand.tech_id,
                        store_id=cand.store_id,
                        reason=lic_eval.block_reason or "license_blocked",
                        detail=f"license_v={lic_eval.license_version}",
                    )
                )
                continue

            profile = self.recall_service.get_profile(cand.tech_id)
            eligible_rows.append(
                {
                    "tech_id": cand.tech_id,
                    "tech_name": cand.tech_name,
                    "store_id": cand.store_id,
                    "distance_km": cand.distance_km,
                    "estimated_eta_min": r_dec.estimated_eta_min,
                    "fused_recall_score": cand.fused_score,
                    "eta_headroom_ratio": r_dec.eta_headroom_ratio,
                    "base_cert_trust": 0.85 if profile is None else profile.base_cert_trust,
                    "trust_multiplier": lic_eval.trust_multiplier,
                    "slack_minutes": roster_eval.slack_minutes,
                    "remaining_capacity": roster_eval.remaining_capacity,
                    "active_cert_id": lic_eval.active_cert_id or "",
                    "matched_shift_id": roster_eval.matched_shift_id or "",
                    "applied_embargo_level": lic_eval.applied_embargo_level,
                }
            )

        ranked_bookable = score_bookable_candidates(
            eligible_rows=eligible_rows,
            weights=self.blend_weights,
            top_k=request.top_k,
        )
        metrics = evaluate_dispatch_metrics_safe(
            ranked_tech_ids=[item.tech_id for item in ranked_bookable],
            relevant_tech_ids=request.relevant_tech_ids,
            total_recalled_count=len(recalled_candidates),
            top_k=request.top_k,
        )
        versions = VersionChecksumBundle(
            roster_version=roster_state.roster_version,
            roster_checksum=roster_state.roster_checksum,
            license_version=license_state.license_version,
            license_checksum=license_state.license_checksum,
            policy_fingerprint=radius_summary.policy_fingerprint,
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
        )


def build_dispatch_gateway(
    db_path: str | Path,
    config_path: str | Path,
    fleet_path: str | Path,
    seed_database: bool = True,
) -> tuple[DispatchScoreBlenderService, DispatchStorage]:
    """从配置与样例车队文件组装完整的 7 模块同城派单召回网关实例。"""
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

    if seed_database:
        if roster_service.get_version_state().shift_count == 0:
            shifts = [ShiftSlot.from_dict(s) for s in fleet_data.get("shifts", ())]
            blackouts = [BlackoutPeriod.from_dict(b) for b in fleet_data.get("blackouts", ())]
            roster_service.seed_roster(shifts=shifts, blackouts=blackouts)
        if license_service.get_version_state().cert_count == 0:
            certs = [QualificationCert.from_dict(c) for c in fleet_data.get("certificates", ())]
            embargoes = [EmbargoRule.from_dict(e) for e in fleet_data.get("embargoes", ())]
            license_service.seed_licenses(certificates=certs, embargoes=embargoes, strict_overlap=True)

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
    )
    return gateway, storage
