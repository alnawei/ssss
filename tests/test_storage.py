"""Tests for SQLite Storage unique constraints, crash recovery, retries, backoff, and cursors."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import stat
from datetime import timedelta
from pathlib import Path

from storage import Storage
from tests.conftest import utc_ts


async def test_duplicate_message_rejected_but_same_url_new_message_allowed(storage: Storage):
    url = "https://sub.example.com/api?token=same"
    first = await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="CH1",
        message_id=10,
        message_link="https://t.me/ch1/10",
        urls=[url],
    )
    dup = await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="CH1",
        message_id=10,
        message_link="https://t.me/ch1/10",
        urls=[url],
        source_type="compensation",
    )
    second_msg = await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="CH1",
        message_id=11,
        message_link="https://t.me/ch1/11",
        urls=[url],
    )
    assert first.created is True
    assert dup.created is False
    assert dup.task_id == first.task_id
    assert second_msg.created is True
    assert second_msg.task_id != first.task_id


async def test_restart_recovers_processing_task_without_marking_succeeded(tmp_path: Path):
    db_path = tmp_path / "restart.db"
    s1 = Storage(str(db_path))
    await s1.init()
    enq = await s1.enqueue_message_task(
        channel_id=-1001,
        channel_title="CH1",
        message_id=1,
        message_link="https://t.me/ch1/1",
        urls=["https://sub.example.com/a"],
    )
    claimed = await s1.claim_next_task()
    assert claimed is not None and claimed.status == "processing"
    await s1.close()

    # Verify DB file permissions are restricted (0600)
    mode = stat.S_IMODE(os.stat(db_path).st_mode)
    assert mode == 0o600

    # Simulate process restart
    s2 = Storage(str(db_path))
    await s2.init()
    recovered = await s2.recover_interrupted_tasks()
    assert recovered == 1
    task = await s2.get_task(enq.task_id)
    assert task is not None
    assert task.status == "pending"
    assert task.published_message_id is None
    await s2.close()


async def test_retry_exponential_backoff_and_terminal_failure(storage: Storage):
    enq = await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="CH1",
        message_id=5,
        message_link="https://t.me/ch1/5",
        urls=["https://sub.example.com/retry"],
        max_retries=2,
    )
    t0 = utc_ts()

    c1 = await storage.claim_next_task(now=t0)
    assert c1 is not None
    st1 = await storage.mark_task_retry_or_failed(
        c1.id, "timeout 1", retryable=True, base_delay=5, max_delay=60, now=t0
    )
    assert st1 == "retry"
    # Not ready before 5s backoff
    assert await storage.claim_next_task(now=t0 + timedelta(seconds=4)) is None
    # Ready at 5s
    c2 = await storage.claim_next_task(now=t0 + timedelta(seconds=5))
    assert c2 is not None and c2.retry_count == 1

    st2 = await storage.mark_task_retry_or_failed(
        c2.id, "timeout 2", retryable=True, base_delay=5, max_delay=60, now=t0 + timedelta(seconds=5)
    )
    assert st2 == "retry"
    # Second backoff = 5 * 2^1 = 10s
    assert await storage.claim_next_task(now=t0 + timedelta(seconds=14)) is None
    c3 = await storage.claim_next_task(now=t0 + timedelta(seconds=15))
    assert c3 is not None and c3.retry_count == 2

    st3 = await storage.mark_task_retry_or_failed(
        c3.id, "timeout 3", retryable=True, base_delay=5, max_delay=60, now=t0 + timedelta(seconds=15)
    )
    assert st3 == "failed"
    final_task = await storage.get_task(enq.task_id)
    assert final_task is not None and final_task.status == "failed"
    assert final_task.completed_at is not None


async def test_concurrent_claims_are_isolated(storage: Storage):
    for msg_id in range(1, 6):
        await storage.enqueue_message_task(
            channel_id=-1001,
            channel_title="CH1",
            message_id=msg_id,
            message_link=f"https://t.me/ch1/{msg_id}",
            urls=[f"https://sub.example.com/{msg_id}"],
        )

    claimed = await asyncio.gather(*[storage.claim_next_task() for _ in range(8)])
    non_none = [c for c in claimed if c is not None]
    assert len(non_none) == 5
    assert len({c.id for c in non_none}) == 5
    assert [c.message_id for c in sorted(non_none, key=lambda x: x.message_id)] == [1, 2, 3, 4, 5]


async def test_cursor_contiguous_advance_and_atomic_enqueue(storage: Storage):
    await storage.set_channel_cursor(-1001, "CH1", "ch1", 100)
    # Gap at 101: message 102 must NOT advance cursor past 100
    assert await storage.advance_channel_cursor_if_contiguous(-1001, "CH1", "ch1", 102) is False
    assert await storage.get_channel_cursor(-1001) == 100

    # Contiguous message 101 advances cursor
    assert await storage.advance_channel_cursor_if_contiguous(-1001, "CH1", "ch1", 101) is True
    assert await storage.get_channel_cursor(-1001) == 101

    # Atomic enqueue + cursor advance
    await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="CH1",
        message_id=103,
        message_link="https://t.me/ch1/103",
        urls=["https://sub.example.com/103"],
        advance_cursor=True,
    )
    assert await storage.get_channel_cursor(-1001) == 103


async def test_processed_nodes_and_stats(storage: Storage):
    enq = await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="CH1",
        message_id=1,
        message_link="https://t.me/ch1/1",
        urls=["https://sub.example.com/1"],
    )
    await storage.mark_task_succeeded(
        enq.task_id,
        success_url_count=1,
        failed_url_count=0,
        raw_node_count=3,
        duplicate_node_count=1,
        node_count=2,
        protocol_counts={"vmess": 1, "vless": 1, "ss": 0, "ssr": 0, "trojan": 0},
        node_records=[
            ("fp-1", "vmess", "香港"),
            ("fp-2", "vless", "日本"),
            ("fp-1", "vmess", "香港"),  # duplicate ignored by UNIQUE(task_id, fingerprint)
        ],
        published_message_id=555,
    )
    stats = await storage.get_stats()
    assert stats["tasks_by_status"]["succeeded"] == 1
    assert stats["processed_node_records"] == 2
    assert stats["distinct_node_fingerprints"] == 2


async def test_v1_database_upgrades_to_v2_task_publications(tmp_path: Path):
    db_path = tmp_path / "v1_legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations VALUES (1, '2026-12-28T00:00:00+00:00');
        CREATE TABLE channel_cursors (
            channel_id INTEGER PRIMARY KEY,
            channel_title TEXT NOT NULL DEFAULT '',
            channel_username TEXT NOT NULL DEFAULT '',
            last_scanned_message_id INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE source_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            channel_title TEXT NOT NULL DEFAULT '',
            message_id INTEGER NOT NULL,
            message_date TEXT,
            message_link TEXT NOT NULL DEFAULT '',
            discovered_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            source_type TEXT NOT NULL DEFAULT 'realtime',
            updated_at TEXT NOT NULL,
            UNIQUE(channel_id, message_id)
        );
        CREATE TABLE subscription_tasks (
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
            status TEXT NOT NULL DEFAULT 'pending',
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
        CREATE TABLE processed_nodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            protocol TEXT NOT NULL,
            region_label TEXT NOT NULL DEFAULT '',
            first_seen_at TEXT NOT NULL,
            UNIQUE(task_id, fingerprint)
        );
        """
    )
    conn.close()

    upgraded = Storage(str(db_path))
    await upgraded.init()
    try:
        enq = await upgraded.enqueue_message_task(
            channel_id=-1001,
            channel_title="CH1",
            message_id=9,
            message_link="https://t.me/ch1/9",
            urls=["https://sub.example.com/9"],
        )
        await upgraded.record_task_publication(
            task_id=enq.task_id,
            profile_id="channel_1",
            channel_id=-100101,
            status="succeeded",
            published_message_id=101,
        )
        await upgraded.record_task_publication(
            task_id=enq.task_id,
            profile_id="channel_3",
            channel_id=-100103,
            status="failed",
            error_reason="timeout",
        )
        assert await upgraded.get_succeeded_profile_ids(enq.task_id) == {"channel_1"}
        pubs = await upgraded.get_task_publications(enq.task_id)
        assert len(pubs) == 2
        assert pubs[0].profile_id == "channel_1" and pubs[0].published_message_id == 101
        assert pubs[1].profile_id == "channel_3" and pubs[1].error_reason == "timeout"
    finally:
        await upgraded.close()
