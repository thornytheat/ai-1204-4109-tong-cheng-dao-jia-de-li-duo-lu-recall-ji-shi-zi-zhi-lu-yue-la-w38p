"""SQLite WAL 持久化底座、原子快照读写与通用 UTC 时间解析工具。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class DispatchGatewayError(Exception):
    """到家服务派单网关基础异常。"""

    def __init__(self, message: str, code: str = "dispatch_error") -> None:
        super().__init__(message)
        self.code = code


class OutOfServiceZoneError(DispatchGatewayError):
    """定位坐标超出已校准的城市服务网格范围。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="out_of_service_zone")


class CertificateOverlapError(DispatchGatewayError):
    """同一技师同品类资质证书生效窗口存在重叠冲突。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="certificate_overlap_conflict")


class RosterBoundaryError(DispatchGatewayError):
    """技师班次或封禁时间区间非法。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="invalid_roster_interval")


class PolicyConfigError(DispatchGatewayError):
    """SLA 与派单策略配置缺失或格式错误。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="policy_config_error")


def parse_utc_iso(raw_ts: str) -> datetime:
    """将 ISO-8601 时间字符串解析为带 UTC 时区的 datetime 对象。"""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise ValueError("Timestamp must be a non-empty ISO-8601 string")
    normalized = raw_ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc_iso(dt: datetime) -> str:
    """将 datetime 统一格式化为带 Z 后缀的 UTC ISO-8601 字符串。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compute_digest(payload: Any, length: int = 16) -> str:
    """对可 JSON 序列化对象生成确定性 SHA-256 摘要。"""
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:length]


def load_json_file(path: str | Path) -> dict[str, Any]:
    """安全读取 UTF-8 JSON 配置文件或样例数据集。"""
    file_path = Path(path)
    if not file_path.is_file():
        raise PolicyConfigError(f"JSON file not found: {file_path}")
    with file_path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise PolicyConfigError(f"Expected JSON object in {file_path}")
    return data


def atomic_write_json(path: str | Path, payload: dict[str, Any]) -> Path:
    """通过临时文件 + os.replace 原子写入 JSON 快照，避免并发半写损坏。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".dispatch_", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target


class DispatchStorage:
    """线程安全的 SQLite WAL 连接与版本元信息管理器。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._persistent_conn: sqlite3.Connection | None = None
        if str(self.db_path) == ":memory:":
            self._persistent_conn = self._open_raw_connection()
        self._init_meta_schema()

    def _open_raw_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if str(self.db_path) != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_meta_schema(self) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS gateway_state_versions (
                    namespace TEXT PRIMARY KEY,
                    version_seq INTEGER NOT NULL DEFAULT 1,
                    checksum TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """获取带锁的只读/查询连接。"""
        with self._lock:
            if self._persistent_conn is not None:
                yield self._persistent_conn
                return
            conn = self._open_raw_connection()
            try:
                yield conn
            finally:
                conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """执行显式事务并在异常时自动回滚。"""
        with self._lock:
            if self._persistent_conn is not None:
                conn = self._persistent_conn
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                return

            conn = self._open_raw_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def bump_namespace_version(
        self,
        conn: sqlite3.Connection,
        namespace: str,
        checksum: str,
        updated_at: str | None = None,
    ) -> tuple[int, str]:
        """在事务内递增指定命名空间版本号并记录确定性校验和。"""
        ts = updated_at or format_utc_iso(datetime.now(timezone.utc))
        row = conn.execute(
            "SELECT version_seq FROM gateway_state_versions WHERE namespace = ?",
            (namespace,),
        ).fetchone()
        next_seq = 1 if row is None else int(row["version_seq"]) + 1
        conn.execute(
            """
            INSERT INTO gateway_state_versions (namespace, version_seq, checksum, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(namespace) DO UPDATE SET
                version_seq = excluded.version_seq,
                checksum = excluded.checksum,
                updated_at = excluded.updated_at
            """,
            (namespace, next_seq, checksum, ts),
        )
        return next_seq, checksum

    def read_namespace_version(self, namespace: str) -> tuple[int, str]:
        """读取指定命名空间当前版本序列与校验和。"""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT version_seq, checksum FROM gateway_state_versions WHERE namespace = ?",
                (namespace,),
            ).fetchone()
            if row is None:
                return 0, compute_digest({"namespace": namespace, "empty": True})
            return int(row["version_seq"]), str(row["checksum"])

    def close(self) -> None:
        """显式关闭内存连接（如用于测试清理）。"""
        with self._lock:
            if self._persistent_conn is not None:
                self._persistent_conn.close()
                self._persistent_conn = None
