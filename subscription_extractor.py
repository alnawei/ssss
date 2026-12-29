"""Extract, validate, filter, and prefer V2Ray-compatible subscription URLs from Telegram messages."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Pattern, Sequence, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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

_DEFAULT_NON_SUB_HOST_SUFFIXES = (
    "youtube.com",
    "youtu.be",
    "twitter.com",
    "x.com",
    "bilibili.com",
    "b23.tv",
    "tiktok.com",
    "instagram.com",
    "facebook.com",
    "discord.gg",
    "discord.com",
    "tt.vg",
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
    ".yaml",
    ".yml",
    ".srs",
    ".mrs",
    ".conf",
)

# Client formats not supported by the V2Ray/Base64/raw-URI parser.
_UNSUPPORTED_CLIENT_FORMATS = frozenset(
    {
        "mihomo",
        "clash",
        "clashmeta",
        "clash-meta",
        "clash_meta",
        "clashx",
        "clashverge",
        "singbox",
        "sing-box",
        "sing_box",
        "surge",
        "quanx",
        "quantumult",
        "quantumultx",
        "quantumult-x",
        "loon",
        "stash",
        "surfboard",
    }
)

# Query parameter keys commonly used to select subscription client format.
_FORMAT_QUERY_KEYS = frozenset({"target", "flag", "client", "format", "type", "app"})

# Lower integer means higher preference when multiple compatible variants share a subscription prefix.
_PREFERRED_FORMAT_RANK: Dict[str, int] = {
    "v2ray": 1,
    "xray": 2,
    "v2rayn": 3,
    "v2rayng": 4,
    "base64": 5,
    "b64": 6,
    "raw": 7,
    "txt": 8,
    "universal": 9,
    "sub": 10,
    "node": 11,
    "nodes": 12,
    "": 20,  # Generic URL with no explicit format tag
    "shadowrocket": 30,
    "nekobox": 31,
    "hiddify": 32,
}

_KNOWN_COMPATIBLE_FORMATS = frozenset(k for k in _PREFERRED_FORMAT_RANK if k)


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


def _matches_host_rules(hostname: str, rules: Sequence[str]) -> bool:
    if not rules:
        return False
    host = hostname.lower().rstrip(".")
    for rule in rules:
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


def _is_blocked_default_host(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    for suffix in (*_TELEGRAM_HOST_SUFFIXES, *_DEFAULT_NON_SUB_HOST_SUFFIXES):
        if host == suffix or host.endswith(f".{suffix}"):
            return True
    return False


def _matches_domain_whitelist(hostname: str, whitelist: Sequence[str]) -> bool:
    if not whitelist:
        return True
    return _matches_host_rules(hostname, whitelist)


def _normalize_dedup_key(parsed_url: Tuple[str, str, str, str, str]) -> str:
    scheme, netloc, path, query, _fragment = parsed_url
    return urlunsplit((scheme, netloc, path, query, ""))


def _strip_segment_ext(segment: str) -> str:
    lower = segment.lower().strip()
    for ext in (".yaml", ".yml", ".json", ".txt", ".conf", ".ini", ".srs", ".mrs"):
        if lower.endswith(ext):
            return lower[: -len(ext)]
    return lower


def _is_unsupported_client_format_url(parsed) -> bool:
    # 1. Last path segment check (e.g. /node-sub/<hash>/mihomo, /clash, /singbox)
    path_parts = [p for p in parsed.path.split("/") if p]
    if path_parts:
        last_token = _strip_segment_ext(path_parts[-1])
        if last_token in _UNSUPPORTED_CLIENT_FORMATS:
            return True

    # 2. Query parameter format selector check (e.g. ?target=clash, ?flag=singbox)
    if parsed.query:
        for key, value in parse_qsl(parsed.query, keep_blank_values=False):
            if key.lower() in _FORMAT_QUERY_KEYS:
                if value.strip().lower() in _UNSUPPORTED_CLIENT_FORMATS:
                    return True
    return False


def _extract_variant_group(url: str) -> Tuple[Optional[str], str]:
    """Identify multi-format client variant groups sharing the same subscription base prefix.

    Returns (group_key, format_token) when the URL carries a recognized compatible format token
    either in its query parameters (?target=v2ray) or final path segment (.../<hash>/v2ray).
    """
    parsed = urlsplit(url)
    base_scheme = parsed.scheme.lower()
    base_netloc = parsed.netloc.lower()
    query_items = parse_qsl(parsed.query, keep_blank_values=True)

    # 1. Query-based variant (e.g. ?token=abc&target=v2ray vs ?token=abc&target=shadowrocket)
    if query_items:
        found_idx: Optional[int] = None
        found_token = ""
        for idx, (k, v) in enumerate(query_items):
            if k.lower() in _FORMAT_QUERY_KEYS:
                norm_v = v.strip().lower()
                if norm_v in _KNOWN_COMPATIBLE_FORMATS:
                    found_idx = idx
                    found_token = norm_v
                    break
        if found_idx is not None:
            remaining = [
                (k, v) for i, (k, v) in enumerate(query_items) if i != found_idx
            ]
            remaining.sort(key=lambda kv: (kv[0].lower(), kv[1]))
            group_key = f"q:{base_scheme}://{base_netloc}{parsed.path}?{urlencode(remaining)}"
            return group_key, found_token

    # 2. Path-based variant (e.g. /node-sub/<hash>/v2ray vs /node-sub/<hash>/shadowrocket)
    path_parts = [p for p in parsed.path.split("/") if p]
    if len(path_parts) >= 2:
        last_token = _strip_segment_ext(path_parts[-1])
        if last_token in _KNOWN_COMPATIBLE_FORMATS:
            prefix_path = "/" + "/".join(path_parts[:-1])
            remaining_q = urlencode(sorted((k, v) for k, v in query_items))
            group_key = f"p:{base_scheme}://{base_netloc}{prefix_path}?{remaining_q}"
            return group_key, last_token

    return None, ""


def _select_preferred_format_variants(urls: List[str]) -> List[str]:
    """When multiple compatible format variants share a subscription prefix, keep only the highest-ranked one."""
    if len(urls) <= 1:
        return urls

    group_best: Dict[str, Tuple[int, int, str]] = {}
    url_groups: List[Tuple[str, Optional[str], str]] = []

    for idx, url in enumerate(urls):
        group_key, fmt_token = _extract_variant_group(url)
        url_groups.append((url, group_key, fmt_token))
        if group_key is None:
            continue
        rank = _PREFERRED_FORMAT_RANK.get(fmt_token, 50)
        current = group_best.get(group_key)
        if current is None or (rank, idx) < (current[0], current[1]):
            group_best[group_key] = (rank, idx, url)

    selected: List[str] = []
    for url, group_key, _fmt_token in url_groups:
        if group_key is None:
            selected.append(url)
            continue
        if group_best[group_key][2] == url:
            selected.append(url)
    return selected


class SubscriptionExtractor:
    """Extracts deduplicated, validated HTTP/HTTPS subscription URLs."""

    def __init__(
        self,
        domain_whitelist: Sequence[str] = (),
        domain_blacklist: Sequence[str] = (),
        url_exclude_patterns: Sequence[str] = (),
    ) -> None:
        self.domain_whitelist: Tuple[str, ...] = tuple(
            item.strip().lower() for item in domain_whitelist if item and item.strip()
        )
        self.domain_blacklist: Tuple[str, ...] = tuple(
            item.strip().lower() for item in domain_blacklist if item and item.strip()
        )
        self.url_exclude_patterns: Tuple[str, ...] = tuple(
            item.strip() for item in url_exclude_patterns if item and item.strip()
        )
        self._compiled_exclude_patterns: Tuple[Pattern[str], ...] = tuple(
            re.compile(pattern, re.IGNORECASE) for pattern in self.url_exclude_patterns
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

        if _is_blocked_default_host(hostname):
            return None

        if self.domain_blacklist and _matches_host_rules(hostname, self.domain_blacklist):
            return None

        lower_path = parsed.path.lower()
        if any(lower_path.endswith(ext) for ext in _NON_SUB_EXTENSIONS):
            return None

        if _is_unsupported_client_format_url(parsed):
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

        normalized_url = urlunsplit((scheme, netloc, parsed.path, parsed.query, ""))

        if any(pattern.search(normalized_url) for pattern in self._compiled_exclude_patterns):
            return None

        return normalized_url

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

        return _select_preferred_format_variants(results)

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
            return _select_preferred_format_variants(results)

        if isinstance(telethon_text, str):
            _append_all(self.extract_from_text_and_entities(telethon_text, telethon_entities))
        elif isinstance(aiogram_text, str):
            _append_all(self.extract_from_text_and_entities(aiogram_text, telethon_entities))
        elif isinstance(telethon_raw_text, str):
            _append_all(self.extract_from_text_and_entities(telethon_raw_text, telethon_entities))

        return _select_preferred_format_variants(results)
