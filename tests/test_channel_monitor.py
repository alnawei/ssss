"""Tests for ChannelMonitor allowlist filtering, NewMessage handling, reconnection, and compensation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pytest

from channel_monitor import (
    ChannelConfigError,
    ChannelMonitor,
    SessionNotAuthorizedError,
    normalize_channel_id,
    parse_channel_spec,
)
from config import AppConfig
from storage import Storage
from subscription_extractor import SubscriptionExtractor


@dataclass
class FakeChannel:
    id: int
    title: str
    username: str = ""


@dataclass
class FakeMessage:
    id: int
    message: str
    chat_id: int
    entities: List[Any] = field(default_factory=list)
    date: datetime = field(default_factory=lambda: datetime(2026, 12, 29, 1, 0, tzinfo=timezone.utc))


@dataclass
class FakeEvent:
    message: FakeMessage
    chat_id: int


class FakeTelethonClient:
    def __init__(
        self,
        entities: Dict[Any, FakeChannel],
        messages_by_channel: Dict[int, List[FakeMessage]],
        *,
        authorized: bool = True,
    ) -> None:
        self.entities = entities
        self.messages_by_channel = messages_by_channel
        self.authorized = authorized
        self.connected = False
        self.handlers: List[tuple[Any, Any]] = []
        self.connect_calls = 0

    async def connect(self) -> None:
        self.connect_calls += 1
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def get_entity(self, identifier: Any) -> FakeChannel:
        if identifier not in self.entities:
            raise ValueError(f"Unknown channel {identifier}")
        return self.entities[identifier]

    def add_event_handler(self, callback: Any, event_builder: Any) -> None:
        self.handlers.append((callback, event_builder))

    def remove_event_handler(self, callback: Any) -> None:
        self.handlers = [(cb, eb) for cb, eb in self.handlers if cb != callback]

    async def iter_messages(
        self,
        entity: FakeChannel,
        *,
        limit: Optional[int] = None,
        min_id: int = 0,
        reverse: bool = False,
    ):
        channel_id = normalize_channel_id(entity)
        msgs = list(self.messages_by_channel.get(channel_id, []))
        if min_id > 0:
            msgs = [m for m in msgs if m.id > min_id]
        msgs.sort(key=lambda m: m.id, reverse=not reverse)
        if limit is not None:
            msgs = msgs[:limit]
        for msg in msgs:
            yield msg


def test_parse_channel_spec_variants():
    assert parse_channel_spec("@public_ch") == "public_ch"
    assert parse_channel_spec("https://t.me/public_ch") == "public_ch"
    assert parse_channel_spec("https://t.me/s/public_ch") == "public_ch"
    assert parse_channel_spec("t.me/public_ch") == "public_ch"
    assert parse_channel_spec("-1001234567890") == -1001234567890
    assert parse_channel_spec("https://t.me/c/1234567890/55") == -1001234567890
    assert parse_channel_spec("1234567890") == 1234567890

    with pytest.raises(ChannelConfigError):
        parse_channel_spec("https://t.me/+InviteSecretHash")
    with pytest.raises(ChannelConfigError):
        parse_channel_spec("https://t.me/joinchat/InviteHash")


async def test_unauthorized_session_raises_clear_error(test_config: AppConfig, storage: Storage):
    fake = FakeTelethonClient({}, {}, authorized=False)
    monitor = ChannelMonitor(
        test_config,
        storage,
        SubscriptionExtractor(),
        client_factory=lambda _cfg: fake,
    )
    with pytest.raises(SessionNotAuthorizedError) as exc_info:
        await monitor.start()
    assert "auth_telethon.py" in str(exc_info.value)


async def test_single_and_multi_channel_allowlist_and_baseline(test_config: AppConfig, storage: Storage):
    ch_a = FakeChannel(id=1001, title="Channel A", username="source_a")
    ch_b = FakeChannel(id=1002, title="Channel B", username="source_b")
    cid_a = normalize_channel_id(ch_a)
    cid_b = normalize_channel_id(ch_b)
    cid_other = -1009999

    fake = FakeTelethonClient(
        entities={"source_a": ch_a, "source_b": ch_b},
        messages_by_channel={
            cid_a: [FakeMessage(id=50, message="old https://old.example.com/sub", chat_id=cid_a)],
            cid_b: [FakeMessage(id=10, message="old https://old-b.example.com/sub", chat_id=cid_b)],
        },
    )
    notified = 0

    def on_notify() -> None:
        nonlocal notified
        notified += 1

    monitor = ChannelMonitor(
        test_config,
        storage,
        SubscriptionExtractor(),
        on_task_enqueued=on_notify,
        client_factory=lambda _cfg: fake,
        reconnect_check_interval=60.0,
    )
    await monitor.start()
    try:
        # First launch sets baseline without publishing historical messages
        assert await storage.get_channel_cursor(cid_a) == 50
        assert await storage.get_channel_cursor(cid_b) == 10
        assert await storage.list_tasks() == []

        # New message in allowlisted channel A => enqueued
        await monitor.on_new_message_event(
            FakeEvent(
                message=FakeMessage(id=51, message="new https://a.example.com/sub1", chat_id=cid_a),
                chat_id=cid_a,
            )
        )
        # New message in allowlisted channel B => enqueued
        await monitor.on_new_message_event(
            FakeEvent(
                message=FakeMessage(id=11, message="new https://b.example.com/sub2", chat_id=cid_b),
                chat_id=cid_b,
            )
        )
        # Message from non-allowlisted channel => ignored
        await monitor.on_new_message_event(
            FakeEvent(
                message=FakeMessage(id=1, message="spam https://evil.example.com/sub", chat_id=cid_other),
                chat_id=cid_other,
            )
        )
        # Message with no subscription links => ignored
        await monitor.on_new_message_event(
            FakeEvent(
                message=FakeMessage(id=52, message="纯聊天消息无链接", chat_id=cid_a),
                chat_id=cid_a,
            )
        )

        tasks = await storage.list_tasks()
        assert len(tasks) == 2
        assert {t.channel_id for t in tasks} == {cid_a, cid_b}
        assert notified == 2
    finally:
        await monitor.stop()


async def test_restart_compensation_and_deduplication_with_realtime(
    test_config: AppConfig, storage: Storage
):
    ch_a = FakeChannel(id=2001, title="Channel A", username="source_a")
    cid_a = normalize_channel_id(ch_a)
    cfg = AppConfig(
        **{
            **test_config.__dict__,
            "source_channels": ("@source_a",),
            "compensation_scan_limit": 2,
        }
    )

    # Previous run scanned up to message 100
    await storage.set_channel_cursor(cid_a, "Channel A", "source_a", 100)
    # Message 102 was already captured via realtime event before crash; 101 and 103 were missed.
    await storage.enqueue_message_task(
        channel_id=cid_a,
        channel_title="Channel A",
        message_id=102,
        message_link="https://t.me/source_a/102",
        urls=["https://sub.example.com/102"],
        source_type="realtime",
    )

    fake = FakeTelethonClient(
        entities={"source_a": ch_a},
        messages_by_channel={
            cid_a: [
                FakeMessage(id=100, message="https://sub.example.com/100", chat_id=cid_a),
                FakeMessage(id=101, message="https://sub.example.com/101", chat_id=cid_a),
                FakeMessage(id=102, message="https://sub.example.com/102", chat_id=cid_a),
                FakeMessage(id=103, message="no links here", chat_id=cid_a),
                FakeMessage(id=104, message="https://sub.example.com/104", chat_id=cid_a),
            ]
        },
    )
    monitor = ChannelMonitor(
        cfg,
        storage,
        SubscriptionExtractor(),
        client_factory=lambda _cfg: fake,
        reconnect_check_interval=60.0,
    )
    await monitor.start()
    try:
        tasks = await storage.list_tasks()
        assert [t.message_id for t in tasks] == [101, 102, 104]
        assert await storage.get_channel_cursor(cid_a) == 104
    finally:
        await monitor.stop()


async def test_reconnect_recovery_triggers_compensation(test_config: AppConfig, storage: Storage):
    ch_a = FakeChannel(id=3001, title="Channel A", username="source_a")
    cid_a = normalize_channel_id(ch_a)
    cfg = AppConfig(**{**test_config.__dict__, "source_channels": ("@source_a",)})

    msgs = [FakeMessage(id=10, message="https://sub.example.com/10", chat_id=cid_a)]
    fake = FakeTelethonClient(entities={"source_a": ch_a}, messages_by_channel={cid_a: msgs})

    monitor = ChannelMonitor(
        cfg,
        storage,
        SubscriptionExtractor(),
        client_factory=lambda _cfg: fake,
        reconnect_check_interval=0.1,
    )
    await monitor.start()
    try:
        assert await storage.get_channel_cursor(cid_a) == 10
        # Simulate disconnect and a message arriving while disconnected
        fake.connected = False
        msgs.append(FakeMessage(id=11, message="https://sub.example.com/11", chat_id=cid_a))

        await asyncio.sleep(0.35)
        assert fake.connected is True
        assert fake.connect_calls >= 2
        tasks = await storage.list_tasks()
        assert [t.message_id for t in tasks] == [11]
        assert await storage.get_channel_cursor(cid_a) == 11
    finally:
        await monitor.stop()


async def test_event_callback_catches_unexpected_exceptions(test_config: AppConfig, storage: Storage):
    ch_a = FakeChannel(id=4001, title="Channel A", username="source_a")
    cid_a = normalize_channel_id(ch_a)
    cfg = AppConfig(**{**test_config.__dict__, "source_channels": ("@source_a",)})

    class BrokenExtractor(SubscriptionExtractor):
        def extract_from_message(self, message: Any) -> List[str]:
            raise RuntimeError("boom inside extractor")

    fake = FakeTelethonClient(entities={"source_a": ch_a}, messages_by_channel={cid_a: []})
    monitor = ChannelMonitor(
        cfg, storage, BrokenExtractor(), client_factory=lambda _cfg: fake, reconnect_check_interval=60.0
    )
    await monitor.start()
    try:
        # Must log and swallow rather than crashing the event loop
        await monitor.on_new_message_event(
            FakeEvent(message=FakeMessage(id=1, message="x", chat_id=cid_a), chat_id=cid_a)
        )
    finally:
        await monitor.stop()
