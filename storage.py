"""SQLite persistence layer for source messages, channel cursors, tasks, and node fingerprints."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_cursors (
    channel_id INTEGER PRIMARY KEY,
    channel_title TEXT NOT NULL DEFAULT '',
    channel_username TEXT NOT NULL DEFAULT '',
    last_scanned_message_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    channel_title TEXT NOT NULL DEFAULT '',
    message_id INTEGER NOT NULL,
    message_date TEXT,
    message_link TEXT NOT NULL DEFAULT '',
    discovered_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending', 'processing', 'retry', 'succeeded', 'failed')),
    source_type TEXT NOT NULL DEFAULT 'realtime'
        CHECK(source_type IN ('realtime', 'compensation')),
    updated_at TEXT NOT NULL,
    UNIQUE(channel_id, message_id)
);

CREATE TABLE IF NOT EXISTS subscription_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    channel_title TEXT NOT NULL DEFAULT '',
    message_id INTEGER NOT NULL,
    message_link TEXT NOT NULL DEFAULT '',
    urls_json TEXT NOT NULL,
    raw_url_count INTEGER NOT NULL DEFAULT 0,
    success_url_count INTEGER NOT NULL DEFAULT 0,
    failed_url_count INTEGER NOT NULL DEFAULT 0,
    raw_node_count INTEGER NOT NULL DEFAULT 0,
    duplicate_node_count INTEGER NOT NULL DEFAULT 0,
    node_count INTEGER NOT NULL DEFAULT 0,
    protocol_counts_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending', 'processing', 'retry', 'succeeded', 'failed')),
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    next_retry_at TEXT,
    published_message_id INTEGER,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL,
    error_reason TEXT,
    UNIQUE(channel_id, message_id)
);

CREATE TABLE IF NOT EXISTS processed_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    protocol TEXT NOT NULL,
    region_label TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    UNIQUE(task_id, fingerprint),
    FOREIGN KEY(task_id) REFERENCES subscription_tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS task_publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    profile_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('succeeded', 'failed')),
    published_message_id INTEGER,
    error_reason TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(task_id, profile_id),
    FOREIGN KEY(task_id) REFERENCES subscription_tasks(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_tasks_status_next_retry
    ON subscription_tasks(status, next_retry_at, message_id, id);

CREATE INDEX IF NOT EXISTS idx_source_messages_status
    ON source_messages(status);

CREATE INDEX IF NOT EXISTS idx_processed_nodes_fingerprint
    ON processed_nodes(fingerprint);

CREATE INDEX IF NOT EXISTS idx_task_publications_task
    ON task_publications(task_id, status);
"""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class EnqueueResult:
    created: bool
    task_id: Optional[int]


@dataclass(frozen=True)
class TaskPublication:
    id: int
    task_id: int
    profile_id: str
    channel_id: str
    status: str
    published_message_id: Optional[int]
    error_reason: Optional[str]
    updated_at: str


@dataclass(frozen=True)
class SubscriptionTask:
    id: int
    channel_id: int
    channel_title: str
    message_id: int
    message_link: str
    urls: Tuple[str, ...]
    raw_url_count: int
    success_url_count: int
    failed_url_count: int
    raw_node_count: int
    duplicate_node_count: int
    node_count: int
    protocol_counts: Dict[str, int]
    status: str
    retry_count: int
    max_retries: int
    next_retry_at: Optional[str]
    published_message_id: Optional[int]
    created_at: str
    started_at: Optional[str]
    completed_at: Optional[str]
    updated_at: str
    error_reason: Optional[str]


def _row_to_task(row: sqlite3.Row) -> SubscriptionTask:
    return SubscriptionTask(
        id=int(row["id"]),
        channel_id=int(row["channel_id"]),
        channel_title=str(row["channel_title"]),
        message_id=int(row["message_id"]),
        message_link=str(row["message_link"]),
        urls=tuple(json.loads(row["urls_json"])),
        raw_url_count=int(row["raw_url_count"]),
        success_url_count=int(row["success_url_count"]),
        failed_url_count=int(row["failed_url_count"]),
        raw_node_count=int(row["raw_node_count"]),
        duplicate_node_count=int(row["duplicate_node_count"]),
        node_count=int(row["node_count"]),
        protocol_counts=dict(json.loads(row["protocol_counts_json"] or "{}")),
        status=str(row["status"]),
        retry_count=int(row["retry_count"]),
        max_retries=int(row["max_retries"]),
        next_retry_at=row["next_retry_at"],
        published_message_id=row["published_message_id"],
        created_at=str(row["created_at"]),
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        updated_at=str(row["updated_at"]),
        error_reason=row["error_reason"],
    )


class Storage:
    """Thread-safe async wrapper around SQLite with WAL and atomic task transitions."""

    def __init__(self, database_path: str) -> None:
        self.database_path = str(database_path)
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = threading.Lock()

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Storage 尚未初始化，请先调用 init()")
        return self._conn

    def _init_sync(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            db_path = Path(self.database_path)
            if self.database_path != ":memory:":
                db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.database_path,
                isolation_level=None,  # explicit BEGIN IMMEDIATE transactions
                check_same_thread=False,
                timeout=15.0,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            if self.database_path != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = FULL;")

            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.executescript(_SCHEMA_SQL)
                now_str = _format_iso(_utc_now())
                conn.executemany(
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    [(ver, now_str) for ver in range(1, SCHEMA_VERSION + 1)],
                )
                # Note: executescript implicitly commits in Python sqlite3, so re-assert commit state safely.
                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                conn.close()
                raise

            if self.database_path != ":memory:":
                try:
                    os.chmod(db_path, 0o600)
                except OSError:
                    pass

            self._conn = conn

    async def init(self) -> None:
        await asyncio.to_thread(self._init_sync)

    def _close_sync(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    async def close(self) -> None:
        await asyncio.to_thread(self._close_sync)

    def _enqueue_message_task_sync(
        self,
        *,
        channel_id: int,
        channel_title: str,
        channel_username: str,
        message_id: int,
        message_date: Optional[datetime],
        message_link: str,
        urls: Sequence[str],
        source_type: str,
        max_retries: int,
        advance_cursor: bool,
    ) -> EnqueueResult:
        now_str = _format_iso(_utc_now())
        msg_date_str = _format_iso(message_date)
        urls_list = list(urls)
        urls_json = json.dumps(urls_list, ensure_ascii=False)

        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur_msg = conn.execute(
                    """
                    INSERT OR IGNORE INTO source_messages (
                        channel_id, channel_title, message_id, message_date,
                        message_link, discovered_at, status, source_type, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        channel_id,
                        channel_title,
                        message_id,
                        msg_date_str,
                        message_link,
                        now_str,
                        source_type,
                        now_str,
                    ),
                )
                cur_task = conn.execute(
                    """
                    INSERT OR IGNORE INTO subscription_tasks (
                        channel_id, channel_title, message_id, message_link,
                        urls_json, raw_url_count, status, max_retries,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (
                        channel_id,
                        channel_title,
                        message_id,
                        message_link,
                        urls_json,
                        len(urls_list),
                        max_retries,
                        now_str,
                        now_str,
                    ),
                )
                created = cur_task.rowcount == 1
                if created:
                    task_id = int(cur_task.lastrowid)
                else:
                    row = conn.execute(
                        "SELECT id FROM subscription_tasks WHERE channel_id = ? AND message_id = ?",
                        (channel_id, message_id),
                    ).fetchone()
                    task_id = int(row["id"]) if row else None
                    # Ensure message row matches task existence even in edge cases.
                    if cur_msg.rowcount == 0 and task_id is None:
                        created = False

                if advance_cursor:
                    conn.execute(
                        """
                        INSERT INTO channel_cursors (
                            channel_id, channel_title, channel_username,
                            last_scanned_message_id, updated_at
                        ) VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(channel_id) DO UPDATE SET
                            channel_title = excluded.channel_title,
                            channel_username = CASE
                                WHEN excluded.channel_username != '' THEN excluded.channel_username
                                ELSE channel_cursors.channel_username
                            END,
                            last_scanned_message_id = MAX(
                                channel_cursors.last_scanned_message_id,
                                excluded.last_scanned_message_id
                            ),
                            updated_at = excluded.updated_at
                        """,
                        (channel_id, channel_title, channel_username, message_id, now_str),
                    )
                conn.execute("COMMIT;")
                return EnqueueResult(created=created, task_id=task_id)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    async def enqueue_message_task(
        self,
        *,
        channel_id: int,
        channel_title: str,
        message_id: int,
        message_link: str,
        urls: Sequence[str],
        channel_username: str = "",
        message_date: Optional[datetime] = None,
        source_type: str = "realtime",
        max_retries: int = 3,
        advance_cursor: bool = False,
    ) -> EnqueueResult:
        return await asyncio.to_thread(
            self._enqueue_message_task_sync,
            channel_id=channel_id,
            channel_title=channel_title,
            channel_username=channel_username,
            message_id=message_id,
            message_date=message_date,
            message_link=message_link,
            urls=urls,
            source_type=source_type,
            max_retries=max_retries,
            advance_cursor=advance_cursor,
        )

    def _get_channel_cursor_sync(self, channel_id: int) -> Optional[int]:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT last_scanned_message_id FROM channel_cursors WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            return int(row["last_scanned_message_id"]) if row else None

    async def get_channel_cursor(self, channel_id: int) -> Optional[int]:
        return await asyncio.to_thread(self._get_channel_cursor_sync, channel_id)

    def _set_channel_cursor_sync(
        self,
        channel_id: int,
        channel_title: str,
        channel_username: str,
        message_id: int,
    ) -> None:
        now_str = _format_iso(_utc_now())
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO channel_cursors (
                        channel_id, channel_title, channel_username,
                        last_scanned_message_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(channel_id) DO UPDATE SET
                        channel_title = excluded.channel_title,
                        channel_username = CASE
                            WHEN excluded.channel_username != '' THEN excluded.channel_username
                            ELSE channel_cursors.channel_username
                        END,
                        last_scanned_message_id = MAX(
                            channel_cursors.last_scanned_message_id,
                            excluded.last_scanned_message_id
                        ),
                        updated_at = excluded.updated_at
                    """,
                    (channel_id, channel_title, channel_username, message_id, now_str),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    async def set_channel_cursor(
        self,
        channel_id: int,
        channel_title: str,
        channel_username: str,
        message_id: int,
    ) -> None:
        await asyncio.to_thread(
            self._set_channel_cursor_sync,
            channel_id,
            channel_title,
            channel_username,
            message_id,
        )

    def _advance_cursor_if_contiguous_sync(
        self,
        channel_id: int,
        channel_title: str,
        channel_username: str,
        message_id: int,
    ) -> bool:
        """Advance cursor only if message_id == last_scanned + 1 to never skip missed message gaps."""
        now_str = _format_iso(_utc_now())
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT last_scanned_message_id FROM channel_cursors WHERE channel_id = ?",
                    (channel_id,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return False
                last_id = int(row["last_scanned_message_id"])
                if message_id != last_id + 1:
                    conn.execute("COMMIT;")
                    return False
                conn.execute(
                    """
                    UPDATE channel_cursors
                    SET channel_title = ?,
                        channel_username = CASE WHEN ? != '' THEN ? ELSE channel_username END,
                        last_scanned_message_id = ?,
                        updated_at = ?
                    WHERE channel_id = ?
                    """,
                    (channel_title, channel_username, channel_username, message_id, now_str, channel_id),
                )
                conn.execute("COMMIT;")
                return True
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    async def advance_channel_cursor_if_contiguous(
        self,
        channel_id: int,
        channel_title: str,
        channel_username: str,
        message_id: int,
    ) -> bool:
        return await asyncio.to_thread(
            self._advance_cursor_if_contiguous_sync,
            channel_id,
            channel_title,
            channel_username,
            message_id,
        )

    def _recover_interrupted_tasks_sync(self) -> int:
        now_str = _format_iso(_utc_now())
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                rows = conn.execute(
                    "SELECT id, channel_id, message_id FROM subscription_tasks WHERE status = 'processing'"
                ).fetchall()
                if not rows:
                    conn.execute("COMMIT;")
                    return 0
                conn.execute(
                    """
                    UPDATE subscription_tasks
                    SET status = 'pending', started_at = NULL, updated_at = ?
                    WHERE status = 'processing'
                    """,
                    (now_str,),
                )
                conn.executemany(
                    """
                    UPDATE source_messages
                    SET status = 'pending', updated_at = ?
                    WHERE channel_id = ? AND message_id = ? AND status = 'processing'
                    """,
                    [(now_str, int(r["channel_id"]), int(r["message_id"])) for r in rows],
                )
                conn.execute("COMMIT;")
                return len(rows)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    async def recover_interrupted_tasks(self) -> int:
        return await asyncio.to_thread(self._recover_interrupted_tasks_sync)

    def _claim_next_task_sync(self, now: Optional[datetime]) -> Optional[SubscriptionTask]:
        now_dt = now or _utc_now()
        now_str = _format_iso(now_dt)
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    """
                    SELECT * FROM subscription_tasks
                    WHERE status = 'pending'
                       OR (status = 'retry' AND (next_retry_at IS NULL OR next_retry_at <= ?))
                    ORDER BY message_id ASC, id ASC
                    LIMIT 1
                    """,
                    (now_str,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return None
                task_id = int(row["id"])
                channel_id = int(row["channel_id"])
                message_id = int(row["message_id"])
                conn.execute(
                    """
                    UPDATE subscription_tasks
                    SET status = 'processing', started_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (now_str, now_str, task_id),
                )
                conn.execute(
                    """
                    UPDATE source_messages
                    SET status = 'processing', updated_at = ?
                    WHERE channel_id = ? AND message_id = ?
                    """,
                    (now_str, channel_id, message_id),
                )
                updated_row = conn.execute(
                    "SELECT * FROM subscription_tasks WHERE id = ?", (task_id,)
                ).fetchone()
                conn.execute("COMMIT;")
                return _row_to_task(updated_row)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    async def claim_next_task(self, now: Optional[datetime] = None) -> Optional[SubscriptionTask]:
        return await asyncio.to_thread(self._claim_next_task_sync, now)

    def _mark_task_succeeded_sync(
        self,
        *,
        task_id: int,
        success_url_count: int,
        failed_url_count: int,
        raw_node_count: int,
        duplicate_node_count: int,
        node_count: int,
        protocol_counts: Dict[str, int],
        node_records: Sequence[Tuple[str, str, str]],
        published_message_id: Optional[int],
    ) -> None:
        now_str = _format_iso(_utc_now())
        proto_json = json.dumps(protocol_counts, ensure_ascii=False)
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                task_row = conn.execute(
                    "SELECT channel_id, message_id FROM subscription_tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if task_row is None:
                    raise ValueError(f"任务不存在: {task_id}")
                conn.execute(
                    """
                    UPDATE subscription_tasks
                    SET status = 'succeeded',
                        success_url_count = ?,
                        failed_url_count = ?,
                        raw_node_count = ?,
                        duplicate_node_count = ?,
                        node_count = ?,
                        protocol_counts_json = ?,
                        published_message_id = ?,
                        completed_at = ?,
                        updated_at = ?,
                        next_retry_at = NULL,
                        error_reason = NULL
                    WHERE id = ?
                    """,
                    (
                        success_url_count,
                        failed_url_count,
                        raw_node_count,
                        duplicate_node_count,
                        node_count,
                        proto_json,
                        published_message_id,
                        now_str,
                        now_str,
                        task_id,
                    ),
                )
                conn.execute(
                    """
                    UPDATE source_messages
                    SET status = 'succeeded', updated_at = ?
                    WHERE channel_id = ? AND message_id = ?
                    """,
                    (now_str, int(task_row["channel_id"]), int(task_row["message_id"])),
                )
                if node_records:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO processed_nodes (
                            task_id, fingerprint, protocol, region_label, first_seen_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        [
                            (task_id, fp, proto, region, now_str)
                            for fp, proto, region in node_records
                        ],
                    )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    async def mark_task_succeeded(
        self,
        task_id: int,
        *,
        success_url_count: int,
        failed_url_count: int,
        raw_node_count: int,
        duplicate_node_count: int,
        node_count: int,
        protocol_counts: Dict[str, int],
        node_records: Sequence[Tuple[str, str, str]],
        published_message_id: Optional[int],
    ) -> None:
        await asyncio.to_thread(
            self._mark_task_succeeded_sync,
            task_id=task_id,
            success_url_count=success_url_count,
            failed_url_count=failed_url_count,
            raw_node_count=raw_node_count,
            duplicate_node_count=duplicate_node_count,
            node_count=node_count,
            protocol_counts=protocol_counts,
            node_records=node_records,
            published_message_id=published_message_id,
        )

    def _mark_task_retry_or_failed_sync(
        self,
        *,
        task_id: int,
        error_reason: str,
        retryable: bool,
        base_delay: int,
        max_delay: int,
        now: Optional[datetime],
        partial_stats: Optional[Dict[str, Any]],
    ) -> str:
        now_dt = now or _utc_now()
        now_str = _format_iso(now_dt)
        safe_reason = (error_reason or "")[:1000]

        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT channel_id, message_id, retry_count, max_retries FROM subscription_tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise ValueError(f"任务不存在: {task_id}")
                retry_count = int(row["retry_count"])
                max_retries = int(row["max_retries"])

                if retryable and retry_count < max_retries:
                    delay_seconds = min(max_delay, base_delay * (2 ** retry_count))
                    next_retry_str = _format_iso(now_dt + timedelta(seconds=delay_seconds))
                    new_status = "retry"
                    new_retry_count = retry_count + 1
                    completed_at = None
                else:
                    next_retry_str = None
                    new_status = "failed"
                    new_retry_count = retry_count + (1 if retryable else 0)
                    completed_at = now_str

                stats = partial_stats or {}
                conn.execute(
                    """
                    UPDATE subscription_tasks
                    SET status = ?,
                        retry_count = ?,
                        next_retry_at = ?,
                        completed_at = ?,
                        updated_at = ?,
                        error_reason = ?,
                        success_url_count = COALESCE(?, success_url_count),
                        failed_url_count = COALESCE(?, failed_url_count),
                        raw_node_count = COALESCE(?, raw_node_count),
                        duplicate_node_count = COALESCE(?, duplicate_node_count),
                        node_count = COALESCE(?, node_count),
                        protocol_counts_json = COALESCE(?, protocol_counts_json)
                    WHERE id = ?
                    """,
                    (
                        new_status,
                        new_retry_count,
                        next_retry_str,
                        completed_at,
                        now_str,
                        safe_reason,
                        stats.get("success_url_count"),
                        stats.get("failed_url_count"),
                        stats.get("raw_node_count"),
                        stats.get("duplicate_node_count"),
                        stats.get("node_count"),
                        (
                            json.dumps(stats["protocol_counts"], ensure_ascii=False)
                            if "protocol_counts" in stats and stats["protocol_counts"] is not None
                            else None
                        ),
                        task_id,
                    ),
                )
                conn.execute(
                    """
                    UPDATE source_messages
                    SET status = ?, updated_at = ?
                    WHERE channel_id = ? AND message_id = ?
                    """,
                    (new_status, now_str, int(row["channel_id"]), int(row["message_id"])),
                )
                conn.execute("COMMIT;")
                return new_status
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    async def mark_task_retry_or_failed(
        self,
        task_id: int,
        error_reason: str,
        *,
        retryable: bool,
        base_delay: int = 5,
        max_delay: int = 300,
        now: Optional[datetime] = None,
        partial_stats: Optional[Dict[str, Any]] = None,
    ) -> str:
        return await asyncio.to_thread(
            self._mark_task_retry_or_failed_sync,
            task_id=task_id,
            error_reason=error_reason,
            retryable=retryable,
            base_delay=base_delay,
            max_delay=max_delay,
            now=now,
            partial_stats=partial_stats,
        )

    def _get_task_sync(self, task_id: int) -> Optional[SubscriptionTask]:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT * FROM subscription_tasks WHERE id = ?", (task_id,)).fetchone()
            return _row_to_task(row) if row else None

    async def get_task(self, task_id: int) -> Optional[SubscriptionTask]:
        return await asyncio.to_thread(self._get_task_sync, task_id)

    def _list_tasks_sync(self, status: Optional[str] = None, limit: int = 100) -> List[SubscriptionTask]:
        with self._lock:
            conn = self._require_conn()
            if status:
                rows = conn.execute(
                    "SELECT * FROM subscription_tasks WHERE status = ? ORDER BY message_id ASC, id ASC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM subscription_tasks ORDER BY message_id ASC, id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [_row_to_task(r) for r in rows]

    async def list_tasks(
        self, status: Optional[str] = None, limit: int = 100
    ) -> List[SubscriptionTask]:
        return await asyncio.to_thread(self._list_tasks_sync, status, limit)

    def _get_stats_sync(self) -> Dict[str, Any]:
        with self._lock:
            conn = self._require_conn()
            task_rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM subscription_tasks GROUP BY status"
            ).fetchall()
            by_status = {str(r["status"]): int(r["cnt"]) for r in task_rows}
            total_nodes = int(conn.execute("SELECT COUNT(*) AS cnt FROM processed_nodes").fetchone()["cnt"])
            total_messages = int(conn.execute("SELECT COUNT(*) AS cnt FROM source_messages").fetchone()["cnt"])
            distinct_fingerprints = int(
                conn.execute("SELECT COUNT(DISTINCT fingerprint) AS cnt FROM processed_nodes").fetchone()["cnt"]
            )
            return {
                "tasks_by_status": by_status,
                "source_messages": total_messages,
                "processed_node_records": total_nodes,
                "distinct_node_fingerprints": distinct_fingerprints,
            }

    async def get_stats(self) -> Dict[str, Any]:
        return await asyncio.to_thread(self._get_stats_sync)

    def _record_task_publication_sync(
        self,
        *,
        task_id: int,
        profile_id: str,
        channel_id: str,
        status: str,
        published_message_id: Optional[int],
        error_reason: Optional[str],
    ) -> None:
        now_str = _format_iso(_utc_now())
        safe_reason = (error_reason or "")[:1000] if error_reason else None
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO task_publications (
                        task_id, profile_id, channel_id, status,
                        published_message_id, error_reason, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id, profile_id) DO UPDATE SET
                        channel_id = excluded.channel_id,
                        status = excluded.status,
                        published_message_id = COALESCE(
                            excluded.published_message_id,
                            task_publications.published_message_id
                        ),
                        error_reason = excluded.error_reason,
                        updated_at = excluded.updated_at
                    """,
                    (
                        task_id,
                        profile_id,
                        str(channel_id),
                        status,
                        published_message_id,
                        safe_reason,
                        now_str,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    async def record_task_publication(
        self,
        *,
        task_id: int,
        profile_id: str,
        channel_id: Any,
        status: str,
        published_message_id: Optional[int] = None,
        error_reason: Optional[str] = None,
    ) -> None:
        await asyncio.to_thread(
            self._record_task_publication_sync,
            task_id=task_id,
            profile_id=profile_id,
            channel_id=str(channel_id),
            status=status,
            published_message_id=published_message_id,
            error_reason=error_reason,
        )

    def _get_task_publications_sync(self, task_id: int) -> List[TaskPublication]:
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                "SELECT * FROM task_publications WHERE task_id = ? ORDER BY profile_id ASC",
                (task_id,),
            ).fetchall()
            return [
                TaskPublication(
                    id=int(r["id"]),
                    task_id=int(r["task_id"]),
                    profile_id=str(r["profile_id"]),
                    channel_id=str(r["channel_id"]),
                    status=str(r["status"]),
                    published_message_id=r["published_message_id"],
                    error_reason=r["error_reason"],
                    updated_at=str(r["updated_at"]),
                )
                for r in rows
            ]

    async def get_task_publications(self, task_id: int) -> List[TaskPublication]:
        return await asyncio.to_thread(self._get_task_publications_sync, task_id)

    def _get_succeeded_profile_ids_sync(self, task_id: int) -> Set[str]:
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(
                "SELECT profile_id FROM task_publications WHERE task_id = ? AND status = 'succeeded'",
                (task_id,),
            ).fetchall()
            return {str(r["profile_id"]) for r in rows}

    async def get_succeeded_profile_ids(self, task_id: int) -> Set[str]:
        return await asyncio.to_thread(self._get_succeeded_profile_ids_sync, task_id)
