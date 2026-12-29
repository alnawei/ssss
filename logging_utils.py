"""Logging configuration and secret/URL redaction helpers."""

from __future__ import annotations

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable, List, Optional, Sequence
from urllib.parse import urlsplit

_BEARER_RE = re.compile(r"(Bearer\s+)[^\s,;\"']+", re.IGNORECASE)
_BOT_TOKEN_RE = re.compile(r"\bbot\d+:[A-Za-z0-9_-]{10,}\b")
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:token|secret|key|auth|sig|signature|password|pass|access_token)=)[^&#\s\"']+",
    re.IGNORECASE,
)
_FULL_URL_RE = re.compile(r"https?://[^\s<>\"'\]）)》」』】]+", re.IGNORECASE)
_SAFE_TG_HOSTS = {"t.me", "telegram.me", "telegram.dog", "telegram.org"}


def redact_url(url: str) -> str:
    """Redact credentials, paths, query strings, and fragments from a URL."""
    if not url:
        return ""
    raw = str(url).strip()
    try:
        parsed = urlsplit(raw)
        if not parsed.scheme or not parsed.hostname:
            return "<redacted-url>"
        host = parsed.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port else ""
        # Keep public Telegram message links intact because they contain no secret tokens.
        if host in _SAFE_TG_HOSTS and not parsed.query and not parsed.username:
            return f"{parsed.scheme.lower()}://{host}{port}{parsed.path}"
        if parsed.path and parsed.path != "/":
            return f"{parsed.scheme.lower()}://{host}{port}/<redacted>"
        return f"{parsed.scheme.lower()}://{host}{port}"
    except Exception:
        return "<redacted-url>"


def mask_phone(phone: str) -> str:
    """Mask a phone number leaving only prefix and last 4 digits."""
    digits = str(phone or "").strip()
    if len(digits) <= 4:
        return "****"
    prefix_len = 3 if digits.startswith("+") and len(digits) >= 8 else 2
    if len(digits) <= prefix_len + 4:
        return "*" * (len(digits) - 4) + digits[-4:]
    return f"{digits[:prefix_len]}{'*' * (len(digits) - prefix_len - 4)}{digits[-4:]}"


def redact_text(text: str, secrets: Sequence[str] = ()) -> str:
    """Replace known secrets, tokens, bearer headers, and sensitive URLs in text."""
    result = str(text)
    for secret in sorted((s for s in secrets if s and len(s) >= 4), key=len, reverse=True):
        if secret in result:
            result = result.replace(secret, "<REDACTED>")
    result = _BEARER_RE.sub(r"\1<REDACTED>", result)
    result = _BOT_TOKEN_RE.sub("bot<REDACTED>", result)
    result = _QUERY_SECRET_RE.sub(r"\1<REDACTED>", result)

    def _replace_url(match: re.Match[str]) -> str:
        raw_url = match.group(0)
        try:
            parsed = urlsplit(raw_url)
            host = (parsed.hostname or "").lower()
            if host in _SAFE_TG_HOSTS and not parsed.query and not parsed.username:
                return raw_url
        except Exception:
            pass
        if parsed_has_sensitive_parts(raw_url):
            return redact_url(raw_url)
        return raw_url

    return _FULL_URL_RE.sub(_replace_url, result)


def parsed_has_sensitive_parts(url: str) -> bool:
    """Return True if a URL carries userinfo, query, fragment, or a non-root path."""
    try:
        parsed = urlsplit(url)
        return bool(
            parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or (parsed.path and parsed.path != "/")
        )
    except Exception:
        return True


class SecretRedactingFilter(logging.Filter):
    """Logging filter that strips secrets and sensitive URL parts from records."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets: List[str] = []
        self.update_secrets(secrets)

    def update_secrets(self, secrets: Iterable[str]) -> None:
        unique = {s.strip() for s in secrets if s and len(s.strip()) >= 4}
        self._secrets = sorted(unique, key=len, reverse=True)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            formatted = record.getMessage()
            redacted = redact_text(formatted, self._secrets)
            if redacted != formatted:
                record.msg = redacted
                record.args = ()
            if record.exc_info and record.exc_info[1] is not None:
                exc_text = str(record.exc_info[1])
                if redact_text(exc_text, self._secrets) != exc_text:
                    # Keep traceback type/summary safely redacted.
                    record.msg = f"{record.getMessage()} [exception redacted: {type(record.exc_info[1]).__name__}: {redact_text(exc_text, self._secrets)}]"
                    record.args = ()
                    record.exc_info = None
                    record.exc_text = None
        except Exception:
            pass
        return True


def setup_logging(
    level: str = "INFO",
    log_file: Optional[str] = "./logs/app.log",
    secrets: Sequence[str] = (),
) -> logging.Logger:
    """Configure root logging with rotating file output and secret redaction."""
    numeric_level = getattr(logging, str(level or "INFO").upper(), logging.INFO)
    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)

    # Clear previously attached handlers managed by this app to stay idempotent.
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redacting_filter = SecretRedactingFilter(secrets)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(numeric_level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redacting_filter)
    root_logger.addHandler(stream_handler)

    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(numeric_level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redacting_filter)
        root_logger.addHandler(file_handler)
        try:
            os.chmod(log_path, 0o600)
        except OSError:
            pass

    # Avoid noisy transport-level debug logs that could contain headers or payload fragments.
    logging.getLogger("telethon.network").setLevel(max(numeric_level, logging.WARNING))
    logging.getLogger("aiogram.event").setLevel(max(numeric_level, logging.INFO))

    return root_logger
