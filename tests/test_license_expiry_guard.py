"""M4 license_expiry_guard 单元测试（覆盖 TRAP-25 证书窗口重叠冲突与 TRAP-19 禁派优先级）。"""

from __future__ import annotations

import unittest

from local_service_dispatch.core.dispatch_db import CertificateOverlapError, DispatchStorage
from local_service_dispatch.license_expiry_guard.contracts import (
    EmbargoRule,
    QualificationCert,
)
from local_service_dispatch.license_expiry_guard.service import LicenseExpiryGuardService


class TestLicenseExpiryGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.storage = DispatchStorage(":memory:")
        self.service = LicenseExpiryGuardService(self.storage)
        self.service.seed_licenses(
            certificates=[
                QualificationCert(
                    cert_id="CERT-1",
                    tech_id="TECH-1",
                    category="ac_repair",
                    tier="senior_hvac",
                    status="active",
                    valid_from="2025-01-01T00:00:00Z",
                    valid_until="2027-01-01T00:00:00Z",
                ),
                QualificationCert(
                    cert_id="CERT-EXP",
                    tech_id="TECH-EXP",
                    category="ac_repair",
                    tier="junior_hvac",
                    status="active",
                    valid_from="2024-01-01T00:00:00Z",
                    valid_until="2026-11-30T00:00:00Z",
                ),
            ]
        )

    def tearDown(self) -> None:
        self.storage.close()

    def test_trap25_strict_registration_rejects_overlapping_certificate_window(self) -> None:
        """TRAP-25: 同一技师同品类 active 证书有效期重叠时注册必须抛出 CertificateOverlapError。"""
        overlapping = QualificationCert(
            cert_id="CERT-1-DUP",
            tech_id="TECH-1",
            category="ac_repair",
            tier="junior_hvac",
            status="active",
            valid_from="2026-06-01T00:00:00Z",
            valid_until="2028-01-01T00:00:00Z",
        )
        with self.assertRaises(CertificateOverlapError):
            self.service.register_certificate(overlapping, strict_overlap=True)

    def test_trap25_adjacent_non_overlapping_renewal_window_is_accepted(self) -> None:
        """TRAP-25: 首尾相接的续期证书 [2027-01-01, 2029-01-01) 无重叠应正常入库。"""
        renewal = QualificationCert(
            cert_id="CERT-1-RENEW",
            tech_id="TECH-1",
            category="ac_repair",
            tier="senior_hvac",
            status="active",
            valid_from="2027-01-01T00:00:00Z",
            valid_until="2029-01-01T00:00:00Z",
        )
        res = self.service.register_certificate(renewal, strict_overlap=True)
        self.assertEqual(res.record_id, "CERT-1-RENEW")
        verdict = self.service.verify_technician("TECH-1", "ac_repair", "2027-06-01T04:00:00Z")
        self.assertTrue(verdict.permitted)
        self.assertEqual(verdict.active_cert_id, "CERT-1-RENEW")

    def test_trap25_legacy_overlapping_certs_in_db_block_dispatch(self) -> None:
        """TRAP-25: 若历史脏数据写入了重叠证书，校验阶段必须拦截并暴露 overlap_conflicts。"""
        dirty = QualificationCert(
            cert_id="CERT-1-LEGACY-DUP",
            tech_id="TECH-1",
            category="ac_repair",
            tier="junior_hvac",
            status="active",
            valid_from="2026-01-01T00:00:00Z",
            valid_until="2027-06-01T00:00:00Z",
        )
        self.service.register_certificate(dirty, strict_overlap=False)
        verdict = self.service.verify_technician("TECH-1", "ac_repair", "2026-12-04T04:30:00Z")
        self.assertFalse(verdict.permitted)
        self.assertEqual(verdict.block_reason, "certificate_window_overlap_conflict")
        self.assertEqual(len(verdict.overlap_conflicts), 1)

    def test_trap19_regulatory_ban_overrides_allow_and_probation_rules(self) -> None:
        """TRAP-19: regulatory_ban 优先级高于 allow 与 probation_cap，禁止被后写入的 allow 覆盖。"""
        self.service.apply_embargo(
            EmbargoRule(
                rule_id="EMB-REG",
                tech_id="TECH-1",
                category="ac_repair",
                level="regulatory_ban",
                reason="safety_audit_ban",
                effective_from="2026-12-01T00:00:00Z",
                effective_until="2026-12-31T00:00:00Z",
            )
        )
        self.service.apply_embargo(
            EmbargoRule(
                rule_id="EMB-ALLOW",
                tech_id="TECH-1",
                category="ac_repair",
                level="allow",
                reason="local_station_override_attempt",
                effective_from="2026-12-01T00:00:00Z",
                effective_until="2026-12-31T00:00:00Z",
            )
        )
        verdict = self.service.verify_technician("TECH-1", "ac_repair", "2026-12-04T04:30:00Z")
        self.assertFalse(verdict.permitted)
        self.assertEqual(verdict.applied_embargo_id, "EMB-REG")
        self.assertEqual(verdict.applied_embargo_level, "regulatory_ban")
        self.assertIn("regulatory_ban", verdict.block_reason or "")

    def test_probation_cap_permits_with_reduced_trust_multiplier(self) -> None:
        self.service.apply_embargo(
            EmbargoRule(
                rule_id="EMB-PROB",
                tech_id="TECH-1",
                category="ac_repair",
                level="probation_cap",
                reason="rework_watch",
                effective_from="2026-12-01T00:00:00Z",
                effective_until="2026-12-31T00:00:00Z",
            )
        )
        verdict = self.service.verify_technician("TECH-1", "ac_repair", "2026-12-04T04:30:00Z")
        self.assertTrue(verdict.permitted)
        self.assertEqual(verdict.applied_embargo_level, "probation_cap")
        self.assertLess(verdict.trust_multiplier, 1.0)

    def test_expired_and_missing_certificates_are_blocked(self) -> None:
        expired = self.service.verify_technician("TECH-EXP", "ac_repair", "2026-12-04T04:30:00Z")
        self.assertFalse(expired.permitted)
        self.assertEqual(expired.block_reason, "certificate_expired")

        missing = self.service.verify_technician("TECH-NONE", "ac_repair", "2026-12-04T04:30:00Z")
        self.assertFalse(missing.permitted)
        self.assertEqual(missing.block_reason, "missing_active_certificate")


if __name__ == "__main__":
    unittest.main()
