"""Tests for Telethon-free WebChannelMonitor (https://t.me/s/<username> preview polling)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Dict, List

import pytest

from channel_monitor import ChannelConfigError
from config import AppConfig
from pipeline import SubscriptionPipeline
from publisher import ChannelPublisher
from storage import Storage
from subscription_extractor import SubscriptionExtractor
from subscription_service import SubscriptionService
from tests.conftest import FakeFetcher, FakeSentMessage, make_vless, make_vmess
from web_channel_monitor import (
    WebChannelMonitor,
    WebFetchError,
    WebFetchResponse,
    parse_channel_preview_html,
    parse_web_channel_username,
    web_channel_id,
)


def _wrap_preview_html(
    username: str,
    title: str,
    messages_html: str,
    *,
    has_next: bool = False,
) -> str:
    next_link = (
        f'<link rel="next" href="/s/{username}?after=100">' if has_next else ""
    )
    return f"""<!DOCTYPE html>
<html>
<head>
  <meta property="og:title" content="{title}">
  {next_link}
</head>
<body>
  <div class="tgme_channel_info_header_title"><span dir="auto">{title}</span></div>
  <div class="tgme_channel_history">
    {messages_html}
  </div>
</body>
</html>"""


def _msg_html(
    username: str,
    msg_id: int,
    text_html: str,
    *,
    reply_html: str = "",
    buttons_html: str = "",
    dt_iso: str = "2026-12-29T01:00:00+00:00",
) -> str:
    return f"""
<div class="tgme_widget_message_wrap js-widget_message_wrap">
  <div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="{username}/{msg_id}">
    <div class="tgme_widget_message_user"><a href="https://author.example.com/ignored">A</a></div>
    <div class="tgme_widget_message_bubble">
      {reply_html}
      <div class="tgme_widget_message_text js-message_text" dir="auto">{text_html}</div>
      {buttons_html}
      <div class="tgme_widget_message_footer">
        <a class="tgme_widget_message_date" href="https://t.me/{username}/{msg_id}">
          <time datetime="{dt_iso}">01:00</time>
        </a>
      </div>
    </div>
  </div>
</div>"""


def test_parse_web_channel_username_and_id():
    assert parse_web_channel_username("@sub_channel") == "sub_channel"
    assert parse_web_channel_username("sub_channel") == "sub_channel"
    assert parse_web_channel_username("https://t.me/sub_channel") == "sub_channel"
    assert parse_web_channel_username("https://t.me/s/sub_channel") == "sub_channel"
    assert parse_web_channel_username("t.me/sub_channel") == "sub_channel"
    assert parse_web_channel_username("https://telegram.me/sub_channel") == "sub_channel"

    # Reject unsupported inputs for web preview mode
    for bad in ("-1001234567890", "1234567890", "https://t.me/c/123456/7", "https://t.me/+secret", "https://t.me/joinchat/abc"):
        with pytest.raises(ChannelConfigError):
            parse_web_channel_username(bad)

    # Deterministic negative IDs isolated from Telethon -100... space
    id1 = web_channel_id("Sub_Channel")
    id2 = web_channel_id("sub_channel")
    assert id1 == id2
    assert -10_000_000_000_000 < id1 <= -9_000_000_000_000


def test_parse_channel_preview_html_extracts_text_hidden_links_buttons_and_skips_replies():
    m1 = _msg_html(
        "demo_ch",
        10,
        '节点更新<br/>直连: https://plain.example.com/sub?t=1<br/><a href="https://hidden.example.com/api?k=AbC">点击导入</a>',
        reply_html='<a class="tgme_widget_message_reply" href="https://t.me/demo_ch/5"><div class="tgme_widget_message_text">旧回复 https://replied-old.example.com/sub</div></a>',
        buttons_html='<div class="tgme_widget_message_inline_row"><a class="tgme_widget_message_inline_button url_button" href="https://btn.example.com/feed">订阅按钮</a></div>',
        dt_iso="2026-12-29T02:15:30+00:00",
    )
    m2 = _msg_html(
        "demo_ch",
        11,
        "图片说明文字 https://media-caption.example.com/s?x=9",
    )
    # Wrong channel data-post should be ignored
    foreign = _msg_html("other_ch", 99, "https://foreign.example.com/sub")

    page = parse_channel_preview_html(
        _wrap_preview_html("demo_ch", "Demo Channel 标题", m2 + foreign + m1, has_next=True),
        "demo_ch",
    )
    assert page.is_valid_preview is True
    assert page.title == "Demo Channel 标题"
    assert page.has_next_link is True
    assert [m.message_id for m in page.messages] == [10, 11]

    extractor = SubscriptionExtractor()
    urls_10 = extractor.extract_from_text_and_entities(page.messages[0].text, page.messages[0].link_entities)
    assert urls_10 == [
        "https://hidden.example.com/api?k=AbC",
        "https://btn.example.com/feed",
        "https://plain.example.com/sub?t=1",
    ]
    assert "https://replied-old.example.com/sub" not in urls_10
    assert "https://author.example.com/ignored" not in urls_10
    assert page.messages[0].date is not None
    assert page.messages[0].date.hour == 2

    urls_11 = extractor.extract_from_text_and_entities(page.messages[1].text, page.messages[1].link_entities)
    assert urls_11 == ["https://media-caption.example.com/s?x=9"]


async def test_web_monitor_rejects_redirected_or_missing_channel(test_config: AppConfig, storage: Storage):
    cfg = AppConfig(**{**test_config.__dict__, "monitor_mode": "web", "source_channels": ("@missing_ch",)})

    async def fake_fetch(url: str) -> WebFetchResponse:
        return WebFetchResponse(
            url=url,
            final_url="https://telegram.org/",
            status=200,
            html="<html><body>Telegram</body></html>",
        )

    monitor = WebChannelMonitor(cfg, storage, SubscriptionExtractor(), fetch_html=fake_fetch)
    with pytest.raises(ChannelConfigError):
        await monitor.start()


async def test_web_monitor_baseline_backfill_and_paginated_compensation(
    test_config: AppConfig, storage: Storage
):
    cfg = AppConfig(
        **{
            **test_config.__dict__,
            "monitor_mode": "web",
            "source_channels": ("@demo_ch",),
            "web_poll_interval": 3600,
            "initial_backfill_enabled": False,
        }
    )
    pages: Dict[str, WebFetchResponse] = {
        "https://t.me/s/demo_ch": WebFetchResponse(
            url="https://t.me/s/demo_ch",
            final_url="https://t.me/s/demo_ch",
            status=200,
            html=_wrap_preview_html(
                "demo_ch",
                "Demo CH",
                _msg_html("demo_ch", 10, "old https://old.example.com/10")
                + _msg_html("demo_ch", 11, "old https://old.example.com/11"),
            ),
        ),
        "https://t.me/s/demo_ch?after=11": WebFetchResponse(
            url="https://t.me/s/demo_ch?after=11",
            final_url="https://t.me/s/demo_ch?after=11",
            status=200,
            html=_wrap_preview_html(
                "demo_ch",
                "Demo CH",
                _msg_html("demo_ch", 12, "new https://new.example.com/12")
                + _msg_html("demo_ch", 13, "纯文字没有链接"),
                has_next=True,
            ),
        ),
        "https://t.me/s/demo_ch?after=13": WebFetchResponse(
            url="https://t.me/s/demo_ch?after=13",
            final_url="https://t.me/s/demo_ch?after=13",
            status=200,
            html=_wrap_preview_html(
                "demo_ch",
                "Demo CH",
                _msg_html("demo_ch", 14, '<a href="https://new.example.com/14">隐链订阅</a>'),
                has_next=False,
            ),
        ),
    }
    notified: List[int] = []

    async def fake_fetch(url: str) -> WebFetchResponse:
        return pages[url]

    monitor = WebChannelMonitor(
        cfg,
        storage,
        SubscriptionExtractor(),
        on_task_enqueued=lambda: notified.append(1),
        fetch_html=fake_fetch,
    )
    await monitor.start()
    try:
        cid = web_channel_id("demo_ch")
        # First launch sets baseline to 11 without enqueuing old posts
        assert await storage.get_channel_cursor(cid) == 11
        assert await storage.list_tasks() == []

        # Poll fetches page 1 (12, 13) and follows has_next to page 2 (14)
        count = await monitor.poll_all_channels(source_type="realtime")
        assert count == 2
        assert len(notified) == 2
        assert await storage.get_channel_cursor(cid) == 14

        tasks = await storage.list_tasks()
        assert [t.message_id for t in tasks] == [12, 14]
        assert tasks[0].urls == ("https://new.example.com/12",)
        assert tasks[1].urls == ("https://new.example.com/14",)

        # Re-polling the same pages stays idempotent
        pages["https://t.me/s/demo_ch?after=14"] = WebFetchResponse(
            url="https://t.me/s/demo_ch?after=14",
            final_url="https://t.me/s/demo_ch?after=14",
            status=200,
            html=_wrap_preview_html("demo_ch", "Demo CH", ""),
        )
        assert await monitor.poll_all_channels() == 0
    finally:
        await monitor.stop()


async def test_web_monitor_initial_backfill_and_429_resilience(
    test_config: AppConfig, storage: Storage
):
    cfg = AppConfig(
        **{
            **test_config.__dict__,
            "monitor_mode": "web",
            "source_channels": ("@bf_ch",),
            "web_poll_interval": 3600,
            "initial_backfill_enabled": True,
            "initial_backfill_limit": 2,
        }
    )
    calls = {"n": 0}

    async def fake_fetch(url: str) -> WebFetchResponse:
        calls["n"] += 1
        if "?after=" in url and calls["n"] == 3:
            raise WebFetchError("rate limited", status_code=429, retry_after=1, retryable=True)
        if "?after=" in url:
            return WebFetchResponse(
                url=url,
                final_url=url,
                status=200,
                html=_wrap_preview_html(
                    "bf_ch",
                    "BF CH",
                    _msg_html("bf_ch", 23, "https://bf.example.com/23"),
                ),
            )
        return WebFetchResponse(
            url=url,
            final_url=url,
            status=200,
            html=_wrap_preview_html(
                "bf_ch",
                "BF CH",
                _msg_html("bf_ch", 20, "https://bf.example.com/20")
                + _msg_html("bf_ch", 21, "https://bf.example.com/21")
                + _msg_html("bf_ch", 22, "https://bf.example.com/22"),
            ),
        )

    monitor = WebChannelMonitor(cfg, storage, SubscriptionExtractor(), fetch_html=fake_fetch)
    await monitor.start()
    try:
        tasks = await storage.list_tasks()
        assert [t.message_id for t in tasks] == [21, 22]
        assert await storage.get_channel_cursor(web_channel_id("bf_ch")) == 22

        # Trigger 429; poll_all_channels handles it gracefully without crashing
        assert await monitor.poll_all_channels() == 0
        # Next poll succeeds
        assert await monitor.poll_all_channels() == 1
        assert [t.message_id for t in await storage.list_tasks()] == [21, 22, 23]
    finally:
        await monitor.stop()


async def test_web_monitor_end_to_end_with_pipeline(test_config: AppConfig, storage: Storage):
    cfg = AppConfig(
        **{
            **test_config.__dict__,
            "monitor_mode": "web",
            "source_channels": ("@e2e_ch",),
            "web_poll_interval": 3600,
            "initial_backfill_enabled": True,
            "initial_backfill_limit": 1,
        }
    )

    async def fake_fetch(url: str) -> WebFetchResponse:
        return WebFetchResponse(
            url=url,
            final_url=url,
            status=200,
            html=_wrap_preview_html(
                "e2e_ch",
                "E2E Channel",
                _msg_html("e2e_ch", 50, f"更新：{make_vmess_url_note()}"),
            ),
        )

    def make_vmess_url_note() -> str:
        return '<a href="https://sub.example.com/e2e?token=xyz">订阅链接</a>'

    fetcher = FakeFetcher(
        {"https://sub.example.com/e2e?token=xyz": make_vmess(ps="HK 01") + "\n" + make_vless(name="JP 01")}
    )
    published = []

    class FakeBot:
        async def send_document(self, chat_id, document, caption, parse_mode):
            published.append((chat_id, Path(document.path).read_text(encoding="utf-8"), caption))
            return FakeSentMessage(message_id=321)

    service = SubscriptionService(fetcher, custom_suffix=cfg.custom_suffix)
    publisher = ChannelPublisher(FakeBot(), cfg.output_channel_id, cfg.temp_dir)
    pipeline = SubscriptionPipeline(cfg, storage, service, publisher, poll_interval=0.05)
    monitor = WebChannelMonitor(
        cfg,
        storage,
        SubscriptionExtractor(),
        on_task_enqueued=pipeline.notify_new_task,
        fetch_html=fake_fetch,
    )

    await pipeline.start()
    await monitor.start()
    try:
        for _ in range(40):
            stats = await storage.get_stats()
            if stats["tasks_by_status"].get("succeeded", 0) == 1:
                break
            await asyncio.sleep(0.05)
        assert len(published) == 1
        assert published[0][0] == cfg.output_channel_id
        assert len(published[0][1].splitlines()) == 2
        assert "✅ 节点预览：（可直接点击复制单个节点导入）" in published[0][2]
        assert "<code>" in published[0][2]
        assert "(共 2 条节点，完整内容请查看本文档 👆)" in published[0][2]
        assert "E2E Channel" not in published[0][2]
        assert "https://t.me/e2e_ch/50" not in published[0][2]
        assert "token=xyz" not in published[0][2]
    finally:
        await monitor.stop()
        await pipeline.stop()
