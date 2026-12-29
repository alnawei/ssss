"""End-to-end pipeline and shared manual Bot handler regression tests."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from config import AppConfig
from node_bot import build_router
from pipeline import SubscriptionPipeline
from publisher import ChannelPublisher
from storage import Storage
from subscription_extractor import SubscriptionExtractor
from subscription_service import SubscriptionService
from tests.conftest import (
    FakeFetcher,
    FakeSentMessage,
    make_ss_legacy,
    make_ss_sip002,
    make_ssr,
    make_trojan,
    make_vless,
    make_vmess,
)
from worker_client import WorkerPermanentError, WorkerRetryableError


async def test_pipeline_merges_multiple_subs_dedups_and_publishes_single_file(
    test_config: AppConfig, storage: Storage
):
    sub1_raw = "\n".join(
        [
            make_vmess(ps="HK 01"),
            make_ss_sip002(name="US 01"),
        ]
    )
    sub1_b64 = base64.b64encode(sub1_raw.encode("utf-8")).decode("ascii")
    sub2_raw = "\n".join(
        [
            make_ss_legacy(name="US Duplicate Legacy"),  # same fingerprint as sub1 SS
            make_vless(name="JP 01"),
            make_ssr(remarks="德国 01"),
            make_trojan(name="新加坡 01"),
        ]
    )
    fetcher = FakeFetcher(
        {
            "https://s1.example.com/sub?t=1": sub1_b64,
            "https://s2.example.com/sub?t=2": sub2_raw,
            "https://s3.example.com/sub?t=3": WorkerPermanentError("upstream 404"),
        }
    )
    service = SubscriptionService(fetcher, custom_suffix=test_config.custom_suffix)

    published = []

    class FakeBot:
        async def send_document(self, chat_id, document, caption, parse_mode):
            published.append(
                {
                    "chat_id": chat_id,
                    "filename": document.filename,
                    "content": Path(document.path).read_text(encoding="utf-8"),
                    "caption": caption,
                    "parse_mode": parse_mode,
                }
            )
            return FakeSentMessage(message_id=9001)

    publisher = ChannelPublisher(FakeBot(), test_config.output_channel_id, test_config.temp_dir)
    pipeline = SubscriptionPipeline(test_config, storage, service, publisher, poll_interval=0.1)

    enq = await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="TestChannel",
        message_id=77,
        message_link="https://t.me/testch/77",
        urls=[
            "https://s1.example.com/sub?t=1",
            "https://s2.example.com/sub?t=2",
            "https://s3.example.com/sub?t=3",
        ],
    )
    task = await storage.claim_next_task()
    assert task is not None
    status = await pipeline.process_one_task(task)
    assert status == "succeeded"

    assert len(published) == 1
    pub = published[0]
    assert pub["chat_id"] == test_config.output_channel_id
    lines = [ln for ln in pub["content"].splitlines() if ln.strip()]
    assert len(lines) == 5  # 6 raw nodes - 1 duplicate SS = 5
    assert "✅ 节点预览：（可直接点击复制单个节点导入）" in pub["caption"]
    assert "<code>" in pub["caption"]
    assert "(共 5 条节点，完整内容请查看本文档 👆)" in pub["caption"]
    assert "来源频道" not in pub["caption"]
    assert "来源消息" not in pub["caption"]
    assert "s1.example.com" not in pub["caption"]

    stored = await storage.get_task(enq.task_id)
    assert stored is not None
    assert stored.status == "succeeded"
    assert stored.published_message_id == 9001
    assert stored.raw_url_count == 3
    assert stored.success_url_count == 2
    assert stored.failed_url_count == 1
    assert stored.raw_node_count == 6
    assert stored.duplicate_node_count == 1
    assert stored.node_count == 5


async def test_pipeline_does_not_publish_when_all_subs_fail(
    test_config: AppConfig, storage: Storage
):
    fetcher = FakeFetcher(
        {
            "https://bad1.example.com/sub": WorkerRetryableError("timeout"),
            "https://bad2.example.com/sub": WorkerPermanentError("404"),
        }
    )
    service = SubscriptionService(fetcher)
    bot = MagicMock()
    bot.send_document = AsyncMock()
    bot.send_message = AsyncMock()

    publisher = ChannelPublisher(bot, test_config.output_channel_id, test_config.temp_dir)
    pipeline = SubscriptionPipeline(test_config, storage, service, publisher)

    enq = await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="TestChannel",
        message_id=88,
        message_link="https://t.me/testch/88",
        urls=["https://bad1.example.com/sub", "https://bad2.example.com/sub"],
    )
    claimed = await storage.claim_next_task()
    status = await pipeline.process_one_task(claimed)
    assert status == "retry"
    bot.send_document.assert_not_called()

    stored = await storage.get_task(enq.task_id)
    assert stored is not None and stored.status == "retry"

    # Permanent-only failure moves directly to failed without publishing
    fetcher2 = FakeFetcher({"https://perm.example.com/sub": WorkerPermanentError("403")})
    pipeline2 = SubscriptionPipeline(
        AppConfig(**{**test_config.__dict__, "failure_notify_enabled": True, "failure_notify_chat_id": 12345}),
        storage,
        SubscriptionService(fetcher2),
        ChannelPublisher(
            bot,
            test_config.output_channel_id,
            test_config.temp_dir,
            failure_notify_enabled=True,
            failure_notify_chat_id=12345,
        ),
    )
    await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="TestChannel",
        message_id=89,
        message_link="https://t.me/testch/89",
        urls=["https://perm.example.com/sub"],
    )
    # Force-claim task 89 by bypassing retry delay via fresh DB status check
    all_pending = [t for t in await storage.list_tasks("pending") if t.message_id == 89]
    assert len(all_pending) == 1
    status2 = await pipeline2.process_one_task(all_pending[0])
    assert status2 == "failed"
    bot.send_document.assert_not_called()
    bot.send_message.assert_awaited_once()


async def test_pipeline_respects_max_concurrent_jobs(test_config: AppConfig, storage: Storage):
    active = 0
    max_seen = 0

    class SlowFetcher:
        async def fetch_subscription(self, _url: str) -> str:
            nonlocal active, max_seen
            active += 1
            max_seen = max(max_seen, active)
            await asyncio.sleep(0.08)
            active -= 1
            return make_vless(host=f"{id(self)}.example.com", name="JP 01")

    class FastBot:
        def __init__(self) -> None:
            self.n = 0

        async def send_document(self, **_kwargs):
            self.n += 1
            return FakeSentMessage(message_id=self.n)

    cfg = AppConfig(**{**test_config.__dict__, "max_concurrent_jobs": 2})
    for i in range(5):
        await storage.enqueue_message_task(
            channel_id=-1001,
            channel_title="TestChannel",
            message_id=200 + i,
            message_link=f"https://t.me/testch/{200 + i}",
            urls=[f"https://sub{i}.example.com/sub"],
        )

    pipeline = SubscriptionPipeline(
        cfg,
        storage,
        SubscriptionService(SlowFetcher()),
        ChannelPublisher(FastBot(), cfg.output_channel_id, cfg.temp_dir),
        poll_interval=0.05,
    )
    await pipeline.start()
    try:
        for _ in range(40):
            stats = await storage.get_stats()
            if stats["tasks_by_status"].get("succeeded", 0) == 5:
                break
            await asyncio.sleep(0.05)
        assert (await storage.get_stats())["tasks_by_status"].get("succeeded", 0) == 5
        assert max_seen <= 2
    finally:
        await pipeline.stop()


async def test_manual_bot_router_reuses_subscription_service(test_config: AppConfig):
    fetcher = FakeFetcher({"https://manual.example.com/sub": make_vmess(ps="HK 01")})
    service = SubscriptionService(fetcher, custom_suffix=test_config.custom_suffix)
    router = build_router(test_config, SubscriptionExtractor(), service)

    # Second message handler is handle_sub_link
    handler = router.message.handlers[1].callback

    sent_docs = []
    processing_msg = MagicMock()
    processing_msg.edit_text = AsyncMock()
    processing_msg.delete = AsyncMock()

    fake_message = MagicMock()
    fake_message.text = "请解析 https://manual.example.com/sub"
    fake_message.caption = None
    fake_message.entities = None
    fake_message.caption_entities = None
    fake_message.from_user = MagicMock(id=42)
    fake_message.reply = AsyncMock(return_value=processing_msg)

    async def capture_reply_document(document, caption, parse_mode):
        sent_docs.append((Path(document.path).read_text(encoding="utf-8"), caption, parse_mode))

    fake_message.reply_document = AsyncMock(side_effect=capture_reply_document)

    await handler(fake_message)
    assert fetcher.calls == ["https://manual.example.com/sub"]
    assert len(sent_docs) == 1
    assert "香港" in sent_docs[0][1] or "vmess://" in sent_docs[0][0]
    assert sent_docs[0][2] == "HTML"
    processing_msg.delete.assert_awaited_once()


async def test_application_selects_monitor_mode_and_initializes_fatal_error(test_config: AppConfig):
    from channel_monitor import ChannelMonitor
    from node_bot import Application
    from web_channel_monitor import WebChannelMonitor

    web_cfg = AppConfig(**{**test_config.__dict__, "monitor_mode": "web"})
    web_app = Application(web_cfg)
    try:
        assert isinstance(web_app.monitor, WebChannelMonitor)
        assert web_app._fatal_error is None
    finally:
        await web_app.bot.session.close()

    telethon_cfg = AppConfig(**{**test_config.__dict__, "monitor_mode": "telethon"})
    telethon_app = Application(telethon_cfg)
    try:
        assert isinstance(telethon_app.monitor, ChannelMonitor)
        assert telethon_app._fatal_error is None
        assert telethon_app.monitor.on_fatal_error == telethon_app._handle_fatal_error
    finally:
        await telethon_app.bot.session.close()


async def test_pipeline_partial_profile_failure_retries_only_failed_channel(
    test_config: AppConfig, storage: Storage, monkeypatch
):
    from aiogram.exceptions import TelegramNetworkError
    from publish_profiles import PublishButton, PublishProfile

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr("publisher.asyncio.sleep", fast_sleep)

    profiles = [
        PublishProfile(
            id="channel_1",
            name="版本1",
            channel_id=-100101,
            filename_prefix="nodes_v1",
            buttons=((PublishButton("去1", "https://t.me/c1"),),),
        ),
        PublishProfile(
            id="channel_2",
            name="版本2",
            channel_id=-100102,
            filename_prefix="nodes_v2",
            buttons=((PublishButton("去2", "https://t.me/c2"),),),
        ),
        PublishProfile(
            id="channel_3",
            name="版本3",
            channel_id=-100103,
            filename_prefix="nodes_v3",
            buttons=((PublishButton("去3", "https://t.me/c3"),),),
        ),
    ]

    deliveries = {-100101: 0, -100102: 0, -100103: 0}
    fail_ch3 = {"enabled": True}

    class FlakyMultiBot:
        async def send_document(self, chat_id, document, caption, parse_mode, reply_markup=None):
            if chat_id == -100103 and fail_ch3["enabled"]:
                raise TelegramNetworkError(method=MagicMock(), message="Temporary outage")
            deliveries[chat_id] += 1
            return FakeSentMessage(message_id=500 + deliveries[chat_id] + abs(chat_id) % 10)

    fetcher = FakeFetcher({"https://multi.example.com/sub": make_vmess(ps="HK 01")})
    service = SubscriptionService(fetcher, custom_suffix=test_config.custom_suffix)
    publisher = ChannelPublisher(
        FlakyMultiBot(),
        temp_dir=test_config.temp_dir,
        profiles=profiles,
        max_send_retries=1,
    )
    pipeline = SubscriptionPipeline(test_config, storage, service, publisher)

    enq = await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="Src",
        message_id=301,
        message_link="https://t.me/src/301",
        urls=["https://multi.example.com/sub"],
    )
    t1 = await storage.claim_next_task()
    status1 = await pipeline.process_one_task(t1)
    assert status1 == "retry"
    assert deliveries == {-100101: 1, -100102: 1, -100103: 0}
    assert await storage.get_succeeded_profile_ids(enq.task_id) == {"channel_1", "channel_2"}

    # Recover channel_3 and retry task; channel_1 and channel_2 MUST NOT receive duplicates
    fail_ch3["enabled"] = False
    t2 = await storage.get_task(enq.task_id)
    assert t2 is not None
    status2 = await pipeline.process_one_task(t2)
    assert status2 == "succeeded"
    assert deliveries == {-100101: 1, -100102: 1, -100103: 1}
    assert await storage.get_succeeded_profile_ids(enq.task_id) == {
        "channel_1",
        "channel_2",
        "channel_3",
    }


async def test_single_profile_two_channels_partial_retry_and_callback_router(
    test_config: AppConfig, storage: Storage, monkeypatch
):
    from aiogram.exceptions import TelegramNetworkError
    from node_bot import build_callback_router
    from publish_profiles import PublishButton, PublishProfile, build_callback_registry

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr("publisher.asyncio.sleep", fast_sleep)

    profile = PublishProfile(
        id="channel_1",
        name="版本1",
        channel_ids=(-100801, -100802),
        filename_prefix="nodes_v1",
        buttons=(
            (
                PublishButton(
                    text="文本1",
                    button_type="text",
                    alert_text="这是弹窗提示1",
                    show_alert=True,
                    callback_data="pbtn:channel_1:0:0",
                ),
                PublishButton(
                    text="链接1",
                    url="https://example.com/1",
                    button_type="url",
                ),
            ),
        ),
    )

    deliveries = {-100801: 0, -100802: 0}
    fail_second = {"enabled": True}

    class FlakyTwoChBot:
        async def send_document(self, chat_id, document, caption, parse_mode, reply_markup=None):
            if chat_id == -100802 and fail_second["enabled"]:
                raise TelegramNetworkError(method=MagicMock(), message="Ch2 outage")
            deliveries[chat_id] += 1
            return FakeSentMessage(message_id=700 + abs(chat_id) % 10)

    fetcher = FakeFetcher({"https://two.example.com/sub": make_vmess(ps="HK 01")})
    service = SubscriptionService(fetcher, custom_suffix=test_config.custom_suffix)
    publisher = ChannelPublisher(
        FlakyTwoChBot(),
        temp_dir=test_config.temp_dir,
        profiles=[profile],
        max_send_retries=1,
    )
    pipeline = SubscriptionPipeline(test_config, storage, service, publisher)

    enq = await storage.enqueue_message_task(
        channel_id=-1001,
        channel_title="Src",
        message_id=401,
        message_link="https://t.me/src/401",
        urls=["https://two.example.com/sub"],
    )
    t1 = await storage.claim_next_task()
    assert await pipeline.process_one_task(t1) == "retry"
    assert deliveries == {-100801: 1, -100802: 0}
    assert await storage.get_succeeded_profile_ids(enq.task_id) == {"channel_1@-100801"}

    fail_second["enabled"] = False
    t2 = await storage.get_task(enq.task_id)
    assert await pipeline.process_one_task(t2) == "succeeded"
    assert deliveries == {-100801: 1, -100802: 1}
    assert await storage.get_succeeded_profile_ids(enq.task_id) == {
        "channel_1@-100801",
        "channel_1@-100802",
    }

    # Verify text-button callback router alerts properly
    registry = build_callback_registry([profile])
    router = build_callback_router(registry)
    cb_handler = router.callback_query.handlers[0].callback

    known_cb = MagicMock()
    known_cb.data = "pbtn:channel_1:0:0"
    known_cb.answer = AsyncMock()
    await cb_handler(known_cb)
    known_cb.answer.assert_awaited_once_with("这是弹窗提示1", show_alert=True)

    unknown_cb = MagicMock()
    unknown_cb.data = "pbtn:missing:0:0"
    unknown_cb.answer = AsyncMock()
    await cb_handler(unknown_cb)
    unknown_cb.answer.assert_awaited_once_with("按钮内容已更新或已失效。", show_alert=False)
