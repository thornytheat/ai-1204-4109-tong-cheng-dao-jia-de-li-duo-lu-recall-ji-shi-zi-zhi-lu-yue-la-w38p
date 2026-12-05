"""SQLite WAL 资质证书注册表、窗口重叠检测（TRAP-25）与优先级禁派规则引擎（TRAP-19）。"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from local_service_dispatch.core.dispatch_db import (
    CertificateOverlapError,
    DispatchGatewayError,
    DispatchStorage,
    compute_digest,
    format_utc_iso,
    parse_utc_iso,
)
from local_service_dispatch.license_expiry_guard.contracts import (
    EmbargoRule,
    LicenseMutationResult,
    LicenseSnapshotState,
    LicenseVerdict,
    OverlapConflict,
    QualificationCert,
)

LICENSE_NAMESPACE = "technician_license"

EMBARGO_PRIORITY: dict[str, int] = {
    "regulatory_ban": 100,
    "safety_suspension": 80,
    "manual_revoke": 60,
    "probation_cap": 30,
    "allow": 10,
}

HARD_BLOCK_LEVELS = frozenset({"regulatory_ban", "safety_suspension", "manual_revoke"})


def detect_window_overlap(
    certs: list[QualificationCert],
) -> list[OverlapConflict]:
    """TRAP-25: 检测同一技师同品类 active 证书中生效窗口 [valid_from, valid_until) 的重叠冲突。"""
    active_certs = [c for c in certs if c.status == "active"]
    ordered = sorted(
        active_certs,
        key=lambda c: (parse_utc_iso(c.valid_from), parse_utc_iso(c.valid_until), c.cert_id),
    )
    conflicts: list[OverlapConflict] = []
    for idx in range(len(ordered)):
        left = ordered[idx]
        left_start = parse_utc_iso(left.valid_from)
        left_end = parse_utc_iso(left.valid_until)
        for jdx in range(idx + 1, len(ordered)):
            right = ordered[jdx]
            right_start = parse_utc_iso(right.valid_from)
            right_end = parse_utc_iso(right.valid_until)
            if right_start < left_end and left_start < right_end:
                overlap_start = max(left_start, right_start)
                overlap_end = min(left_end, right_end)
                conflicts.append(
                    OverlapConflict(
                        tech_id=left.tech_id,
                        category=left.category,
                        existing_cert_id=left.cert_id,
                        incoming_cert_id=right.cert_id,
                        overlap_start=format_utc_iso(overlap_start),
                        overlap_end=format_utc_iso(overlap_end),
                    )
                )
    return conflicts


def resolve_highest_priority_embargo(
    rules: list[EmbargoRule],
    category: str,
    check_time: datetime,
) -> EmbargoRule | None:
    """TRAP-19: 按严格优先级裁决生效中的禁派规则，禁止低优先级 allow/probation 覆盖高优封禁。"""
    active_rules: list[EmbargoRule] = []
    for rule in rules:
        if rule.category != "*" and rule.category != category:
            continue
        eff_start = parse_utc_iso(rule.effective_from)
        eff_end = parse_utc_iso(rule.effective_until)
        if eff_start <= check_time < eff_end:
            active_rules.append(rule)

    if not active_rules:
        return None

    active_rules.sort(
        key=lambda r: (
            -EMBARGO_PRIORITY.get(r.level, 0),
            0 if r.category == category else 1,
            r.rule_id,
        )
    )
    return active_rules[0]


class CertWindowVerifier:
    """SQLite WAL 资质证书与禁派规则引擎，负责持久化、重叠检测与合规裁决。"""

    def __init__(self, storage: DispatchStorage) -> None:
        self.storage = storage
        self._init_schema()

    def _init_schema(self) -> None:
        with self.storage.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS technician_certs (
                    cert_id TEXT PRIMARY KEY,
                    tech_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    status TEXT NOT NULL,
                    valid_from TEXT NOT NULL,
                    valid_until TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS license_embargoes (
                    rule_id TEXT PRIMARY KEY,
                    tech_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    level TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_until TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_certs_tech_cat ON technician_certs(tech_id, category)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_embargo_tech ON license_embargoes(tech_id)"
            )

    def _recompute_checksum(self, conn: sqlite3.Connection) -> str:
        cert_rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT cert_id, tech_id, category, tier, status, valid_from, valid_until
                FROM technician_certs
                ORDER BY cert_id
                """
            ).fetchall()
        ]
        embargo_rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT rule_id, tech_id, category, level, reason, effective_from, effective_until
                FROM license_embargoes
                ORDER BY rule_id
                """
            ).fetchall()
        ]
        return compute_digest({"certs": cert_rows, "embargoes": embargo_rows})

    def _load_certs_for(
        self, conn: sqlite3.Connection, tech_id: str, category: str
    ) -> list[QualificationCert]:
        rows = conn.execute(
            """
            SELECT cert_id, tech_id, category, tier, status, valid_from, valid_until
            FROM technician_certs
            WHERE tech_id = ? AND category = ?
            ORDER BY valid_from ASC, cert_id ASC
            """,
            (tech_id, category),
        ).fetchall()
        return [QualificationCert.from_dict(dict(row)) for row in rows]

    def register_certificate(
        self,
        cert: QualificationCert,
        strict_overlap: bool = True,
    ) -> LicenseMutationResult:
        """登记资质证书；当 strict_overlap=True 时在入库前拦截同品类生效窗口重叠（TRAP-25）。"""
        start_dt = parse_utc_iso(cert.valid_from)
        end_dt = parse_utc_iso(cert.valid_until)
        if end_dt <= start_dt:
            raise DispatchGatewayError(
                f"Certificate window invalid: [{cert.valid_from}, {cert.valid_until})",
                code="invalid_certificate_window",
            )
        normalized_cert = QualificationCert(
            cert_id=cert.cert_id,
            tech_id=cert.tech_id,
            category=cert.category,
            tier=cert.tier,
            status=cert.status,
            valid_from=format_utc_iso(start_dt),
            valid_until=format_utc_iso(end_dt),
        )

        with self.storage.transaction() as conn:
            existing = [
                item
                for item in self._load_certs_for(conn, cert.tech_id, cert.category)
                if item.cert_id != cert.cert_id
            ]
            if strict_overlap and normalized_cert.status == "active":
                conflicts = detect_window_overlap(existing + [normalized_cert])
                if conflicts:
                    first = conflicts[0]
                    raise CertificateOverlapError(
                        f"Overlapping active cert for {first.tech_id}/{first.category}: "
                        f"{first.existing_cert_id} vs {first.incoming_cert_id} "
                        f"[{first.overlap_start}, {first.overlap_end})"
                    )
            conn.execute(
                """
                INSERT INTO technician_certs (
                    cert_id, tech_id, category, tier, status, valid_from, valid_until
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cert_id) DO UPDATE SET
                    tech_id = excluded.tech_id,
                    category = excluded.category,
                    tier = excluded.tier,
                    status = excluded.status,
                    valid_from = excluded.valid_from,
                    valid_until = excluded.valid_until
                """,
                (
                    normalized_cert.cert_id,
                    normalized_cert.tech_id,
                    normalized_cert.category,
                    normalized_cert.tier,
                    normalized_cert.status,
                    normalized_cert.valid_from,
                    normalized_cert.valid_until,
                ),
            )
            checksum = self._recompute_checksum(conn)
            version_seq, checksum = self.storage.bump_namespace_version(
                conn, LICENSE_NAMESPACE, checksum
            )
        return LicenseMutationResult(
            action="register_certificate",
            record_id=normalized_cert.cert_id,
            tech_id=normalized_cert.tech_id,
            license_version=version_seq,
            license_checksum=checksum,
        )

    def upsert_embargo(self, rule: EmbargoRule) -> LicenseMutationResult:
        """登记或更新禁派/风控规则并刷新资质版本校验和。"""
        if rule.level not in EMBARGO_PRIORITY:
            raise DispatchGatewayError(
                f"Unknown embargo level: {rule.level}",
                code="invalid_embargo_level",
            )
        start_dt = parse_utc_iso(rule.effective_from)
        end_dt = parse_utc_iso(rule.effective_until)
        if end_dt <= start_dt:
            raise DispatchGatewayError(
                f"Embargo window invalid: [{rule.effective_from}, {rule.effective_until})",
                code="invalid_embargo_window",
            )

        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO license_embargoes (
                    rule_id, tech_id, category, level, reason, effective_from, effective_until
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_id) DO UPDATE SET
                    tech_id = excluded.tech_id,
                    category = excluded.category,
                    level = excluded.level,
                    reason = excluded.reason,
                    effective_from = excluded.effective_from,
                    effective_until = excluded.effective_until
                """,
                (
                    rule.rule_id,
                    rule.tech_id,
                    rule.category,
                    rule.level,
                    rule.reason,
                    format_utc_iso(start_dt),
                    format_utc_iso(end_dt),
                ),
            )
            checksum = self._recompute_checksum(conn)
            version_seq, checksum = self.storage.bump_namespace_version(
                conn, LICENSE_NAMESPACE, checksum
            )
        return LicenseMutationResult(
            action="upsert_embargo",
            record_id=rule.rule_id,
            tech_id=rule.tech_id,
            license_version=version_seq,
            license_checksum=checksum,
        )

    def snapshot_state(self) -> LicenseSnapshotState:
        """返回资质库当前版本、校验和与记录计数。"""
        version_seq, checksum = self.storage.read_namespace_version(LICENSE_NAMESPACE)
        with self.storage.connection() as conn:
            cert_cnt = int(conn.execute("SELECT COUNT(*) FROM technician_certs").fetchone()[0])
            emb_cnt = int(conn.execute("SELECT COUNT(*) FROM license_embargoes").fetchone()[0])
        return LicenseSnapshotState(
            license_version=version_seq,
            license_checksum=checksum,
            cert_count=cert_cnt,
            embargo_count=emb_cnt,
        )

    def verify_qualification(
        self,
        tech_id: str,
        category: str,
        appointment_at: str,
    ) -> LicenseVerdict:
        """综合高优禁派裁决、证书窗口重叠审计与证书过期检查输出最终合规结论。"""
        check_dt = parse_utc_iso(appointment_at)
        version_seq, checksum = self.storage.read_namespace_version(LICENSE_NAMESPACE)

        with self.storage.connection() as conn:
            certs = self._load_certs_for(conn, tech_id, category)
            embargo_rows = conn.execute(
                """
                SELECT rule_id, tech_id, category, level, reason, effective_from, effective_until
                FROM license_embargoes
                WHERE tech_id = ?
                """,
                (tech_id,),
            ).fetchall()

        embargoes = [EmbargoRule.from_dict(dict(row)) for row in embargo_rows]
        top_embargo = resolve_highest_priority_embargo(embargoes, category, check_dt)
        conflicts = tuple(detect_window_overlap(certs))

        if top_embargo is not None and top_embargo.level in HARD_BLOCK_LEVELS:
            return LicenseVerdict(
                tech_id=tech_id,
                category=category,
                permitted=False,
                block_reason=f"license_embargo:{top_embargo.level}:{top_embargo.reason}",
                active_cert_id=None,
                applied_embargo_id=top_embargo.rule_id,
                applied_embargo_level=top_embargo.level,
                trust_multiplier=0.0,
                overlap_conflicts=conflicts,
                license_version=version_seq,
                license_checksum=checksum,
            )

        if conflicts:
            return LicenseVerdict(
                tech_id=tech_id,
                category=category,
                permitted=False,
                block_reason="certificate_window_overlap_conflict",
                active_cert_id=None,
                applied_embargo_id=None if top_embargo is None else top_embargo.rule_id,
                applied_embargo_level=None if top_embargo is None else top_embargo.level,
                trust_multiplier=0.0,
                overlap_conflicts=conflicts,
                license_version=version_seq,
                license_checksum=checksum,
            )

        valid_cert: QualificationCert | None = None
        has_expired_cert = False
        for cert in certs:
            if cert.status != "active":
                continue
            valid_from = parse_utc_iso(cert.valid_from)
            valid_until = parse_utc_iso(cert.valid_until)
            if valid_from <= check_dt < valid_until:
                valid_cert = cert
                break
            if check_dt >= valid_until:
                has_expired_cert = True

        if valid_cert is None:
            reason = "certificate_expired" if has_expired_cert else "missing_active_certificate"
            return LicenseVerdict(
                tech_id=tech_id,
                category=category,
                permitted=False,
                block_reason=reason,
                active_cert_id=None,
                applied_embargo_id=None if top_embargo is None else top_embargo.rule_id,
                applied_embargo_level=None if top_embargo is None else top_embargo.level,
                trust_multiplier=0.0,
                overlap_conflicts=(),
                license_version=version_seq,
                license_checksum=checksum,
            )

        trust_mult = 0.72 if (top_embargo and top_embargo.level == "probation_cap") else 1.0
        return LicenseVerdict(
            tech_id=tech_id,
            category=category,
            permitted=True,
            block_reason=None,
            active_cert_id=valid_cert.cert_id,
            applied_embargo_id=None if top_embargo is None else top_embargo.rule_id,
            applied_embargo_level=None if top_embargo is None else top_embargo.level,
            trust_multiplier=trust_mult,
            overlap_conflicts=(),
            license_version=version_seq,
            license_checksum=checksum,
        )
