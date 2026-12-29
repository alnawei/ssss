"""Tests for AppConfig loading, validation, and secret/URL redaction."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from config import AppConfig, ConfigError, parse_bool, parse_chat_id, parse_csv_list
from logging_utils import SecretRedactingFilter, mask_phone, redact_text, redact_url, setup_logging


def test_parse_helpers():
    assert parse_bool("true") is True
    assert parse_bool("0") is False
    assert parse_bool("", default=True) is True
    with pytest.raises(ConfigError):
        parse_bool("maybe")

    assert parse_csv_list("a.com, b.com ,, c.com") == ("a.com", "b.com", "c.com")
    assert parse_chat_id("-1001234567890") == -1001234567890
    assert parse_chat_id("@my_channel") == "@my_channel"
    with pytest.raises(ConfigError):
        parse_chat_id("not_valid_chat")


def test_from_env_and_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("BOT_TOKEN", "999999:SUPERSECRETTOKEN")
    monkeypatch.setenv("TELETHON_API_ID", "42")
    monkeypatch.setenv("TELETHON_API_HASH", "abcdef1234567890abcdef1234567890")
    monkeypatch.setenv("TELETHON_PHONE", "+8613800138000")
    monkeypatch.setenv("SOURCE_CHANNELS", "@ch1, https://t.me/ch2")
    monkeypatch.setenv("OUTPUT_CHANNEL_ID", "-100111222333")
    monkeypatch.setenv("CF_WORKER_URL", "https://proxy.example.workers.dev/")
    monkeypatch.setenv("CF_WORKER_SECRET", "top-secret-worker-key")
    monkeypatch.setenv("SUBSCRIPTION_DOMAIN_WHITELIST", "Sub.Example.com, .Provider.Net")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "db.sqlite"))

    cfg = AppConfig.from_env(load_dotenv_file=False)
    assert cfg.cf_worker_url == "https://proxy.example.workers.dev"
    assert cfg.source_channels == ("@ch1", "https://t.me/ch2")
    assert cfg.subscription_domain_whitelist == ("sub.example.com", ".provider.net")
    assert cfg.session_file_path() == Path("./data/telethon_listener.session")
    cfg.validate_for_auth()
    cfg.validate_for_runtime()


def test_validation_rejects_missing_required():
    cfg = AppConfig()
    with pytest.raises(ConfigError):
        cfg.validate_for_auth()
    with pytest.raises(ConfigError):
        cfg.validate_for_runtime()


def test_redaction_and_logging_filter(tmp_path: Path):
    assert redact_url("https://sub.example.com/api/v1/client/subscribe?token=secret123") == (
        "https://sub.example.com/<redacted>"
    )
    assert redact_url("https://t.me/public_channel/42") == "https://t.me/public_channel/42"
    assert mask_phone("+8613800138000") == "+86*******8000"

    secrets = ["my-super-secret-token", "hash1234567890", "+8613800138000"]
    sanitized = redact_text(
        "Bearer abcdefg bot123456:ABCDEFGHIJKLMN my-super-secret-token https://sub.example.com/sub?token=xyz999",
        secrets,
    )
    assert "abcdefg" not in sanitized
    assert "ABCDEFGHIJKLMN" not in sanitized
    assert "my-super-secret-token" not in sanitized
    assert "xyz999" not in sanitized

    log_file = tmp_path / "app.log"
    root = setup_logging("INFO", str(log_file), secrets=secrets)
    try:
        logging.getLogger("test_logger").info(
            "Testing leak guard: %s %s", "my-super-secret-token", "https://sub.example.com/sub?token=supersecret"
        )
    finally:
        for h in list(root.handlers):
            h.flush()
            h.close()
            root.removeHandler(h)

    content = log_file.read_text(encoding="utf-8")
    assert "my-super-secret-token" not in content
    assert "supersecret" not in content
    assert "<REDACTED>" in content

    flt = SecretRedactingFilter(secrets)
    rec = logging.LogRecord("x", logging.INFO, "", 1, "hash=%s", ("hash1234567890",), None)
    assert flt.filter(rec)
    assert "hash1234567890" not in rec.getMessage()
