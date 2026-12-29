"""Shared fixtures and mock helpers for automated regression tests."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from config import AppConfig
from node_parser import encode_urlsafe_b64_no_pad
from storage import Storage


def make_vmess(
    *,
    ps: str = "🇭🇰 HK-01",
    add: str = "hk.example.com",
    port: int = 443,
    user_id: str = "11111111-1111-1111-1111-111111111111",
    net: str = "ws",
    host: str = "hk.example.com",
    path: str = "/ws",
    tls: str = "tls",
    aid: str = "0",
    scy: str = "auto",
) -> str:
    payload = {
        "v": "2",
        "ps": ps,
        "add": add,
        "port": port,
        "id": user_id,
        "aid": aid,
        "scy": scy,
        "net": net,
        "type": "none",
        "host": host,
        "path": path,
        "tls": tls,
    }
    encoded = base64.b64encode(
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    return f"vmess://{encoded}"


def make_vless(
    *,
    user_id: str = "22222222-2222-2222-2222-222222222222",
    host: str = "jp.example.com",
    port: int = 443,
    query: str = "type=ws&security=tls&sni=jp.example.com",
    name: str = "JP-01 Tokyo",
) -> str:
    from urllib.parse import quote

    return f"vless://{user_id}@{host}:{port}?{query}#{quote(name, safe='')}"


def make_trojan(
    *,
    password: str = "trojan-pass",
    host: str = "sg.example.com",
    port: int = 443,
    query: str = "security=tls&sni=sg.example.com",
    name: str = "新加坡 01",
) -> str:
    from urllib.parse import quote

    return f"trojan://{password}@{host}:{port}?{query}#{quote(name, safe='')}"


def make_ss_sip002(
    *,
    method: str = "aes-256-gcm",
    password: str = "secret-ss",
    host: str = "us.example.com",
    port: int = 8388,
    name: str = "US-01 Los Angeles",
    plugin: str = "",
) -> str:
    from urllib.parse import quote

    userinfo = base64.urlsafe_b64encode(f"{method}:{password}".encode("utf-8")).decode("ascii").rstrip("=")
    q = f"/?plugin={quote(plugin, safe='')}" if plugin else ""
    return f"ss://{userinfo}@{host}:{port}{q}#{quote(name, safe='')}"


def make_ss_legacy(
    *,
    method: str = "aes-256-gcm",
    password: str = "secret-ss",
    host: str = "us.example.com",
    port: int = 8388,
    name: str = "US-01 Alt Name",
) -> str:
    from urllib.parse import quote

    body = base64.b64encode(f"{method}:{password}@{host}:{port}".encode("utf-8")).decode("ascii")
    return f"ss://{body}#{quote(name, safe='')}"


def make_ssr(
    *,
    host: str = "de.example.com",
    port: int = 8443,
    protocol: str = "auth_aes128_md5",
    method: str = "aes-256-cfb",
    obfs: str = "tls1.2_ticket_auth",
    password: str = "ssr-pass",
    obfsparam: str = "cdn.de.example.com",
    protoparam: str = "1234:abcd",
    remarks: str = "德国 法兰克福 01",
    group: str = "OriginalGroup",
) -> str:
    pwd_b64 = encode_urlsafe_b64_no_pad(password)
    params = (
        f"obfsparam={encode_urlsafe_b64_no_pad(obfsparam)}"
        f"&protoparam={encode_urlsafe_b64_no_pad(protoparam)}"
        f"&remarks={encode_urlsafe_b64_no_pad(remarks)}"
        f"&group={encode_urlsafe_b64_no_pad(group)}"
    )
    decoded = f"{host}:{port}:{protocol}:{method}:{obfs}:{pwd_b64}/?{params}"
    return f"ssr://{encode_urlsafe_b64_no_pad(decoded)}"


@pytest.fixture
def test_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        bot_token="123456:TEST_BOT_TOKEN_SECRET",
        telethon_api_id=1234567,
        telethon_api_hash="0123456789abcdef0123456789abcdef",
        telethon_phone="+8613800138000",
        telethon_session_path=str(tmp_path / "sessions" / "listener"),
        source_channels=("@source_a", "@source_b"),
        output_channel_id=-100999888777,
        cf_worker_url="https://worker.example.workers.dev",
        cf_worker_secret="worker-secret-token-xyz",
        custom_suffix="| 线路定制：@test",
        max_concurrent_jobs=2,
        max_retries=2,
        request_timeout=5,
        max_subscription_size=1024 * 1024,
        worker_max_response_size=1024 * 1024,
        retry_base_delay=2,
        retry_max_delay=10,
        database_path=str(tmp_path / "data" / "test.db"),
        temp_dir=str(tmp_path / "tmp"),
        log_file=str(tmp_path / "logs" / "test.log"),
    )


@pytest.fixture
async def storage(tmp_path: Path) -> Storage:
    db = Storage(str(tmp_path / "test_subscriptions.db"))
    await db.init()
    try:
        yield db
    finally:
        await db.close()


class FakeFetcher:
    def __init__(self, responses: Dict[str, object]) -> None:
        self.responses = responses
        self.calls: List[str] = []

    async def fetch_subscription(self, target_url: str) -> str:
        self.calls.append(target_url)
        outcome = self.responses[target_url]
        if isinstance(outcome, Exception):
            raise outcome
        return str(outcome)


@dataclass
class FakeSentMessage:
    message_id: int


def utc_ts(year: int = 2026, month: int = 12, day: int = 29, hour: int = 1, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, 0, tzinfo=timezone.utc)
