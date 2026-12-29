"""Tests for SubscriptionExtractor across Telethon/aiogram messages and edge cases."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from subscription_extractor import SubscriptionExtractor


class MessageEntityTextUrl:
    def __init__(self, offset: int, length: int, url: str) -> None:
        self.offset = offset
        self.length = length
        self.url = url


class MessageEntityUrl:
    def __init__(self, offset: int, length: int) -> None:
        self.offset = offset
        self.length = length


@dataclass
class FakeTelethonMessage:
    message: str
    entities: Optional[List[object]] = None


@dataclass
class FakeAiogramEntity:
    type: str
    offset: int
    length: int
    url: Optional[str] = None


@dataclass
class FakeAiogramMessage:
    text: Optional[str] = None
    entities: Optional[List[object]] = None
    caption: Optional[str] = None
    caption_entities: Optional[List[object]] = None


def test_plain_http_and_https_with_punctuation_cleanup():
    extractor = SubscriptionExtractor()
    msg = FakeTelethonMessage(
        message="今日更新：(https://sub1.example.com/api?token=abc), 以及 http://sub2.example.net/sub?id=1。"
    )
    assert extractor.extract_from_message(msg) == [
        "https://sub1.example.com/api?token=abc",
        "http://sub2.example.net/sub?id=1",
    ]


def test_hidden_text_url_entity():
    extractor = SubscriptionExtractor()
    text = "点击这里获取最新订阅链接"
    msg = FakeTelethonMessage(
        message=text,
        entities=[MessageEntityTextUrl(0, 4, "https://hidden.example.com/sub?k=V1aB")],
    )
    assert extractor.extract_from_message(msg) == ["https://hidden.example.com/sub?k=V1aB"]


def test_url_entity_with_emoji_utf16_offset():
    extractor = SubscriptionExtractor()
    prefix = "🔥🚀 订阅："
    url = "https://emoji.example.com/link?t=42"
    text = f"{prefix}{url} 结束"
    offset_u16 = len(prefix.encode("utf-16-le")) // 2
    length_u16 = len(url.encode("utf-16-le")) // 2
    msg = FakeTelethonMessage(
        message=text,
        entities=[MessageEntityUrl(offset_u16, length_u16)],
    )
    assert extractor.extract_from_message(msg) == [url]


def test_photo_and_video_caption_links():
    extractor = SubscriptionExtractor()
    # aiogram caption + hidden text_link entity
    aiogram_msg = FakeAiogramMessage(
        caption="图片说明：点击下载",
        caption_entities=[
            FakeAiogramEntity(
                type="text_link",
                offset=7,
                length=2,
                url="https://cap.example.com/sub?token=123",
            )
        ],
    )
    assert extractor.extract_from_message(aiogram_msg) == [
        "https://cap.example.com/sub?token=123"
    ]

    # Telethon media message stores caption in `.message`
    telethon_video_msg = FakeTelethonMessage(
        message="视频说明 https://video.example.com/s?x=9",
        entities=[MessageEntityTextUrl(0, 4, "https://video-hidden.example.com/sub")],
    )
    assert extractor.extract_from_message(telethon_video_msg) == [
        "https://video-hidden.example.com/sub",
        "https://video.example.com/s?x=9",
    ]


def test_multiple_links_and_deduplication():
    extractor = SubscriptionExtractor()
    msg = FakeTelethonMessage(
        message=(
            "1: https://SUB.EXAMPLE.COM/api?token=AbC\n"
            "2: https://sub.example.com/api?token=AbC\n"
            "3: https://sub.example.com/api?token=abc\n"  # path/query case-sensitive
            "4: https://other.example.org/list"
        ),
        entities=[MessageEntityTextUrl(0, 1, "https://sub.example.com/api?token=AbC")],
    )
    assert extractor.extract_from_message(msg) == [
        "https://sub.example.com/api?token=AbC",
        "https://sub.example.com/api?token=abc",
        "https://other.example.org/list",
    ]


def test_filters_telegram_invite_invalid_and_media_urls():
    extractor = SubscriptionExtractor()
    msg = FakeTelethonMessage(
        message=(
            "加群 https://t.me/+AbCdEfGhIjK "
            "频道 https://t.me/some_channel/123 "
            "电报 https://telegram.me/joinchat/xxxx "
            "图片 https://cdn.example.com/pic.png "
            "压缩包 https://cdn.example.com/file.zip "
            "非法 ftp://example.com/sub "
            "无域名 http://localhost/sub "
            "有效文字但无链接"
        )
    )
    assert extractor.extract_from_message(msg) == []


def test_domain_whitelist():
    extractor = SubscriptionExtractor(domain_whitelist=["exact.example.com", ".allowed.net"])
    msg = FakeTelethonMessage(
        message=(
            "https://exact.example.com/sub1 "
            "https://sub.allowed.net/sub2 "
            "https://allowed.net/sub3 "
            "https://blocked.example.com/sub4 "
            "https://evil-allowed.net/sub5"
        )
    )
    assert extractor.extract_from_message(msg) == [
        "https://exact.example.com/sub1",
        "https://sub.allowed.net/sub2",
        "https://allowed.net/sub3",
    ]
