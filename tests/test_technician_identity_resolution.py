"""M8 technician_identity_resolution 单元 + 端到端测试。

覆盖需求锚点：
- TRAP-61：同一技师旧店/新店/迁移前工号三别名只保留一次可履约占用，
  旧班次与失效资质不得随别名放行；身份事实按生效范围仲裁（身份合一、班次随人、
  资质限定当前门店归属）。
- TRAP-62：迟到禁派或上游门店归属更新让该人全部未履约画像同时失效，
  并跨别名写入封禁/刷新身份版本与策略指纹。
- TRAP-63：同一请求幂等重试不新增候选与台账（同键同结果同 run_id）。
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from local_service_dispatch.api import route_http
from local_service_dispatch.cli import main as cli_main
from local_service_dispatch.core.dispatch_db import DispatchGatewayError
from local_service_dispatch.dispatch_score_blender.contracts import DispatchRecallRequest
from local_service_dispatch.dispatch_score_blender.service import build_dispatch_gateway
from local_service_dispatch.technician_identity_resolution.contracts import (
    IdentityAlias,
    normalize_alias_kind,
)
from local_service_dispatch.technician_identity_resolution.identity_resolver import (
    IdentityOccurrence,
    arbitrate_occurrences,
    choose_canonical_alias,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "configs" / "dispatch_sla.json"
IDENTITY_FLEET_PATH = PROJECT_ROOT / "sample_data" / "identity_alias_fleet.json"
DEFAULT_FLEET_PATH = PROJECT_ROOT / "sample_data" / "technician_fleet.json"

SCENARIO_REQUEST = DispatchRecallRequest(
    request_id="REQ-IDENTITY-TEST-01",
    city_code="BJ",
    service_category="ac_repair",
    customer_lat=39.9050,
    customer_lon=116.4600,
    appointment_at="2026-12-04T04:30:00Z",
    duration_min=60,
    surge_level=0.2,
    top_k=5,
    relevant_tech_ids=("TECH-ID-OLD-01", "TECH-ID-NEW-02", "EMP-ID-MIG-0086"),
)


def _verdict_stubs(
    *,
    radius_eligible: bool = True,
    roster_available: bool = True,
    license_permitted: bool = True,
    roster_reason: str | None = None,
    license_reason: str | None = None,
    blackout_id: str | None = None,
    shift_id: str = "SHF-X",
    cert_id: str = "CERT-X",
    trust: float = 1.0,
    embargo_level: str | None = None,
    slack: float = 120.0,
    capacity: int = 2,
):
    radius = SimpleNamespace(
        eligible=radius_eligible,
        reject_reason=None if radius_eligible else "exceeds_surge_radius_limit",
        distance_km=1.0,
        estimated_eta_min=12.0,
        eta_headroom_ratio=0.7,
        store_id="ST-CANON",
    )
    roster = SimpleNamespace(
        available=roster_available,
        block_reason=(
            roster_reason
            if roster_reason is not None
            else (None if roster_available else "no_active_shift")
        ),
        roster_version=1,
        blocking_blackout_id=blackout_id,
        slack_minutes=slack,
        remaining_capacity=capacity if roster_available else 0,
        matched_shift_id=shift_id if roster_available else None,
    )
    license_verdict = SimpleNamespace(
        permitted=license_permitted,
        block_reason=(
            license_reason
            if license_reason is not None
            else (None if license_permitted else "missing_active_certificate")
        ),
        license_version=1,
        active_cert_id=cert_id if license_permitted else None,
        applied_embargo_id="EMB-X" if embargo_level else None,
        applied_embargo_level=embargo_level,
        trust_multiplier=trust if license_permitted else 0.0,
    )
    return radius, roster, license_verdict


def _occ(
    alias_id: str,
    *,
    person_id: str = "P-1",
    alias: IdentityAlias | None = None,
    linked: bool = True,
    store_id: str = "ST-CANON",
    **stub_kwargs,
) -> IdentityOccurrence:
    radius, roster, license_verdict = _verdict_stubs(**stub_kwargs)
    if alias is not None:
        radius.store_id = alias.store_id or store_id
    return IdentityOccurrence(
        alias_id=alias_id,
        tech_name="陈立群",
        store_id=(alias.store_id if alias is not None and alias.store_id else store_id),
        distance_km=1.0,
        fused_recall_score=0.9,
        base_cert_trust=0.9,
        radius=radius,
        roster=roster,
        license=license_verdict,
        person_id=person_id,
        alias=alias,
        linked=linked,
    )


def _alias(
    alias_id: str,
    *,
    kind: str,
    store_id: str = "ST-NEW",
    valid_from: str = "2026-01-01T00:00:00Z",
    valid_until: str = "2099-01-01T00:00:00Z",
    status: str = "active",
    priority: int = 50,
) -> IdentityAlias:
    return IdentityAlias(
        alias_id=alias_id,
        person_id="P-1",
        alias_kind=kind,
        store_id=store_id,
        display_name="陈立群",
        valid_from=valid_from,
        valid_until=valid_until,
        status=status,
        arbitration_priority=priority,
        updated_at="2026-11-15T00:00:00Z",
    )


class TestIdentityAliasContracts(unittest.TestCase):
    def test_half_open_affiliation_window_boundaries(self) -> None:
        alias = _alias("A", kind="new_store", valid_from="2026-11-15T00:00:00Z",
                      valid_until="2026-12-04T00:00:00Z")
        self.assertTrue(alias.effective_at("2026-11-15T00:00:00Z"))  # 左闭
        self.assertTrue(alias.effective_at("2026-12-03T23:59:59Z"))
        self.assertFalse(alias.effective_at("2026-12-04T00:00:00Z"))  # 右开

    def test_empty_window_bounds_are_open_ended(self) -> None:
        alias = _alias("A", kind="store_employee", valid_from="", valid_until="")
        self.assertTrue(alias.effective_at("2026-12-04T04:30:00Z"))

    def test_normalize_alias_kind_accepts_chinese_and_legacy_synonyms(self) -> None:
        self.assertEqual(normalize_alias_kind("旧店"), "old_store")
        self.assertEqual(normalize_alias_kind("新店工号"), "new_store")
        self.assertEqual(normalize_alias_kind("迁移前工号"), "legacy_employee_id")
        self.assertEqual(normalize_alias_kind("weird_external"), "unknown")
        alias = IdentityAlias.from_dict(
            {"alias_id": "X1", "person_id": "P1", "id_type": "old_store_id", "store_id": "S1"}
        )
        self.assertEqual(alias.alias_kind, "old_store")


class TestIdentityArbitrationEngine(unittest.TestCase):
    MOMENT = "2026-12-04T04:30:00Z"

    def test_canonical_alias_prefers_effective_latest_store(self) -> None:
        old = _alias("OLD", kind="old_store", store_id="ST-OLD",
                     valid_until="2026-09-30T23:59:59Z", status="superseded", priority=20)
        legacy = _alias("LEG", kind="legacy_employee_id", store_id="ST-OLD",
                        valid_until="2026-11-15T00:00:00Z", status="retired", priority=10)
        new = _alias("NEW", kind="new_store", store_id="ST-NEW", priority=100)
        chosen = choose_canonical_alias([old, legacy, new], self.MOMENT)
        self.assertEqual(chosen.alias_id, "NEW")

    def test_trap61_three_aliases_collapse_to_one_canonical_occupancy(self) -> None:
        old = _occ(
            "TECH-ID-OLD-01",
            alias=_alias("TECH-ID-OLD-01", kind="old_store", store_id="ST-OLD",
                         valid_until="2026-09-30T23:59:59Z", status="superseded", priority=20),
            shift_id="SHF-OLD", cert_id="CERT-OLD-VALID-BUT-OUT-OF-SCOPE",
            store_id="ST-OLD",
        )
        legacy = _occ(
            "EMP-ID-MIG-0086",
            alias=_alias("EMP-ID-MIG-0086", kind="legacy_employee_id", store_id="ST-OLD",
                         valid_until="2026-11-15T00:00:00Z", status="retired", priority=10),
            shift_id="SHF-LEG", cert_id="CERT-LEG",
            store_id="ST-OLD",
        )
        new = _occ(
            "TECH-ID-NEW-02",
            alias=_alias("TECH-ID-NEW-02", kind="new_store", store_id="ST-NEW", priority=100),
            shift_id="SHF-NEW", cert_id="CERT-NEW",
            store_id="ST-NEW",
        )
        result = arbitrate_occurrences([old, legacy, new], self.MOMENT, "ac_repair")
        self.assertEqual(len(result.rows), 1)
        row = result.rows[0]
        self.assertEqual(row["tech_id"], "TECH-ID-NEW-02")
        self.assertEqual(row["store_id"], "ST-NEW")
        self.assertEqual(row["matched_shift_id"], "SHF-NEW")
        self.assertEqual(row["active_cert_id"], "CERT-NEW")
        self.assertEqual(row["person_id"], "P-1")
        self.assertEqual(result.report.merged_person_count, 1)
        self.assertEqual(result.report.duplicate_alias_count, 2)
        reasons = [d.reason for d in result.drops]
        self.assertIn("duplicate_identity_alias:old_store", reasons)
        self.assertIn("duplicate_identity_alias:legacy_employee_id", reasons)
        # 旧店窗口已失效：其未过期证书被判定范围外，绝不能成为 canonical 证书。
        self.assertEqual(result.report.scope_excluded_count, 2)
        self.assertNotIn("CERT-OLD-VALID-BUT-OUT-OF-SCOPE", [r["active_cert_id"] for r in result.rows])

    def test_historical_shift_carried_by_person_when_canonical_lacks_shift(self) -> None:
        # 规范新店别名有在范围资质但自身无班次；迁移前工号（同当前门店、窗口有效）
        # 持有覆盖班次 -> 班次事实随稳定身份延续，仍只产出一条占用。
        new_alias = _alias("TECH-NEW", kind="new_store", store_id="ST-NEW", priority=100)
        new = _occ(
            "TECH-NEW", alias=new_alias, store_id="ST-NEW",
            roster_available=False, roster_reason="no_active_shift",
            shift_id=None,
        )
        legacy_alias = _alias(
            "EMP-LEG", kind="legacy_employee_id", store_id="ST-NEW",
            valid_from="2020-01-01T00:00:00Z", valid_until="2099-01-01T00:00:00Z",
            status="active", priority=10,
        )
        legacy = _occ(
            "EMP-LEG", alias=legacy_alias, store_id="ST-NEW",
            shift_id="SHF-LEGACY-CONTINUED", cert_id="CERT-LEG", slack=300.0, capacity=1,
        )
        result = arbitrate_occurrences([new, legacy], self.MOMENT, "ac_repair")
        self.assertEqual(len(result.rows), 1)
        row = result.rows[0]
        self.assertEqual(row["tech_id"], "TECH-NEW")  # 几何/归属仍对齐新店
        self.assertEqual(row["matched_shift_id"], "SHF-LEGACY-CONTINUED")
        self.assertEqual(row["continued_shift_from"], "EMP-LEG")
        self.assertEqual(result.report.continued_shift_count, 1)
        # 规范别名自身的班次缺失仍在原排班阶段留痕。
        self.assertTrue(
            any(d.stage == "technician_roster_gate" and d.tech_id == "TECH-NEW" for d in result.drops)
        )

    def test_person_level_blackout_on_old_alias_vetoes_new_identity(self) -> None:
        old = _occ(
            "TECH-OLD", alias=_alias("TECH-OLD", kind="old_store", store_id="ST-OLD",
                                     valid_until="2026-09-30T00:00:00Z", status="superseded"),
            roster_available=False,
            roster_reason="roster_blackout:safe_driving_training",
            blackout_id="BLK-OLD-1",
        )
        new = _occ("TECH-NEW", alias=_alias("TECH-NEW", kind="new_store", store_id="ST-NEW"),
                   store_id="ST-NEW")
        result = arbitrate_occurrences([old, new], self.MOMENT)
        self.assertEqual(result.rows, [])
        self.assertTrue(
            any("person_identity_blocked:roster_blackout" in d.reason for d in result.drops)
        )

    def test_hard_embargo_on_legacy_alias_follows_person_across_aliases(self) -> None:
        legacy = _occ(
            "EMP-LEG",
            alias=_alias("EMP-LEG", kind="legacy_employee_id", store_id="ST-NEW"),
            license_permitted=False,
            license_reason="license_embargo:regulatory_ban:permit_revoked",
            embargo_level="regulatory_ban",
        )
        new = _occ("TECH-NEW", alias=_alias("TECH-NEW", kind="new_store", store_id="ST-NEW"),
                   store_id="ST-NEW")
        result = arbitrate_occurrences([legacy, new], self.MOMENT)
        self.assertEqual(result.rows, [])
        self.assertTrue(
            any("person_identity_blocked:license_embargo:regulatory_ban" in d.reason
                for d in result.drops)
        )

    def test_all_affiliations_expired_rejects_old_store_delivery(self) -> None:
        old = _occ(
            "TECH-OLD",
            alias=_alias("TECH-OLD", kind="old_store", store_id="ST-OLD",
                         valid_until="2026-09-30T00:00:00Z", status="superseded"),
            store_id="ST-OLD",
        )
        legacy = _occ(
            "EMP-LEG",
            alias=_alias("EMP-LEG", kind="legacy_employee_id", store_id="ST-OLD",
                          valid_until="2026-11-15T00:00:00Z", status="retired"),
            store_id="ST-OLD",
        )
        result = arbitrate_occurrences([old, legacy], self.MOMENT)
        self.assertEqual(result.rows, [])
        self.assertTrue(
            any(d.reason == "identity_no_effective_store_affiliation" for d in result.drops)
        )

    def test_out_of_scope_old_cert_cannot_qualify_new_order(self) -> None:
        # 规范新店别名自身无有效证书；唯一持证别名是归属已失效的旧店别名。
        new = _occ(
            "TECH-NEW", alias=_alias("TECH-NEW", kind="new_store", store_id="ST-NEW"),
            store_id="ST-NEW",
            license_permitted=False, license_reason="missing_active_certificate",
        )
        old = _occ(
            "TECH-OLD",
            alias=_alias("TECH-OLD", kind="old_store", store_id="ST-OLD",
                         valid_until="2026-09-30T00:00:00Z", status="superseded"),
            store_id="ST-OLD", cert_id="CERT-OLD-VALID",
        )
        result = arbitrate_occurrences([new, old], self.MOMENT)
        self.assertEqual(result.rows, [])
        self.assertTrue(
            any(d.reason == "identity_qualification_out_of_scope" for d in result.drops)
        )

    def test_unlinked_single_candidate_passes_through_unchanged(self) -> None:
        solo = _occ("TECH-SOLO", linked=False, person_id="TECH-SOLO",
                    alias=None, store_id="ST-1")
        result = arbitrate_occurrences([solo], self.MOMENT)
        self.assertEqual(len(result.rows), 1)
        self.assertEqual(result.rows[0]["tech_id"], "TECH-SOLO")
        self.assertIsNone(result.rows[0]["canonical_alias_kind"])
        self.assertEqual(result.report.merged_person_count, 0)
        self.assertEqual(result.report.singleton_count, 1)


class TestIdentityAliasGatewayIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.tmpdir.name) / "identity.sqlite3"
        self.gateway, self.storage = build_dispatch_gateway(
            self.db_file, CONFIG_PATH, IDENTITY_FLEET_PATH, seed_database=True
        )

    def tearDown(self) -> None:
        self.storage.close()
        self.tmpdir.cleanup()

    def _deliver(self, request=SCENARIO_REQUEST, key="KEY-TEST-001"):
        return self.gateway.execute_deliverable_recall(request, idempotency_key=key)

    def test_trap61_headline_scenario_one_occupancy_and_scope_arbitration(self) -> None:
        result = self._deliver()
        body = result.to_dict()
        chen = [c for c in body["bookable_candidates"] if c["person_id"] == "P-CHEN-LIQUN"]
        self.assertEqual(len(chen), 1)
        canonical = chen[0]
        self.assertEqual(canonical["tech_id"], "TECH-ID-NEW-02")
        self.assertEqual(canonical["store_id"], "ST-BJ-NEW-88")
        self.assertEqual(canonical["canonical_alias_kind"], "new_store")
        self.assertEqual(canonical["active_cert_id"], "CERT-ID-NEW-AC")
        self.assertEqual(canonical["matched_shift_id"], "SHF-ID-NEW-A")
        self.assertEqual(
            sorted(canonical["identity_alias_ids"]),
            sorted(["TECH-ID-OLD-01", "TECH-ID-NEW-02", "EMP-ID-MIG-0086"]),
        )
        # 对照技师是独立身份，不被误并。
        self.assertIn("TECH-BJ-CTRL-301", [c["tech_id"] for c in body["bookable_candidates"]])

        reasons = [(d["stage"], d["tech_id"], d["reason"]) for d in body["dropped_candidates"]]
        self.assertIn(
            ("technician_identity_resolution", "TECH-ID-OLD-01",
             "duplicate_identity_alias:old_store"),
            reasons,
        )
        self.assertIn(
            ("license_expiry_guard", "EMP-ID-MIG-0086", "certificate_expired"),
            reasons,
        )
        report = body["identity_resolution"]
        self.assertEqual(report["merged_person_count"], 1)
        self.assertEqual(report["duplicate_alias_count"], 1)
        self.assertEqual(report["scope_excluded_count"], 1)

        profiles = self.gateway.identity_service.list_profiles(person_id="P-CHEN-LIQUN")
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0].status, "active")
        self.assertEqual(profiles[0].canonical_tech_id, "TECH-ID-NEW-02")

    def test_trap63_same_request_retry_adds_no_candidate_or_ledger(self) -> None:
        first = self._deliver(key="KEY-IDEM-001")
        first_body = first.to_dict()
        first_run_id = first.run_id
        runs_before = [
            r for r in self.gateway.ledger_service.list_recent_runs(limit=200)
            if r.request_id == SCENARIO_REQUEST.request_id
        ]
        self.assertEqual(len(runs_before), 1)

        replay = self._deliver(key="KEY-IDEM-001")
        replay_body = replay.to_dict()
        self.assertTrue(replay_body["idempotent_replay"])
        self.assertEqual(replay_body["run_id"], first_run_id)
        self.assertEqual(
            [c["tech_id"] for c in replay_body["bookable_candidates"]],
            [c["tech_id"] for c in first_body["bookable_candidates"]],
        )
        # 候选载荷完全一致（含评分与身份谱系）。
        self.assertEqual(replay_body["bookable_candidates"], first_body["bookable_candidates"])

        runs_after = [
            r for r in self.gateway.ledger_service.list_recent_runs(limit=200)
            if r.request_id == SCENARIO_REQUEST.request_id
        ]
        self.assertEqual(len(runs_after), 1)
        record = self.gateway.identity_service.get_idempotent_record("KEY-IDEM-001")
        self.assertIsNotNone(record)
        self.assertEqual(record.run_id, first_run_id)

    def test_idempotency_key_reuse_with_different_payload_conflicts(self) -> None:
        self._deliver(key="KEY-CONFLICT")
        changed = DispatchRecallRequest(
            request_id=SCENARIO_REQUEST.request_id,
            city_code="BJ",
            service_category="ac_repair",
            customer_lat=39.9050,
            customer_lon=116.4600,
            appointment_at="2026-12-04T05:30:00Z",  # 不同请求体
            duration_min=60,
            surge_level=0.2,
            top_k=5,
        )
        with self.assertRaises(DispatchGatewayError) as ctx:
            self.gateway.execute_deliverable_recall(changed, idempotency_key="KEY-CONFLICT")
        self.assertEqual(ctx.exception.code, "idempotency_key_conflict")

    def test_trap62_late_dispatch_ban_invalidates_profiles_and_blocks_all_aliases(self) -> None:
        first = self._deliver(key="KEY-BAN-001")
        self.assertEqual(len(first.to_dict()["bookable_candidates"]), 2)

        result = self.gateway.apply_fulfillment_invalidation(
            person_id="P-CHEN-LIQUN",
            event_id="IDV-TEST-LATE-1",
            event_kind="late_dispatch_ban",
            reason="late_arrival_violation",
            source_ref="ORDER-LATE-1",
            start_at="2026-12-04T04:00:00Z",
            end_at="2026-12-04T06:00:00Z",
        )
        self.assertEqual(
            result["invalidation"]["invalidated_profile_ids"],
            [f"PRF-{first.run_id}-01"],
        )
        self.assertEqual(len(result["roster_blackouts"]), 3)  # 三个别名各写一条封禁
        active = self.gateway.identity_service.list_profiles(
            person_id="P-CHEN-LIQUN", status="active"
        )
        self.assertEqual(active, [])
        invalidated = self.gateway.identity_service.list_profiles(
            person_id="P-CHEN-LIQUN", status="invalidated"
        )
        self.assertEqual(len(invalidated), 1)
        self.assertEqual(invalidated[0].invalidation_event_id, "IDV-TEST-LATE-1")

        after = self.gateway.execute_recall(SCENARIO_REQUEST)
        ids = [c.tech_id for c in after.bookable_candidates]
        self.assertNotIn("TECH-ID-OLD-01", ids)
        self.assertNotIn("TECH-ID-NEW-02", ids)
        self.assertNotIn("EMP-ID-MIG-0086", ids)
        self.assertIn("TECH-BJ-CTRL-301", ids)
        # 排班版本推进驱动复合策略指纹失效半径缓存。
        self.assertGreaterEqual(after.cache_telemetry["invalidations"], 1)

    def test_trap62_affiliation_update_invalidates_pending_profiles(self) -> None:
        morning = DispatchRecallRequest(
            request_id="REQ-IDENTITY-AM-02",
            city_code="BJ",
            service_category="ac_repair",
            customer_lat=39.9050,
            customer_lon=116.4600,
            appointment_at="2026-12-04T09:00:00Z",
            duration_min=60,
            surge_level=0.1,
            top_k=5,
        )
        second = self.gateway.execute_deliverable_recall(morning, idempotency_key="KEY-AFFIL-002")
        chen = [c for c in second.to_dict()["bookable_candidates"] if c["person_id"] == "P-CHEN-LIQUN"]
        self.assertEqual(len(chen), 1)
        active_before = self.gateway.identity_service.list_profiles(
            person_id="P-CHEN-LIQUN", status="active"
        )
        self.assertEqual(len(active_before), 1)

        fp_before = self.gateway.radius_service.get_active_fingerprint()
        update = {
            "event_id": "IDV-TEST-AFFIL-2",
            "person_id": "P-CHEN-LIQUN",
            "alias_id": "TECH-ID-NEW-02",
            "alias_kind": "new_store",
            "store_id": "ST-BJ-NEW-88",
            "valid_from": "2026-11-15T00:00:00Z",
            "valid_until": "2099-12-31T23:59:59Z",
            "status": "active",
            "arbitration_priority": 100,
            "reason": "upstream_store_affiliation_sync",
        }
        result = self.gateway.apply_store_affiliation_update(update)
        self.assertGreaterEqual(result["invalidation"]["invalidated_profile_count"], 1)
        self.assertEqual(
            self.gateway.identity_service.list_profiles(person_id="P-CHEN-LIQUN", status="active"),
            [],
        )
        fp_after = result["policy_fingerprint"]
        self.assertNotEqual(fp_before, fp_after)
        events = self.gateway.identity_service.list_invalidation_events(person_id="P-CHEN-LIQUN")
        self.assertIn("store_affiliation_update", [e.event_kind for e in events])

    def test_http_identity_and_deliverable_routes_cover_full_flow(self) -> None:
        code, body = route_http(
            self.gateway,
            "POST",
            "/api/appointment/deliverable",
            {
                "request_id": "REQ-HTTP-ID-01",
                "city_code": "BJ",
                "service_category": "ac_repair",
                "customer_lat": 39.9050,
                "customer_lon": 116.4600,
                "appointment_at": "2026-12-04T04:30:00Z",
                "duration_min": 60,
                "surge_level": 0.2,
                "top_k": 5,
                "idempotency_key": "HTTP-KEY-1",
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["bookable_count"], 2)
        self.assertFalse(body.get("idempotent_replay"))

        code, replay = route_http(
            self.gateway,
            "POST",
            "/api/appointment/deliverable",
            {
                "request_id": "REQ-HTTP-ID-01",
                "city_code": "BJ",
                "service_category": "ac_repair",
                "customer_lat": 39.9050,
                "customer_lon": 116.4600,
                "appointment_at": "2026-12-04T04:30:00Z",
                "duration_min": 60,
                "surge_level": 0.2,
                "top_k": 5,
                "idempotency_key": "HTTP-KEY-1",
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["run_id"], body["run_id"])

        code, persons = route_http(self.gateway, "GET", "/api/identity/persons")
        self.assertEqual(code, 200)
        chen = next(p for p in persons["persons"] if p["person_id"] == "P-CHEN-LIQUN")
        self.assertEqual(chen["alias_count"], 3)
        self.assertEqual(chen["canonical_alias_id"], "TECH-ID-NEW-02")

        code, inv = route_http(
            self.gateway,
            "POST",
            "/api/fulfillment/invalidate",
            {
                "event_id": "IDV-HTTP-LATE-1",
                "person_id": "P-CHEN-LIQUN",
                "event_kind": "late_dispatch_ban",
                "reason": "http_late_ban",
                "start_at": "2026-12-04T04:00:00Z",
                "end_at": "2026-12-04T06:00:00Z",
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(inv["invalidation"]["invalidated_profile_count"], 1)

        code, profiles = route_http(
            self.gateway, "GET", "/api/fulfillment/profiles?person_id=P-CHEN-LIQUN&status=invalidated"
        )
        self.assertEqual(code, 200)
        self.assertGreaterEqual(profiles["count"], 1)

        code, routes = route_http(self.gateway, "GET", "/routes")
        self.assertEqual(code, 200)
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/appointment/deliverable", paths)
        self.assertIn("/api/identity/affiliation/update", paths)
        self.assertIn("/api/fulfillment/invalidate", paths)

    def test_register_new_alias_via_api_and_person_summary(self) -> None:
        code, body = route_http(
            self.gateway,
            "POST",
            "/api/identity/aliases",
            {
                "aliases": [
                    {
                        "alias_id": "TECH-NEW-PERSON-9",
                        "person_id": "P-NEW-9",
                        "alias_kind": "new_store",
                        "store_id": "ST-BJ-NEW-88",
                        "valid_from": "2026-12-01T00:00:00Z",
                        "valid_until": "2099-01-01T00:00:00Z",
                        "status": "active",
                        "arbitration_priority": 100,
                    }
                ]
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["state"]["alias_count"], 4)
        persons = {p["person_id"]: p for p in body["persons"]}
        self.assertIn("P-NEW-9", persons)


class TestIdentityCliScenario(unittest.TestCase):
    def test_cli_identity_demo_runs_all_checks_green(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--db-path", ":memory:", "identity-demo"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["scenario"], "identity_alias_resolution_and_idempotent_delivery")
        self.assertTrue(parsed["all_checks_passed"], json.dumps(parsed["checks"], ensure_ascii=False))
        self.assertEqual(
            parsed["checks"]["same_person_kept_single_occupancy"], True
        )
        self.assertEqual(parsed["ledger_run_count_for_request_001_after_retry"], 1)


class TestDefaultFleetRemainsUnchangedWithoutIdentityAliases(unittest.TestCase):
    def test_default_fleet_recall_has_no_identity_merges_and_candidate_shape_extended(self) -> None:
        gateway, storage = build_dispatch_gateway(
            ":memory:", CONFIG_PATH, DEFAULT_FLEET_PATH, seed_database=True
        )
        try:
            req = DispatchRecallRequest(
                request_id="REQ-DEFAULT-IDENTITY-COMPAT",
                city_code="BJ",
                service_category="ac_repair",
                customer_lat=39.9135,
                customer_lon=116.4622,
                appointment_at="2026-12-04T04:30:00Z",
                duration_min=60,
                surge_level=0.3,
                top_k=5,
                relevant_tech_ids=("TECH-BJ-101", "TECH-BJ-103"),
            )
            result = gateway.execute_recall(req)
            ids = [c.tech_id for c in result.bookable_candidates]
            self.assertIn("TECH-BJ-101", ids)
            self.assertIn("TECH-BJ-103", ids)
            report = result.identity_resolution
            self.assertEqual(report["merged_person_count"], 0)
            self.assertEqual(report["duplicate_alias_count"], 0)
            for candidate in result.bookable_candidates:
                self.assertEqual(candidate.person_id, candidate.tech_id)
                self.assertEqual(candidate.identity_alias_ids, (candidate.tech_id,))
                self.assertIsNone(candidate.canonical_alias_kind)
        finally:
            storage.close()


if __name__ == "__main__":
    unittest.main()
