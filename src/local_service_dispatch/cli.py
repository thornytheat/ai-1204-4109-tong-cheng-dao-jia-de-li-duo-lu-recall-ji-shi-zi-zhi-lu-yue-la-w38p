"""同城到家服务派单召回网关命令行工具（CLI）。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from local_service_dispatch.core.dispatch_db import (
    CertificateOverlapError,
    DispatchGatewayError,
    load_json_file,
)
from local_service_dispatch.dispatch_score_blender.contracts import DispatchRecallRequest
from local_service_dispatch.dispatch_score_blender.service import (
    DispatchScoreBlenderService,
    build_dispatch_gateway,
)
from local_service_dispatch.license_expiry_guard.contracts import (
    EmbargoRule,
    QualificationCert,
)
from local_service_dispatch.technician_roster_gate.contracts import (
    BlackoutPeriod,
    ShiftSlot,
)


def resolve_project_paths(
    config_override: str | None = None,
    data_dir_override: str | None = None,
) -> tuple[Path, Path]:
    """定位默认配置与样例数据目录，兼容项目根目录与容器内工作目录。"""
    pkg_root = Path(__file__).resolve().parents[2]
    config_path = Path(
        config_override
        or os.environ.get("DISPATCH_CONFIG_PATH")
        or (pkg_root / "configs" / "dispatch_sla.json")
    )
    data_dir = Path(
        data_dir_override
        or os.environ.get("DISPATCH_DATA_DIR")
        or (pkg_root / "sample_data")
    )
    return config_path, data_dir


def run_demo_scenario(
    gateway: DispatchScoreBlenderService,
    data_dir: Path,
) -> dict[str, Any]:
    """运行标准派单召回、资质吊销/临时封禁联动失效缓存并比对账本变迁。"""
    requests_data = load_json_file(data_dir / "home_service_requests.json")
    revocation_data = load_json_file(data_dir / "license_revocation_event.json")

    first_req = DispatchRecallRequest.from_dict(requests_data["requests"][0])
    second_req = DispatchRecallRequest.from_dict(requests_data["requests"][1])

    baseline = gateway.execute_recall(first_req)
    cached_repeat = gateway.execute_recall(first_req)
    shanghai_res = gateway.execute_recall(second_req)

    embargo = EmbargoRule.from_dict(revocation_data["license_revocation"])
    lic_mutation = gateway.license_service.apply_embargo(embargo)

    blackout = BlackoutPeriod.from_dict(revocation_data["roster_blackout"])
    roster_mutation = gateway.roster_service.add_blackout(blackout)

    after_revocation = gateway.execute_recall(first_req)
    transition = gateway.ledger_service.diff_version_transition(
        before_run_id=baseline.run_id,
        after_run_id=after_revocation.run_id,
    )
    summary = gateway.ledger_service.summarize_attribution()

    return {
        "scenario": "demo_normal_and_revocation_propagation",
        "baseline_recall": baseline.to_dict(),
        "cached_repeat_telemetry": cached_repeat.cache_telemetry,
        "shanghai_recall": shanghai_res.to_dict(),
        "mutations": {
            "license_revocation": lic_mutation.to_dict(),
            "roster_blackout": roster_mutation.to_dict(),
        },
        "after_revocation_recall": after_revocation.to_dict(),
        "version_transition": transition.to_dict(),
        "ledger_attribution": summary.to_dict(),
    }


def run_degraded_scenario(
    gateway: DispatchScoreBlenderService,
    data_dir: Path,
) -> dict[str, Any]:
    """运行 OOD 坐标、班次右边界、证书重叠冲突与零可预约降级四类脏输入场景。"""
    degraded_data = load_json_file(data_dir / "degraded_dispatch_cases.json")
    outcomes: list[dict[str, Any]] = []

    for case in degraded_data.get("cases", ()):
        case_id = str(case["case_id"])
        trap_id = str(case["trap"])
        if "conflicting_cert" in case:
            cert = QualificationCert.from_dict(case["conflicting_cert"])
            try:
                gateway.license_service.register_certificate(cert, strict_overlap=True)
                outcomes.append(
                    {
                        "case_id": case_id,
                        "trap": trap_id,
                        "blocked": False,
                        "reason": "unexpected_accept",
                    }
                )
            except CertificateOverlapError as exc:
                outcomes.append(
                    {
                        "case_id": case_id,
                        "trap": trap_id,
                        "blocked": True,
                        "error_code": exc.code,
                        "detail": str(exc),
                    }
                )
        else:
            req = DispatchRecallRequest.from_dict(case["request"])
            result = gateway.execute_recall(req)
            outcomes.append(
                {
                    "case_id": case_id,
                    "trap": trap_id,
                    "run_id": result.run_id,
                    "geo_in_zone": result.geo_in_zone,
                    "ood_reason": result.ood_reason,
                    "bookable_count": len(result.bookable_candidates),
                    "dropped_count": len(result.dropped_candidates),
                    "quality_metrics": result.quality_metrics.to_dict(),
                    "dropped_candidates": list(result.dropped_candidates),
                }
            )

    return {
        "scenario": "degraded_dirty_inputs",
        "case_count": len(outcomes),
        "cases": outcomes,
        "ledger_attribution": gateway.ledger_service.summarize_attribution().to_dict(),
    }


def run_identity_scenario(
    gateway: DispatchScoreBlenderService,
    data_dir: Path,
) -> dict[str, Any]:
    """运行 M8 身份别名归并场景：三别名合一、幂等重试、迟到禁派与归属更新联动失效。"""
    scenario = load_json_file(data_dir / "identity_alias_scenario.json")

    req1 = DispatchRecallRequest.from_dict(scenario["request"])
    key1 = str(scenario["idempotency_key"])

    first = gateway.execute_deliverable_recall(req1, idempotency_key=key1)
    first_dict = first.to_dict()
    first_run_id = first.run_id

    replay = gateway.execute_deliverable_recall(req1, idempotency_key=key1)
    replay_dict = replay.to_dict()

    req1_runs_after_retry = [
        run
        for run in gateway.ledger_service.list_recent_runs(limit=200)
        if run.request_id == req1.request_id
    ]
    retry_ledger_count = len(req1_runs_after_retry)

    candidates = list(first_dict.get("bookable_candidates", ()))
    chen_rows = [c for c in candidates if c.get("person_id") == "P-CHEN-LIQUN"]
    chen_tech_ids = [str(c.get("tech_id")) for c in chen_rows]
    drops = list(first_dict.get("dropped_candidates", ()))
    drop_reasons = [str(d.get("reason", "")) for d in drops]
    legacy_drop = next(
        (
            d
            for d in drops
            if d.get("tech_id") == "EMP-ID-MIG-0086" and d.get("reason") == "certificate_expired"
        ),
        None,
    )
    old_duplicate_drop = any(
        reason.startswith("duplicate_identity_alias:old_store") for reason in drop_reasons
    )

    active_chen_before_ban = gateway.identity_service.list_profiles(
        person_id="P-CHEN-LIQUN", status="active"
    )

    ban = gateway.apply_fulfillment_invalidation(
        person_id=scenario["late_dispatch_ban"]["person_id"],
        event_id=scenario["late_dispatch_ban"].get("event_id"),
        event_kind=scenario["late_dispatch_ban"].get("event_kind", "late_dispatch_ban"),
        reason=scenario["late_dispatch_ban"].get("reason", "late_dispatch_ban"),
        source_ref=scenario["late_dispatch_ban"].get("source_ref", ""),
        start_at=scenario["late_dispatch_ban"].get("start_at"),
        end_at=scenario["late_dispatch_ban"].get("end_at"),
        blackout_reason=scenario["late_dispatch_ban"].get("blackout_reason"),
    )
    active_chen_after_ban = gateway.identity_service.list_profiles(
        person_id="P-CHEN-LIQUN", status="active"
    )

    after_ban = gateway.execute_recall(req1)
    after_ban_ids = [c.tech_id for c in after_ban.bookable_candidates]

    req2 = DispatchRecallRequest.from_dict(scenario["second_request"])
    key2 = str(scenario["second_idempotency_key"])
    second = gateway.execute_deliverable_recall(req2, idempotency_key=key2)
    second_dict = second.to_dict()
    chen_second = [
        c for c in second_dict.get("bookable_candidates", ()) if c.get("person_id") == "P-CHEN-LIQUN"
    ]
    active_chen_before_affil = gateway.identity_service.list_profiles(
        person_id="P-CHEN-LIQUN", status="active"
    )

    affiliation = gateway.apply_store_affiliation_update(scenario["affiliation_update"])
    active_chen_after_affil = gateway.identity_service.list_profiles(
        person_id="P-CHEN-LIQUN", status="active"
    )

    canonical_chen = chen_rows[0] if chen_rows else {}
    checks = {
        "same_person_kept_single_occupancy": len(chen_rows) == 1 and chen_tech_ids == ["TECH-ID-NEW-02"],
        "canonical_uses_latest_new_store": canonical_chen.get("store_id") == "ST-BJ-NEW-88",
        "canonical_uses_in_scope_new_cert": canonical_chen.get("active_cert_id") == "CERT-ID-NEW-AC",
        "canonical_uses_current_shift": canonical_chen.get("matched_shift_id") == "SHF-ID-NEW-A",
        "old_store_alias_recorded_as_duplicate": old_duplicate_drop,
        "legacy_expired_cert_not_released": legacy_drop is not None,
        "control_technician_not_merged": any(c.get("tech_id") == "TECH-BJ-CTRL-301" for c in candidates),
        "retry_returns_same_run": replay_dict.get("idempotent_replay") is True
        and replay_dict.get("run_id") == first_run_id,
        "retry_adds_no_ledger_run": retry_ledger_count == 1,
        "late_ban_invalidates_unfulfilled_profile": (
            ban["invalidation"]["invalidated_profile_count"] >= 1
            and len(active_chen_after_ban) == 0
            and len(active_chen_before_ban) >= 1
        ),
        "late_ban_blackouts_all_aliases_and_blocks_rerecall": all(
            alias_id not in after_ban_ids
            for alias_id in ("TECH-ID-OLD-01", "TECH-ID-NEW-02", "EMP-ID-MIG-0086")
        ),
        "control_survives_late_ban": "TECH-BJ-CTRL-301" in after_ban_ids,
        "second_request_person_bookable_before_affiliation_update": len(chen_second) == 1,
        "affiliation_update_invalidates_pending_profile": (
            affiliation["invalidation"]["invalidated_profile_count"] >= 1
            and len(active_chen_after_affil) == 0
            and len(active_chen_before_affil) >= 1
        ),
    }

    return {
        "scenario": "identity_alias_resolution_and_idempotent_delivery",
        "all_checks_passed": all(checks.values()),
        "checks": checks,
        "phase1_first_deliverable": first_dict,
        "phase1_replay": {
            "run_id": replay_dict.get("run_id"),
            "idempotent_replay": replay_dict.get("idempotent_replay"),
            "bookable_count": replay_dict.get("bookable_count"),
        },
        "ledger_run_count_for_request_001_after_retry": retry_ledger_count,
        "late_dispatch_ban": ban,
        "after_late_ban_recall": {
            "run_id": after_ban.run_id,
            "bookable_candidate_ids": after_ban_ids,
            "bookable_count": len(after_ban.bookable_candidates),
            "cache_telemetry": after_ban.cache_telemetry,
            "dropped_candidates": list(after_ban.dropped_candidates),
        },
        "phase3_second_deliverable": second_dict,
        "affiliation_update": affiliation,
        "profile_audit": {
            "active_chen_after_phase1": [p.profile_id for p in active_chen_before_ban],
            "active_chen_after_late_ban": [p.profile_id for p in active_chen_after_ban],
            "active_chen_after_second_delivery": [p.profile_id for p in active_chen_before_affil],
            "active_chen_after_affiliation_update": [
                p.profile_id for p in active_chen_after_affil
            ],
        },
        "ledger_attribution": gateway.ledger_service.summarize_attribution().to_dict(),
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local_service_dispatch.cli",
        description="同城到家服务多路地理召回、技师班次履约封禁与资质过期拦截网关 CLI",
    )
    parser.add_argument("--db-path", default=":memory:", help="SQLite WAL 数据库路径（默认内存库）")
    parser.add_argument("--config", default=None, help="dispatch_sla.json 配置文件路径")
    parser.add_argument("--data-dir", default=None, help="sample_data 目录路径")

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("demo", help="执行标准到家派单召回及资质吊销/封禁联动演示")
    subparsers.add_parser("degraded", help="执行 OOD/班次边界/证书重叠/零可预约降级演示")
    subparsers.add_parser(
        "identity-demo",
        help="执行三别名身份合一、幂等重试、迟到禁派与门店归属更新联动失效演示",
    )

    p_recall = subparsers.add_parser("recall", help="按坐标与预约时段执行单次派单召回")
    p_recall.add_argument("--request-id", default="REQ-CLI-001")
    p_recall.add_argument("--city", required=True)
    p_recall.add_argument("--category", required=True)
    p_recall.add_argument("--lat", type=float, required=True)
    p_recall.add_argument("--lon", type=float, required=True)
    p_recall.add_argument("--appointment-at", required=True)
    p_recall.add_argument("--duration-min", type=int, default=60)
    p_recall.add_argument("--surge-level", type=float, default=0.2)
    p_recall.add_argument("--top-k", type=int, default=5)

    p_revoke = subparsers.add_parser("revoke-license", help="写入技师高优禁派/吊销规则")
    p_revoke.add_argument("--rule-id", required=True)
    p_revoke.add_argument("--tech-id", required=True)
    p_revoke.add_argument("--category", default="*")
    p_revoke.add_argument("--level", default="manual_revoke")
    p_revoke.add_argument("--reason", default="cli_manual_revocation")
    p_revoke.add_argument("--effective-from", required=True)
    p_revoke.add_argument("--effective-until", required=True)

    p_roster = subparsers.add_parser("update-roster", help="新增技师封禁窗口或更新值班班次")
    p_roster.add_argument("--kind", choices=["blackout", "shift"], default="blackout")
    p_roster.add_argument("--record-id", required=True)
    p_roster.add_argument("--tech-id", required=True)
    p_roster.add_argument("--start-at", required=True)
    p_roster.add_argument("--end-at", required=True)
    p_roster.add_argument("--reason", default="cli_roster_blackout")
    p_roster.add_argument("--max-jobs", type=int, default=2)
    p_roster.add_argument("--assigned-jobs", type=int, default=0)

    p_ledger = subparsers.add_parser("ledger", help="查询预约漏斗折损归因账本")
    p_ledger.add_argument("--limit", type=int, default=10)
    p_ledger.add_argument("--city", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    config_path, data_dir = resolve_project_paths(args.config, args.data_dir)
    fleet_name = (
        "identity_alias_fleet.json" if args.command == "identity-demo" else "technician_fleet.json"
    )
    fleet_path = data_dir / fleet_name

    gateway, storage = build_dispatch_gateway(
        db_path=args.db_path,
        config_path=config_path,
        fleet_path=fleet_path,
        seed_database=True,
    )
    try:
        if args.command == "demo":
            payload = run_demo_scenario(gateway, data_dir)
        elif args.command == "degraded":
            payload = run_degraded_scenario(gateway, data_dir)
        elif args.command == "identity-demo":
            payload = run_identity_scenario(gateway, data_dir)
        elif args.command == "recall":
            req = DispatchRecallRequest(
                request_id=args.request_id,
                city_code=args.city,
                service_category=args.category,
                customer_lat=args.lat,
                customer_lon=args.lon,
                appointment_at=args.appointment_at,
                duration_min=args.duration_min,
                surge_level=args.surge_level,
                top_k=args.top_k,
            )
            payload = gateway.execute_recall(req).to_dict()
        elif args.command == "revoke-license":
            rule = EmbargoRule(
                rule_id=args.rule_id,
                tech_id=args.tech_id,
                category=args.category,
                level=args.level,
                reason=args.reason,
                effective_from=args.effective_from,
                effective_until=args.effective_until,
            )
            mutation = gateway.license_service.apply_embargo(rule)
            payload = {
                "mutation": mutation.to_dict(),
                "new_policy_fingerprint": gateway.radius_service.get_active_fingerprint(),
            }
        elif args.command == "update-roster":
            if args.kind == "blackout":
                blk = BlackoutPeriod(
                    blackout_id=args.record_id,
                    tech_id=args.tech_id,
                    start_at=args.start_at,
                    end_at=args.end_at,
                    reason=args.reason,
                )
                mutation = gateway.roster_service.add_blackout(blk)
            else:
                shift = ShiftSlot(
                    shift_id=args.record_id,
                    tech_id=args.tech_id,
                    start_at=args.start_at,
                    end_at=args.end_at,
                    max_concurrent_jobs=args.max_jobs,
                    assigned_jobs=args.assigned_jobs,
                )
                mutation = gateway.roster_service.register_shift(shift)
            payload = {
                "mutation": mutation.to_dict(),
                "new_policy_fingerprint": gateway.radius_service.get_active_fingerprint(),
            }
        else:
            runs = gateway.ledger_service.list_recent_runs(limit=args.limit, city_code=args.city)
            summary = gateway.ledger_service.summarize_attribution(city_code=args.city)
            payload = {
                "summary": summary.to_dict(),
                "runs": [item.to_dict() for item in runs],
            }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    except DispatchGatewayError as exc:
        print(json.dumps({"error": exc.code, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    finally:
        storage.close()


if __name__ == "__main__":
    sys.exit(main())
