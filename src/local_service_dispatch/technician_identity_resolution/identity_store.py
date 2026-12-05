"""M8 身份别名、失效事件、未履约画像与请求幂等记录的 SQLite WAL 存储。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from local_service_dispatch.core.dispatch_db import (
    DispatchStorage,
    compute_digest,
    format_utc_iso,
)
from local_service_dispatch.technician_identity_resolution.contracts import (
    IdempotentDeliverableRecord,
    IdentityAlias,
    IdentityInvalidationEvent,
    IdentityMutationResult,
    IdentitySnapshotState,
    ProfileInvalidationResult,
    UnfulfilledProfile,
)

IDENTITY_NAMESPACE = "technician_identity"


class IdentityResolutionStore:
    """身份事实持久化：别名归属窗口、失效事件、未履约画像与幂等键。"""

    def __init__(self, storage: DispatchStorage) -> None:
        self.storage = storage
        self._init_schema()

    def _init_schema(self) -> None:
        with self.storage.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS technician_identity_aliases (
                    alias_id TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL,
                    alias_kind TEXT NOT NULL,
                    store_id TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    valid_from TEXT NOT NULL DEFAULT '',
                    valid_until TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    arbitration_priority INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS identity_invalidation_events (
                    event_id TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL,
                    event_kind TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    source_ref TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS unfulfilled_delivery_profiles (
                    profile_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    person_id TEXT NOT NULL,
                    canonical_tech_id TEXT NOT NULL,
                    canonical_store_id TEXT NOT NULL,
                    rank_pos INTEGER NOT NULL DEFAULT 1,
                    list_digest TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    snapshot_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    invalidated_at TEXT NOT NULL DEFAULT '',
                    invalidation_event_id TEXT NOT NULL DEFAULT '',
                    invalidation_reason TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS recall_idempotency_records (
                    idempotency_key TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'completed',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_identity_aliases_person "
                "ON technician_identity_aliases(person_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_identity_aliases_store "
                "ON technician_identity_aliases(store_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_invalidation_person "
                "ON identity_invalidation_events(person_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_profiles_person_status "
                "ON unfulfilled_delivery_profiles(person_id, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_profiles_request "
                "ON unfulfilled_delivery_profiles(request_id)"
            )

    # ------------------------------------------------------------------ checksum

    def _recompute_checksum(self, conn: sqlite3.Connection) -> str:
        alias_rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT alias_id, person_id, alias_kind, store_id, display_name,
                       valid_from, valid_until, status, arbitration_priority, updated_at
                FROM technician_identity_aliases
                ORDER BY alias_id
                """
            ).fetchall()
        ]
        event_rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT event_id, person_id, event_kind, reason, source_ref, payload_json, created_at
                FROM identity_invalidation_events
                ORDER BY event_id
                """
            ).fetchall()
        ]
        return compute_digest({"aliases": alias_rows, "invalidation_events": event_rows})

    def _bump(self, conn: sqlite3.Connection, updated_at: str | None = None) -> tuple[int, str]:
        checksum = self._recompute_checksum(conn)
        return self.storage.bump_namespace_version(
            conn, IDENTITY_NAMESPACE, checksum, updated_at=updated_at
        )

    def snapshot_state(self) -> IdentitySnapshotState:
        version_seq, checksum = self.storage.read_namespace_version(IDENTITY_NAMESPACE)
        with self.storage.connection() as conn:
            alias_cnt = int(
                conn.execute("SELECT COUNT(*) FROM technician_identity_aliases").fetchone()[0]
            )
            person_cnt = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT person_id) FROM technician_identity_aliases"
                ).fetchone()[0]
            )
            profile_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM unfulfilled_delivery_profiles WHERE status = 'active'"
                ).fetchone()[0]
            )
        return IdentitySnapshotState(
            identity_version=version_seq,
            identity_checksum=checksum,
            alias_count=alias_cnt,
            person_count=person_cnt,
            active_profile_count=profile_cnt,
        )

    # ------------------------------------------------------------------ aliases

    def upsert_alias(self, alias: IdentityAlias) -> IdentityMutationResult:
        """登记或更新一条别名身份事实，并在同一事务推进身份版本校验和。"""
        updated_at = alias.updated_at or format_utc_iso(datetime.now(timezone.utc))
        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO technician_identity_aliases (
                    alias_id, person_id, alias_kind, store_id, display_name,
                    valid_from, valid_until, status, arbitration_priority, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(alias_id) DO UPDATE SET
                    person_id = excluded.person_id,
                    alias_kind = excluded.alias_kind,
                    store_id = excluded.store_id,
                    display_name = excluded.display_name,
                    valid_from = excluded.valid_from,
                    valid_until = excluded.valid_until,
                    status = excluded.status,
                    arbitration_priority = excluded.arbitration_priority,
                    updated_at = excluded.updated_at
                """,
                (
                    alias.alias_id,
                    alias.person_id,
                    alias.alias_kind,
                    alias.store_id,
                    alias.display_name,
                    alias.valid_from,
                    alias.valid_until,
                    alias.status,
                    int(alias.arbitration_priority),
                    updated_at,
                ),
            )
            version_seq, checksum = self._bump(conn, updated_at=updated_at)
        return IdentityMutationResult(
            action="upsert_identity_alias",
            record_id=alias.alias_id,
            person_id=alias.person_id,
            alias_id=alias.alias_id,
            identity_version=version_seq,
            identity_checksum=checksum,
        )

    def get_alias(self, alias_id: str) -> IdentityAlias | None:
        with self.storage.connection() as conn:
            row = conn.execute(
                "SELECT * FROM technician_identity_aliases WHERE alias_id = ?",
                (alias_id,),
            ).fetchone()
        return self._hydrate_alias(row) if row is not None else None

    def list_aliases(self, person_id: str | None = None) -> list[IdentityAlias]:
        with self.storage.connection() as conn:
            if person_id:
                rows = conn.execute(
                    "SELECT * FROM technician_identity_aliases WHERE person_id = ? ORDER BY alias_id",
                    (person_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM technician_identity_aliases ORDER BY person_id, alias_id"
                ).fetchall()
        return [self._hydrate_alias(row) for row in rows]

    def map_alias_to_person(self, alias_ids: Iterable[str]) -> dict[str, str]:
        """批量返回 alias_id -> person_id；未登记的 ID 以自身作为稳定身份。"""
        ids = tuple(dict.fromkeys(str(item) for item in alias_ids if item))
        mapping: dict[str, str] = {alias_id: alias_id for alias_id in ids}
        if not ids:
            return mapping
        placeholders = ",".join("?" for _ in ids)
        with self.storage.connection() as conn:
            rows = conn.execute(
                f"SELECT alias_id, person_id FROM technician_identity_aliases WHERE alias_id IN ({placeholders})",
                ids,
            ).fetchall()
        for row in rows:
            mapping[str(row["alias_id"])] = str(row["person_id"])
        return mapping

    @staticmethod
    def _hydrate_alias(row: sqlite3.Row) -> IdentityAlias:
        return IdentityAlias(
            alias_id=str(row["alias_id"]),
            person_id=str(row["person_id"]),
            alias_kind=str(row["alias_kind"]),
            store_id=str(row["store_id"]),
            display_name=str(row["display_name"]),
            valid_from=str(row["valid_from"]),
            valid_until=str(row["valid_until"]),
            status=str(row["status"]),
            arbitration_priority=int(row["arbitration_priority"]),
            updated_at=str(row["updated_at"]),
        )

    # ------------------------------------------------------------- invalidation

    def insert_invalidation_event(
        self,
        person_id: str,
        event_kind: str,
        reason: str,
        source_ref: str = "",
        payload: dict[str, Any] | None = None,
        event_id: str | None = None,
        created_at: str | None = None,
    ) -> IdentityInvalidationEvent:
        event = IdentityInvalidationEvent(
            event_id=event_id or f"IDV-{uuid.uuid4().hex[:12].upper()}",
            person_id=person_id,
            event_kind=event_kind,
            reason=reason,
            source_ref=source_ref,
            payload=dict(payload or {}),
            created_at=created_at or format_utc_iso(datetime.now(timezone.utc)),
        )
        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO identity_invalidation_events (
                    event_id, person_id, event_kind, reason, source_ref, payload_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.person_id,
                    event.event_kind,
                    event.reason,
                    event.source_ref,
                    json.dumps(event.payload, ensure_ascii=False, sort_keys=True),
                    event.created_at,
                ),
            )
            self._bump(conn, updated_at=event.created_at)
        return event

    def invalidate_active_profiles(
        self,
        person_id: str,
        event: IdentityInvalidationEvent,
    ) -> ProfileInvalidationResult:
        """在同一事务内把该稳定身份全部 active 未履约画像置为 invalidated。"""
        invalidated_at = format_utc_iso(datetime.now(timezone.utc))
        with self.storage.transaction() as conn:
            rows = conn.execute(
                """
                SELECT profile_id FROM unfulfilled_delivery_profiles
                WHERE person_id = ? AND status = 'active'
                ORDER BY created_at ASC, profile_id ASC
                """,
                (person_id,),
            ).fetchall()
            profile_ids = tuple(str(row["profile_id"]) for row in rows)
            if profile_ids:
                placeholders = ",".join("?" for _ in profile_ids)
                conn.execute(
                    f"""
                    UPDATE unfulfilled_delivery_profiles
                    SET status = 'invalidated',
                        invalidated_at = ?,
                        invalidation_event_id = ?,
                        invalidation_reason = ?
                    WHERE profile_id IN ({placeholders}) AND status = 'active'
                    """,
                    (invalidated_at, event.event_id, event.reason, *profile_ids),
                )
            version_seq, checksum = self._bump(conn, updated_at=invalidated_at)
        return ProfileInvalidationResult(
            event=event,
            invalidated_profile_ids=profile_ids,
            identity_version=version_seq,
            identity_checksum=checksum,
        )

    def list_invalidation_events(self, person_id: str | None = None) -> list[IdentityInvalidationEvent]:
        import json

        with self.storage.connection() as conn:
            if person_id:
                rows = conn.execute(
                    "SELECT * FROM identity_invalidation_events WHERE person_id = ? ORDER BY created_at ASC, event_id ASC",
                    (person_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM identity_invalidation_events ORDER BY created_at ASC, event_id ASC"
                ).fetchall()
        events: list[IdentityInvalidationEvent] = []
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"] or "{}"))
            except (ValueError, TypeError):
                payload = {}
            events.append(
                IdentityInvalidationEvent(
                    event_id=str(row["event_id"]),
                    person_id=str(row["person_id"]),
                    event_kind=str(row["event_kind"]),
                    reason=str(row["reason"]),
                    source_ref=str(row["source_ref"]),
                    payload=payload if isinstance(payload, dict) else {},
                    created_at=str(row["created_at"]),
                )
            )
        return events

    # ----------------------------------------------------------------- profiles

    def insert_profile(self, profile: UnfulfilledProfile) -> UnfulfilledProfile:
        import json

        created_at = profile.created_at or format_utc_iso(datetime.now(timezone.utc))
        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO unfulfilled_delivery_profiles (
                    profile_id, request_id, run_id, person_id, canonical_tech_id,
                    canonical_store_id, rank_pos, list_digest, status, snapshot_json,
                    created_at, invalidated_at, invalidation_event_id, invalidation_reason
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    profile.profile_id,
                    profile.request_id,
                    profile.run_id,
                    profile.person_id,
                    profile.canonical_tech_id,
                    profile.canonical_store_id,
                    int(profile.rank),
                    profile.list_digest,
                    profile.status,
                    json.dumps(profile.snapshot, ensure_ascii=False, sort_keys=True),
                    created_at,
                    profile.invalidated_at,
                    profile.invalidation_event_id,
                    profile.invalidation_reason,
                ),
            )
        return UnfulfilledProfile(
            profile_id=profile.profile_id,
            request_id=profile.request_id,
            run_id=profile.run_id,
            person_id=profile.person_id,
            canonical_tech_id=profile.canonical_tech_id,
            canonical_store_id=profile.canonical_store_id,
            rank=profile.rank,
            list_digest=profile.list_digest,
            status=profile.status,
            created_at=created_at,
            invalidated_at=profile.invalidated_at,
            invalidation_event_id=profile.invalidation_event_id,
            invalidation_reason=profile.invalidation_reason,
            snapshot=profile.snapshot,
        )

    def list_profiles(
        self,
        person_id: str | None = None,
        status: str | None = None,
        request_id: str | None = None,
        limit: int = 100,
    ) -> list[UnfulfilledProfile]:
        import json

        clauses: list[str] = []
        params: list[Any] = []
        if person_id:
            clauses.append("person_id = ?")
            params.append(person_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if request_id:
            clauses.append("request_id = ?")
            params.append(request_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(500, int(limit)))
        with self.storage.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM unfulfilled_delivery_profiles
                {where}
                ORDER BY created_at DESC, profile_id DESC
                LIMIT ?
                """,
                (*params, safe_limit),
            ).fetchall()
        profiles: list[UnfulfilledProfile] = []
        for row in rows:
            try:
                snapshot = json.loads(str(row["snapshot_json"] or "{}"))
            except (ValueError, TypeError):
                snapshot = {}
            profiles.append(
                UnfulfilledProfile(
                    profile_id=str(row["profile_id"]),
                    request_id=str(row["request_id"]),
                    run_id=str(row["run_id"]),
                    person_id=str(row["person_id"]),
                    canonical_tech_id=str(row["canonical_tech_id"]),
                    canonical_store_id=str(row["canonical_store_id"]),
                    rank=int(row["rank_pos"]),
                    list_digest=str(row["list_digest"]),
                    status=str(row["status"]),
                    created_at=str(row["created_at"]),
                    invalidated_at=str(row["invalidated_at"]),
                    invalidation_event_id=str(row["invalidation_event_id"]),
                    invalidation_reason=str(row["invalidation_reason"]),
                    snapshot=snapshot if isinstance(snapshot, dict) else {},
                )
            )
        return profiles

    # ------------------------------------------------------------- idempotency

    def get_idempotent_record(self, key: str) -> IdempotentDeliverableRecord | None:
        import json

        with self.storage.connection() as conn:
            row = conn.execute(
                "SELECT * FROM recall_idempotency_records WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        try:
            result = json.loads(str(row["result_json"] or "{}"))
        except (ValueError, TypeError):
            result = {}
        return IdempotentDeliverableRecord(
            idempotency_key=str(row["idempotency_key"]),
            request_id=str(row["request_id"]),
            request_digest=str(row["request_digest"]),
            run_id=str(row["run_id"]),
            result=result if isinstance(result, dict) else {},
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def save_idempotent_record(
        self,
        key: str,
        request_id: str,
        request_digest: str,
        run_id: str,
        result: dict[str, Any],
    ) -> IdempotentDeliverableRecord:
        import json

        now = format_utc_iso(datetime.now(timezone.utc))
        result_json = json.dumps(result, ensure_ascii=False, sort_keys=True)
        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO recall_idempotency_records (
                    idempotency_key, request_id, request_digest, run_id,
                    result_json, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'completed', ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    request_id = excluded.request_id,
                    request_digest = excluded.request_digest,
                    run_id = excluded.run_id,
                    result_json = excluded.result_json,
                    status = 'completed',
                    updated_at = excluded.updated_at
                """,
                (key, request_id, request_digest, run_id, result_json, now, now),
            )
        record = self.get_idempotent_record(key)
        assert record is not None
        return record
