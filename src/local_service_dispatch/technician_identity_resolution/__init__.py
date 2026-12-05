"""M8: 技师身份别名归一、生效范围裁决与未履约画像失效/请求幂等模块。"""

from local_service_dispatch.technician_identity_resolution.contracts import (
    ALIAS_KIND_LEGACY_EMPLOYEE_ID,
    ALIAS_KIND_NEW_STORE,
    ALIAS_KIND_OLD_STORE,
    ALIAS_KIND_UNKNOWN,
    INVALIDATION_LATE_DISPATCH_BAN,
    INVALIDATION_MANUAL,
    INVALIDATION_STORE_AFFILIATION_UPDATE,
    IdempotentDeliverableRecord,
    IdentityAlias,
    IdentityInvalidationEvent,
    IdentityMutationResult,
    IdentityResolutionReport,
    IdentitySnapshotState,
    ProfileInvalidationResult,
    UnfulfilledProfile,
    normalize_alias_kind,
)
from local_service_dispatch.technician_identity_resolution.identity_resolver import (
    IdentityAliasResolver,
    IdentityArbitration,
    IdentityOccurrence,
    arbitrate_occurrences,
    choose_canonical_alias,
)
from local_service_dispatch.technician_identity_resolution.service import (
    IdentityResolutionService,
    TechnicianIdentityResolutionService,
)

__all__ = [
    "ALIAS_KIND_LEGACY_EMPLOYEE_ID",
    "ALIAS_KIND_NEW_STORE",
    "ALIAS_KIND_OLD_STORE",
    "ALIAS_KIND_UNKNOWN",
    "INVALIDATION_LATE_DISPATCH_BAN",
    "INVALIDATION_MANUAL",
    "INVALIDATION_STORE_AFFILIATION_UPDATE",
    "IdempotentDeliverableRecord",
    "IdentityAlias",
    "IdentityAliasResolver",
    "IdentityArbitration",
    "IdentityInvalidationEvent",
    "IdentityMutationResult",
    "IdentityOccurrence",
    "IdentityResolutionReport",
    "IdentityResolutionService",
    "IdentitySnapshotState",
    "ProfileInvalidationResult",
    "TechnicianIdentityResolutionService",
    "UnfulfilledProfile",
    "arbitrate_occurrences",
    "choose_canonical_alias",
    "normalize_alias_kind",
]
