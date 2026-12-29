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


def test_real_world_nodebuf_message_extracts_only_v2ray():
    extractor = SubscriptionExtractor()
    msg = FakeTelethonMessage(
        message="""📡 免费节点更新 · 30 个
2026-12-28 20:00

🔴 24 小时免费节点直播（YouTube）
https://tt.vg/live

Clash / Mihomo：
https://nodebuf.com/node-sub/5d970608a88fe94b63ffee4d65fe9bd887ea82b444d206af79a1c854496a4fb4/mihomo

sing-box：
https://nodebuf.com/node-sub/5d970608a88fe94b63ffee4d65fe9bd887ea82b444d206af79a1c854496a4fb4/singbox

V2Ray：
https://nodebuf.com/node-sub/5d970608a88fe94b63ffee4d65fe9bd887ea82b444d206af79a1c854496a4fb4/v2ray

订阅有效至 2026/12/29 20:00。"""
    )
    assert extractor.extract_from_message(msg) == [
        "https://nodebuf.com/node-sub/5d970608a88fe94b63ffee4d65fe9bd887ea82b444d206af79a1c854496a4fb4/v2ray"
    ]


def test_multiple_distinct_hash_groups_each_keep_v2ray():
    extractor = SubscriptionExtractor()
    h1 = "5d970608a88fe94b63ffee4d65fe9bd887ea82b444d206af79a1c854496a4fb4"
    h2 = "3add1f76c10d2fe76bc8f060fceea9736fc71f44b4cdd1e2b2dab9544cc8e9b1"
    msg = FakeTelethonMessage(
        message=(
            f"https://nodebuf.com/node-sub/{h1}/mihomo\n"
            f"https://nodebuf.com/node-sub/{h1}/singbox\n"
            f"https://nodebuf.com/node-sub/{h1}/v2ray\n"
            f"https://nodebuf.com/node-sub/{h2}/mihomo\n"
            f"https://nodebuf.com/node-sub/{h2}/singbox\n"
            f"https://nodebuf.com/node-sub/{h2}/v2ray\n"
        )
    )
    assert extractor.extract_from_message(msg) == [
        f"https://nodebuf.com/node-sub/{h1}/v2ray",
        f"https://nodebuf.com/node-sub/{h2}/v2ray",
    ]


def test_compatible_format_variants_prefer_v2ray_and_keep_standalone_urls():
    extractor = SubscriptionExtractor()
    msg = FakeTelethonMessage(
        message=(
            "https://prov.example.com/sub/abc/shadowrocket\n"
            "https://prov.example.com/sub/abc/base64\n"
            "https://prov.example.com/sub/abc/v2ray\n"
            "https://api.example.net/feed?token=xyz&target=clash\n"
            "https://api.example.net/feed?token=xyz&target=singbox\n"
            "https://api.example.net/feed?token=xyz&target=shadowrocket\n"
            "https://api.example.net/feed?token=xyz&target=v2ray\n"
            "https://simple.example.org/sub?token=standalone\n"
        )
    )
    assert extractor.extract_from_message(msg) == [
        "https://prov.example.com/sub/abc/v2ray",
        "https://api.example.net/feed?token=xyz&target=v2ray",
        "https://simple.example.org/sub?token=standalone",
    ]


def test_filters_config_extensions_promo_hosts_blacklist_and_exclude_patterns():
    extractor = SubscriptionExtractor(
        domain_blacklist=["promo.example.com", ".ads.net"],
        url_exclude_patterns=[r"/live$", r"[?&]skip=1"],
    )
    msg = FakeTelethonMessage(
        message=(
            "https://youtube.com/watch?v=123\n"
            "https://youtu.be/abc\n"
            "https://tt.vg/live\n"
            "https://cdn.example.com/config.yaml\n"
            "https://cdn.example.com/rules.yml\n"
            "https://cdn.example.com/profile.conf\n"
            "https://cdn.example.com/geo.srs\n"
            "https://promo.example.com/sub\n"
            "https://sub.ads.net/feed\n"
            "https://ok.example.com/stream/live\n"
            "https://ok.example.com/sub?skip=1\n"
            "https://ok.example.com/sub?token=keepme\n"
        )
    )
    assert extractor.extract_from_message(msg) == [
        "https://ok.example.com/sub?token=keepme"
    ]
