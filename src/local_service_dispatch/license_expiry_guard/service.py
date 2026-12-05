"""技师资质有效期与禁派优先级守护对外门面服务。"""

from __future__ import annotations

from typing import Iterable

from local_service_dispatch.core.dispatch_db import DispatchStorage
from local_service_dispatch.license_expiry_guard.cert_window_verifier import (
    CertWindowVerifier,
    detect_window_overlap,
)
from local_service_dispatch.license_expiry_guard.contracts import (
    EmbargoRule,
    LicenseMutationResult,
    LicenseSnapshotState,
    LicenseVerdict,
    OverlapConflict,
    QualificationCert,
)


class LicenseExpiryGuardService:
    """管理技师 SQLite WAL 资质证书与优先级禁派规则，拦截无证、过期及冲突技师。"""

    def __init__(self, storage: DispatchStorage) -> None:
        self._verifier = CertWindowVerifier(storage)

    def seed_licenses(
        self,
        certificates: Iterable[QualificationCert],
        embargoes: Iterable[EmbargoRule] = (),
        strict_overlap: bool = True,
    ) -> LicenseSnapshotState:
        """批量写入资质证书与风控禁派规则。"""
        for cert in certificates:
            self._verifier.register_certificate(cert, strict_overlap=strict_overlap)
        for rule in embargoes:
            self._verifier.upsert_embargo(rule)
        return self._verifier.snapshot_state()

    def register_certificate(
        self,
        cert: QualificationCert,
        strict_overlap: bool = True,
    ) -> LicenseMutationResult:
        """注册或更新单张技师资质证书。"""
        return self._verifier.register_certificate(cert, strict_overlap=strict_overlap)

    def apply_embargo(self, rule: EmbargoRule) -> LicenseMutationResult:
        """写入高优监管禁派、安全暂停或人工吊销规则。"""
        return self._verifier.upsert_embargo(rule)

    def audit_cert_overlaps(self, certs: list[QualificationCert]) -> list[OverlapConflict]:
        """对给定证书集合执行窗口重叠静态审计。"""
        return detect_window_overlap(certs)

    def get_version_state(self) -> LicenseSnapshotState:
        """获取当前资质库版本序列与确定性校验和。"""
        return self._verifier.snapshot_state()

    def verify_technician(
        self,
        tech_id: str,
        category: str,
        appointment_at: str,
    ) -> LicenseVerdict:
        """裁决单名技师在目标预约时刻是否持有效资质且未受高优禁派。"""
        return self._verifier.verify_qualification(
            tech_id=tech_id,
            category=category,
            appointment_at=appointment_at,
        )

    def verify_batch(
        self,
        tech_ids: Iterable[str],
        category: str,
        appointment_at: str,
    ) -> dict[str, LicenseVerdict]:
        """批量裁决候选技师资质合规状态。"""
        return {
            tech_id: self.verify_technician(
                tech_id=tech_id,
                category=category,
                appointment_at=appointment_at,
            )
            for tech_id in tech_ids
        }
