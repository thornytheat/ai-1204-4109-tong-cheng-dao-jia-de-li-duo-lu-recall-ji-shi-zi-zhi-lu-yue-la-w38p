"""M4: 技师资质证书有效期重叠冲突检测、优先级禁派规则与过期拦截模块。"""

from local_service_dispatch.license_expiry_guard.contracts import (
    EmbargoRule,
    LicenseMutationResult,
    LicenseSnapshotState,
    LicenseVerdict,
    OverlapConflict,
    QualificationCert,
)
from local_service_dispatch.license_expiry_guard.service import LicenseExpiryGuardService

__all__ = [
    "EmbargoRule",
    "LicenseExpiryGuardService",
    "LicenseMutationResult",
    "LicenseSnapshotState",
    "LicenseVerdict",
    "OverlapConflict",
    "QualificationCert",
]
