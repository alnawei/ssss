"""Tests for ChannelPublisher caption formatting, HTML escaping, temp file isolation, FloodWait, and retries."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from aiogram.exceptions import (
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)

from publisher import (
    ChannelPublisher,
    EmptySubscriptionError,
    PublishPermanentError,
    PublishRetryableError,
    TELEGRAM_CAPTION_LIMIT,
    build_channel_caption,
    build_manual_preview_caption,
)
from storage import SubscriptionTask
from subscription_service import SubscriptionProcessResult
from tests.conftest import FakeSentMessage, utc_ts


def _make_task(task_id: int = 1, message_id: int = 42, title: str = "Source <A&B>") -> SubscriptionTask:
    return SubscriptionTask(
        id=task_id,
        channel_id=-100123456,
        channel_title=title,
        message_id=message_id,
        message_link="https://t.me/source_ab/42",
        urls=("https://secret.example.com/sub?token=NEVER_SHOW_THIS",),
        raw_url_count=1,
        success_url_count=1,
        failed_url_count=0,
        raw_node_count=0,
        duplicate_node_count=0,
        node_count=0,
        protocol_counts={},
        status="processing",
        retry_count=0,
        max_retries=3,
        next_retry_at=None,
        published_message_id=None,
        created_at="2026-12-29T01:00:00+00:00",
        started_at="2026-12-29T01:00:01+00:00",
        completed_at=None,
        updated_at="2026-12-29T01:00:01+00:00",
        error_reason=None,
    )


def _make_result(count: int = 2) -> SubscriptionProcessResult:
    nodes = [f"vless://u{i}@example.com:443#node<{i}>&ok" for i in range(count)]
    return SubscriptionProcessResult(
        total_urls=2,
        success_urls=1,
        failed_urls=1,
        raw_node_count=count + 1,
        duplicate_node_count=1,
        final_node_count=count,
        protocol_counts={"vmess": 0, "vless": count, "ss": 0, "ssr": 0, "trojan": 0},
        renamed_nodes=nodes,
        node_records=[(f"fp-{i}", "vless", "日本") for i in range(count)],
    )


def test_channel_caption_escapes_html_and_respects_limit():
    result = _make_result(3)
    caption = build_channel_caption(
        channel_title="<b>Hack & Test</b> " * 60,
        message_link="https://t.me/source_ab/42",
        result=result,
        processed_at=utc_ts(),
    )
    assert len(caption) <= TELEGRAM_CAPTION_LIMIT
    assert "「自动订阅更新」" in caption
    assert "&lt;b&gt;Hack &amp; Test&lt;/b&gt;" in caption
    assert "NEVER_SHOW_THIS" not in caption
    assert "原始订阅链接数：2" in caption
    assert "下载成功数：1" in caption
    assert "下载失败数：1" in caption
    assert "原始节点数量：4" in caption
    assert "重复节点数量：1" in caption
    assert "最终节点数量：3" in caption
    assert "VLESS 数量：3" in caption


def test_manual_preview_caption_escapes_html_and_caps_at_1024():
    result = _make_result(10)
    result.renamed_nodes = [f"vless://{'x' * 220}@example.com:443#A<B>&C" for _ in range(10)]
    caption = build_manual_preview_caption(result, max_preview=5)
    assert len(caption) <= TELEGRAM_CAPTION_LIMIT
    assert "A&lt;B&gt;&amp;C" in caption


async def test_refuses_to_publish_empty_subscription(tmp_path: Path):
    bot = MagicMock()
    publisher = ChannelPublisher(bot, -100999, str(tmp_path / "tmp"))
    with pytest.raises(EmptySubscriptionError):
        await publisher.publish_result(_make_task(), _make_result(0))
    bot.send_document.assert_not_called()


async def test_concurrent_publish_isolates_and_cleans_temp_files(tmp_path: Path):
    seen_paths = []
    seen_contents = {}

    class FakeBot:
        async def send_document(self, chat_id, document, caption, parse_mode):
            path = Path(document.path)
            seen_paths.append(path)
            msg_id = len(seen_paths) + 100
            # Read while both concurrent publishes are alive
            await asyncio.sleep(0.05)
            seen_contents[document.filename] = path.read_text(encoding="utf-8")
            assert parse_mode == "HTML"
            assert len(caption) <= TELEGRAM_CAPTION_LIMIT
            return FakeSentMessage(message_id=msg_id)

    tmp_dir = tmp_path / "tmp"
    publisher = ChannelPublisher(FakeBot(), -100999, str(tmp_dir))
    t1 = _make_task(task_id=1, message_id=10, title="Ch1")
    t2 = _make_task(task_id=2, message_id=20, title="Ch2")
    r1 = _make_result(1)
    r2 = _make_result(2)

    msg_ids = await asyncio.gather(
        publisher.publish_result(t1, r1),
        publisher.publish_result(t2, r2),
    )
    assert len(set(msg_ids)) == 2
    assert len(set(seen_paths)) == 2
    assert len(seen_contents["nodes_Ch1_10.txt"].splitlines()) == 1
    assert len(seen_contents["nodes_Ch2_20.txt"].splitlines()) == 2
    # All temp files cleaned up
    assert list(tmp_dir.iterdir()) == []


async def test_floodwait_and_network_retry_and_permanent_error(tmp_path: Path, monkeypatch):
    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr("publisher.asyncio.sleep", fast_sleep)

    attempts = {"count": 0}

    class FloodThenOkBot:
        async def send_document(self, **_kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=1)
            if attempts["count"] == 2:
                raise TelegramNetworkError(method=MagicMock(), message="Net glitch")
            return FakeSentMessage(message_id=777)

    pub = ChannelPublisher(FloodThenOkBot(), -100999, str(tmp_path / "tmp"), max_send_retries=3)
    msg_id = await pub.publish_result(_make_task(), _make_result(1))
    assert msg_id == 777
    assert attempts["count"] == 3

    class AlwaysNetFailBot:
        async def send_document(self, **_kwargs):
            raise TelegramNetworkError(method=MagicMock(), message="Down")

    pub_fail = ChannelPublisher(AlwaysNetFailBot(), -100999, str(tmp_path / "tmp"), max_send_retries=2)
    with pytest.raises(PublishRetryableError):
        await pub_fail.publish_result(_make_task(), _make_result(1))

    class ForbiddenBot:
        async def send_document(self, **_kwargs):
            raise TelegramForbiddenError(method=MagicMock(), message="Bot kicked")

    pub_perm = ChannelPublisher(ForbiddenBot(), -100999, str(tmp_path / "tmp"), max_send_retries=3)
    with pytest.raises(PublishPermanentError):
        await pub_perm.publish_result(_make_task(), _make_result(1))


async def test_publish_to_three_profiles_same_txt_distinct_meta_and_buttons(tmp_path: Path):
    from publish_profiles import PublishButton, PublishProfile

    profiles = [
        PublishProfile(
            id="channel_1",
            name="版本1",
            channel_id=-100101,
            filename_prefix="nodes_v1",
            caption_title="标题一",
            caption_footer="底部文案一",
            buttons=((PublishButton("按钮1", "https://t.me/ch_one"),),),
        ),
        PublishProfile(
            id="channel_2",
            name="版本2",
            channel_id=-100102,
            filename_prefix="nodes_v2",
            caption_title="标题二",
            caption_footer="底部文案二",
            buttons=((PublishButton("按钮2A", "https://t.me/ch_two"), PublishButton("按钮2B", "https://example.com/2")),),
        ),
        PublishProfile(
            id="channel_3",
            name="版本3",
            channel_id=-100103,
            filename_prefix="nodes_v3",
            caption_title="标题三",
            caption_footer="底部文案三",
            buttons=((PublishButton("按钮3", "https://example.com/3"),),),
        ),
    ]

    sent_records = []

    class RecordingBot:
        async def send_document(self, chat_id, document, caption, parse_mode, reply_markup=None):
            sent_records.append(
                {
                    "chat_id": chat_id,
                    "filename": document.filename,
                    "content": Path(document.path).read_text(encoding="utf-8"),
                    "caption": caption,
                    "parse_mode": parse_mode,
                    "reply_markup": reply_markup,
                }
            )
            return FakeSentMessage(message_id=len(sent_records) + 200)

    tmp_dir = tmp_path / "multi_tmp"
    pub = ChannelPublisher(RecordingBot(), temp_dir=str(tmp_dir), profiles=profiles)
    outcome = await pub.publish_to_profiles(_make_task(title="Src"), _make_result(3))

    assert outcome.all_succeeded is True
    assert len(outcome.results) == 3
    assert [r["chat_id"] for r in sent_records] == [-100101, -100102, -100103]
    assert [r["filename"] for r in sent_records] == [
        "nodes_v1_Src_42.txt",
        "nodes_v2_Src_42.txt",
        "nodes_v3_Src_42.txt",
    ]
    # Identical TXT payload across all 3 versions
    assert len({r["content"] for r in sent_records}) == 1
    assert "标题一" in sent_records[0]["caption"] and "底部文案一" in sent_records[0]["caption"]
    assert "标题二" in sent_records[1]["caption"] and "底部文案二" in sent_records[1]["caption"]
    assert "标题三" in sent_records[2]["caption"] and "底部文案三" in sent_records[2]["caption"]
    assert sent_records[0]["reply_markup"].inline_keyboard[0][0].text == "按钮1"
    assert len(sent_records[1]["reply_markup"].inline_keyboard[0]) == 2
    assert sent_records[2]["reply_markup"].inline_keyboard[0][0].url == "https://example.com/3"
    assert list(tmp_dir.iterdir()) == []


async def test_single_profile_two_channels_and_six_buttons(tmp_path: Path):
    from publish_profiles import PublishButton, PublishProfile

    profile = PublishProfile(
        id="channel_1",
        name="版本1",
        channel_ids=(-100501, -100502),
        filename_prefix="nodes_v1",
        caption_title="版本1标题",
        buttons=(
            (
                PublishButton(text="文本1", button_type="text", alert_text="提示1", callback_data="pbtn:channel_1:0:0"),
                PublishButton(text="文本2", button_type="text", alert_text="提示2", callback_data="pbtn:channel_1:0:1"),
            ),
            (
                PublishButton(text="文本3", button_type="text", alert_text="提示3", callback_data="pbtn:channel_1:1:0"),
                PublishButton(text="文本4", button_type="text", alert_text="提示4", callback_data="pbtn:channel_1:1:1"),
            ),
            (
                PublishButton(text="链接1", url="https://t.me/link_1", button_type="url"),
                PublishButton(text="链接2", url="https://example.com/link_2", button_type="url"),
            ),
        ),
    )

    sent = []

    class RecordingBot:
        async def send_document(self, chat_id, document, caption, parse_mode, reply_markup=None):
            sent.append(
                (
                    chat_id,
                    document.filename,
                    Path(document.path).read_text(encoding="utf-8"),
                    caption,
                    reply_markup,
                )
            )
            return FakeSentMessage(message_id=len(sent) + 300)

    tmp_dir = tmp_path / "two_ch_tmp"
    pub = ChannelPublisher(RecordingBot(), temp_dir=str(tmp_dir), profiles=[profile])
    outcome = await pub.publish_to_profiles(_make_task(title="Src"), _make_result(2))

    assert outcome.all_succeeded is True
    assert [r.profile_id for r in outcome.results] == [
        "channel_1@-100501",
        "channel_1@-100502",
    ]
    assert [item[0] for item in sent] == [-100501, -100502]
    assert sent[0][2] == sent[1][2]
    kb = sent[0][4].inline_keyboard
    assert [len(row) for row in kb] == [2, 2, 2]
    assert all(b.callback_data and b.callback_data.startswith("pbtn:") for row in kb[:2] for b in row)
    assert all(b.url for b in kb[2])
    assert list(tmp_dir.iterdir()) == []
