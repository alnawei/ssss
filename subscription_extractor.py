"""Extract and validate subscription URLs from Telegram messages."""

from __future__ import annotations

import re
from typing import Any, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit, urlunsplit

_PLAIN_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")

_LEADING_TRIM_CHARS = " \t\r\n'\"([{<《「『【（“‘`"
_TRAILING_TRIM_CHARS = " \t\r\n.,;:!?'\"`]>}》」』】）”。，；：！？、"

_TELEGRAM_HOST_SUFFIXES = (
    "t.me",
    "telegram.me",
    "telegram.dog",
    "telegram.org",
    "telegra.ph",
    "graph.org",
)

_NON_SUB_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".webm",
    ".mp3",
    ".wav",
    ".ogg",
    ".pdf",
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".gz",
    ".apk",
    ".exe",
    ".dmg",
    ".msi",
)


def _utf16_slice(text: str, offset: int, length: int) -> str:
    """Slice Python str using Telegram UTF-16 code unit offset and length."""
    if offset < 0 or length <= 0:
        return ""
    encoded = text.encode("utf-16-le")
    start = offset * 2
    end = (offset + length) * 2
    if start >= len(encoded):
        return ""
    return encoded[start:end].decode("utf-16-le", errors="ignore")


def _strip_url_punctuation(raw_url: str) -> str:
    url = _ZERO_WIDTH_RE.sub("", raw_url or "").strip()
    url = url.lstrip(_LEADING_TRIM_CHARS)
    while url:
        last = url[-1]
        if last in _TRAILING_TRIM_CHARS:
            url = url[:-1]
            continue
        if last == ")" and url.count(")") > url.count("("):
            url = url[:-1]
            continue
        break
    return url.strip()


def _is_telegram_host(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in _TELEGRAM_HOST_SUFFIXES)


def _matches_domain_whitelist(hostname: str, whitelist: Sequence[str]) -> bool:
    if not whitelist:
        return True
    host = hostname.lower().rstrip(".")
    for rule in whitelist:
        normalized = rule.strip().lower().rstrip(".")
        if not normalized:
            continue
        if normalized.startswith("*."):
            suffix = normalized[1:]  # ".example.com"
            base = normalized[2:]
            if host == base or host.endswith(suffix):
                return True
        elif normalized.startswith("."):
            base = normalized[1:]
            if host == base or host.endswith(normalized):
                return True
        elif host == normalized:
            return True
    return False


def _normalize_dedup_key(parsed_url: Tuple[str, str, str, str, str]) -> str:
    scheme, netloc, path, query, _fragment = parsed_url
    return urlunsplit((scheme, netloc, path, query, ""))


class SubscriptionExtractor:
    """Extracts deduplicated, validated HTTP/HTTPS subscription URLs."""

    def __init__(self, domain_whitelist: Sequence[str] = ()) -> None:
        self.domain_whitelist: Tuple[str, ...] = tuple(
            item.strip().lower() for item in domain_whitelist if item and item.strip()
        )

    def clean_and_validate_url(self, raw_url: str) -> Optional[str]:
        cleaned = _strip_url_punctuation(raw_url)
        if not cleaned:
            return None
        if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
            return None

        try:
            parsed = urlsplit(cleaned)
        except ValueError:
            return None

        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            return None

        hostname = parsed.hostname
        if not hostname:
            return None
        hostname = hostname.lower().rstrip(".")

        # Require a dotted domain name or bracketed IPv6 literal (not bare words).
        if ":" not in hostname and "." not in hostname:
            return None
        if ".." in hostname or hostname.startswith(".") or hostname.startswith("-"):
            return None

        try:
            port = parsed.port
        except ValueError:
            return None
        if port is not None and not (1 <= port <= 65535):
            return None

        if _is_telegram_host(hostname):
            return None

        lower_path = parsed.path.lower()
        if any(lower_path.endswith(ext) for ext in _NON_SUB_EXTENSIONS):
            return None

        if not _matches_domain_whitelist(hostname, self.domain_whitelist):
            return None

        host_display = f"[{hostname}]" if ":" in hostname else hostname
        default_port = 80 if scheme == "http" else 443
        netloc = f"{host_display}:{port}" if (port and port != default_port) else host_display
        if parsed.username is not None:
            userinfo = parsed.username
            if parsed.password is not None:
                userinfo = f"{userinfo}:{parsed.password}"
            netloc = f"{userinfo}@{netloc}"

        return urlunsplit((scheme, netloc, parsed.path, parsed.query, ""))

    def extract_from_text_and_entities(
        self,
        text: Optional[str],
        entities: Optional[Sequence[Any]] = None,
    ) -> List[str]:
        candidates: List[str] = []
        body = text or ""

        if entities:
            for entity in entities:
                entity_cls = type(entity).__name__
                entity_type = getattr(entity, "type", None)
                entity_type_str = str(entity_type).lower() if entity_type is not None else ""

                # Hidden text links: Telethon MessageEntityTextUrl or aiogram text_link
                url_attr = getattr(entity, "url", None)
                if url_attr and (
                    entity_cls == "MessageEntityTextUrl"
                    or entity_type_str.endswith("text_link")
                    or entity_type_str == "text_link"
                ):
                    candidates.append(str(url_attr))
                    continue

                # Plain URL entity: Telethon MessageEntityUrl or aiogram url
                if (
                    entity_cls == "MessageEntityUrl"
                    or entity_type_str.endswith(".url")
                    or entity_type_str == "url"
                ):
                    offset = getattr(entity, "offset", None)
                    length = getattr(entity, "length", None)
                    if isinstance(offset, int) and isinstance(length, int) and body:
                        sliced = _utf16_slice(body, offset, length)
                        if sliced:
                            candidates.append(sliced)

        if body:
            for match in _PLAIN_URL_RE.finditer(body):
                candidates.append(match.group(0))

        seen: Set[str] = set()
        results: List[str] = []
        for candidate in candidates:
            validated = self.clean_and_validate_url(candidate)
            if not validated:
                continue
            parsed = urlsplit(validated)
            dedup_key = _normalize_dedup_key(
                (parsed.scheme, parsed.netloc, parsed.path, parsed.query, parsed.fragment)
            )
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            results.append(validated)

        return results

    def extract_from_message(self, message: Any) -> List[str]:
        """Extract URLs from either a Telethon Message or an aiogram Message."""
        if message is None:
            return []

        results: List[str] = []
        seen: Set[str] = set()

        def _append_all(urls: Sequence[str]) -> None:
            for u in urls:
                if u not in seen:
                    seen.add(u)
                    results.append(u)

        # Telethon Message stores both regular text and photo/video captions in `.message`.
        telethon_text = getattr(message, "message", None)
        telethon_raw_text = getattr(message, "raw_text", None)
        telethon_entities = getattr(message, "entities", None)

        aiogram_text = getattr(message, "text", None)
        aiogram_caption = getattr(message, "caption", None)
        aiogram_caption_entities = getattr(message, "caption_entities", None)

        # Handle aiogram Message distinctly when caption/caption_entities exist.
        if aiogram_caption is not None or aiogram_caption_entities is not None:
            if aiogram_text:
                _append_all(self.extract_from_text_and_entities(aiogram_text, telethon_entities))
            if aiogram_caption:
                _append_all(
                    self.extract_from_text_and_entities(aiogram_caption, aiogram_caption_entities)
                )
            return results

        if isinstance(telethon_text, str):
            _append_all(self.extract_from_text_and_entities(telethon_text, telethon_entities))
        elif isinstance(aiogram_text, str):
            _append_all(self.extract_from_text_and_entities(aiogram_text, telethon_entities))
        elif isinstance(telethon_raw_text, str):
            _append_all(self.extract_from_text_and_entities(telethon_raw_text, telethon_entities))

        return results
