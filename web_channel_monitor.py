"""Telethon-free public channel collector using Telegram web preview pages (https://t.me/s/<username>)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import aiohttp

from channel_monitor import ChannelConfigError, ResolvedChannel
from config import AppConfig
from logging_utils import redact_url
from storage import Storage
from subscription_extractor import SubscriptionExtractor

logger = logging.getLogger(__name__)

_TG_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,63}$")
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class WebFetchError(RuntimeError):
    """Raised when fetching a Telegram web preview page fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        retry_after: Optional[int] = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.retryable = retryable


@dataclass(frozen=True)
class _TextLinkEntity:
    """Minimal entity compatible with SubscriptionExtractor hidden link extraction."""

    url: str
    type: str = "text_link"


@dataclass(frozen=True)
class WebChannelMessage:
    message_id: int
    text: str
    link_entities: Tuple[_TextLinkEntity, ...] = ()
    date: Optional[datetime] = None


@dataclass(frozen=True)
class ParsedWebChannelPage:
    username: str
    title: str
    is_valid_preview: bool
    has_next_link: bool
    messages: List[WebChannelMessage] = field(default_factory=list)


@dataclass(frozen=True)
class WebFetchResponse:
    url: str
    final_url: str
    status: int
    html: str
    retry_after: Optional[int] = None


def parse_web_channel_username(spec: str) -> str:
    """Parse a public Telegram channel spec into its username for https://t.me/s/<username>."""
    raw = (spec or "").strip()
    if not raw:
        raise ChannelConfigError("来源频道配置不能为空")

    if raw.lstrip("-").isdigit():
        raise ChannelConfigError(
            f"web 模式（t.me/s/ 网页预览）不支持纯数字频道 ID {raw!r}，请改用公开频道 @username 或 t.me 链接"
        )

    if raw.startswith("@"):
        username = raw[1:].strip()
        if not _USERNAME_RE.match(username):
            raise ChannelConfigError(f"无效的公开频道用户名: {raw!r}")
        return username

    candidate = raw if "://" in raw else f"https://{raw}"
    parsed = urlsplit(candidate)
    host = (parsed.hostname or "").lower()
    if host in _TG_HOSTS:
        parts = [p for p in parsed.path.split("/") if p]
        if not parts:
            raise ChannelConfigError(f"无效的 Telegram 频道链接: {raw!r}")
        first = parts[0].lower()
        if parts[0].startswith("+") or first == "joinchat":
            raise ChannelConfigError(
                f"web 模式不支持私有邀请链接 {raw!r}，仅支持已开启网页预览的公开频道"
            )
        if first == "c":
            raise ChannelConfigError(
                f"web 模式不支持私有频道链接 {raw!r}，请改用公开频道 @username"
            )
        if first == "s" and len(parts) >= 2:
            username = parts[1]
        else:
            username = parts[0]
        if not _USERNAME_RE.match(username):
            raise ChannelConfigError(f"无法从链接解析合法公开频道用户名: {raw!r}")
        return username

    if _USERNAME_RE.match(raw):
        return raw

    raise ChannelConfigError(f"无法识别的公开来源频道配置: {raw!r}")


def web_channel_id(username: str) -> int:
    """Derive a deterministic negative channel ID for web mode isolated from Telethon -100... IDs."""
    digest = hashlib.sha256(f"t.me/s/{username.lower()}".encode("utf-8")).digest()
    offset = int.from_bytes(digest[:8], "big") % 1_000_000_000_000
    return -(9_000_000_000_000 + offset)


def _parse_iso_datetime(value: str) -> Optional[datetime]:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_preview_url_for_channel(final_url: str, username: str) -> bool:
    try:
        parsed = urlsplit(final_url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host not in _TG_HOSTS:
        return False
    parts = [p.lower() for p in parsed.path.split("/") if p]
    return len(parts) >= 2 and parts[0] == "s" and parts[1] == username.lower()


class _TelegramWebPageParser(HTMLParser):
    """Streaming HTMLParser extracting messages, hidden links, button URLs, and timestamps from t.me/s/."""

    def __init__(self, expected_username: str) -> None:
        super().__init__(convert_charrefs=True)
        self.expected_username = expected_username.lower()
        self.title: str = ""
        self.og_title: str = ""
        self.is_valid_preview: bool = False
        self.has_next_link: bool = False

        self._stack: List[str] = []
        self._title_depth: Optional[int] = None
        self._title_parts: List[str] = []

        self._msg_depth: Optional[int] = None
        self._msg_id: Optional[int] = None
        self._msg_date: Optional[datetime] = None
        self._msg_text_parts: List[str] = []
        self._msg_links: List[_TextLinkEntity] = []

        self._text_depth: Optional[int] = None
        self._reply_depth: Optional[int] = None
        self._messages_by_id: Dict[int, WebChannelMessage] = {}

    def _finish_message(self) -> None:
        if self._msg_id is not None:
            text = "".join(self._msg_text_parts).strip()
            existing = self._messages_by_id.get(self._msg_id)
            if existing is None or len(text) >= len(existing.text):
                # Deduplicate links preserving order
                seen = set()
                links: List[_TextLinkEntity] = []
                for item in self._msg_links:
                    if item.url not in seen:
                        seen.add(item.url)
                        links.append(item)
                self._messages_by_id[self._msg_id] = WebChannelMessage(
                    message_id=self._msg_id,
                    text=text,
                    link_entities=tuple(links),
                    date=self._msg_date,
                )
        self._msg_depth = None
        self._msg_id = None
        self._msg_date = None
        self._msg_text_parts = []
        self._msg_links = []
        self._text_depth = None
        self._reply_depth = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        rel = attr_map.get("rel", "").lower()
        href = attr_map.get("href", "").strip()

        if tag == "meta" and attr_map.get("property", "").lower() == "og:title":
            content = attr_map.get("content", "").strip()
            if content and not self.og_title:
                self.og_title = content

        if tag == "link" and "next" in rel.split():
            self.has_next_link = True

        if tag == "a" and href and "?after=" in href.lower():
            if "tme_messages_more" in classes or href.lower().startswith(f"/s/{self.expected_username}?after="):
                self.has_next_link = True

        if "tgme_channel_info_header_title" in classes or "tgme_channel_history" in classes:
            self.is_valid_preview = True

        if tag == "br":
            if self._text_depth is not None and self._reply_depth is None:
                self._msg_text_parts.append("\n")
            return

        depth = len(self._stack)
        is_void = tag in _VOID_TAGS

        if not is_void:
            self._stack.append(tag)

        # Channel header title
        if tag == "div" and "tgme_channel_info_header_title" in classes and self._title_depth is None:
            self._title_depth = depth
            self._title_parts = []

        # Message container
        data_post = attr_map.get("data-post", "")
        if tag == "div" and "tgme_widget_message" in classes and data_post:
            if self._msg_depth is not None:
                self._finish_message()
            post_parts = data_post.split("/", 1)
            if len(post_parts) == 2 and post_parts[0].lower() == self.expected_username:
                if post_parts[1].isdigit():
                    self._msg_depth = depth
                    self._msg_id = int(post_parts[1])
                    self._msg_date = None
                    self._msg_text_parts = []
                    self._msg_links = []
                    self._text_depth = None
                    self._reply_depth = None
            return

        if self._msg_depth is None:
            return

        # Skip quoted reply content so old replied links aren't misattributed to the new message.
        if "tgme_widget_message_reply" in classes and self._reply_depth is None and not is_void:
            self._reply_depth = depth

        if self._reply_depth is not None:
            return

        # Regular text or photo/video caption block
        if tag == "div" and "tgme_widget_message_text" in classes and self._text_depth is None:
            self._text_depth = depth
            return

        # Hidden link inside message text / caption
        if tag == "a" and self._text_depth is not None and href.lower().startswith(("http://", "https://")):
            self._msg_links.append(_TextLinkEntity(url=href))

        # Inline URL button attached to the message
        if tag == "a" and "url_button" in classes and href.lower().startswith(("http://", "https://")):
            self._msg_links.append(_TextLinkEntity(url=href))

        # Message timestamp
        if tag == "time" and self._msg_date is None:
            dt_attr = attr_map.get("datetime", "")
            if dt_attr:
                self._msg_date = _parse_iso_datetime(dt_attr)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._title_depth is not None:
            self._title_parts.append(data)
        if self._text_depth is not None and self._reply_depth is None:
            self._msg_text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_TAGS or not self._stack:
            return

        # Pop matching tag cleanly (tolerate minor malformed markup).
        pop_index: Optional[int] = None
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx] == tag:
                pop_index = idx
                break
        if pop_index is None:
            return

        while len(self._stack) > pop_index:
            self._stack.pop()
            current_depth = len(self._stack)

            if self._title_depth is not None and current_depth == self._title_depth:
                title_text = "".join(self._title_parts).strip()
                if title_text and not self.title:
                    self.title = title_text
                self._title_depth = None
                self._title_parts = []

            if self._reply_depth is not None and current_depth == self._reply_depth:
                self._reply_depth = None

            if self._text_depth is not None and current_depth == self._text_depth:
                self._text_depth = None

            if self._msg_depth is not None and current_depth == self._msg_depth:
                self._finish_message()

    def finalize(self) -> ParsedWebChannelPage:
        if self._msg_depth is not None:
            self._finish_message()
        messages = [self._messages_by_id[mid] for mid in sorted(self._messages_by_id)]
        final_title = self.title or self.og_title or self.expected_username
        return ParsedWebChannelPage(
            username=self.expected_username,
            title=final_title,
            is_valid_preview=self.is_valid_preview,
            has_next_link=self.has_next_link,
            messages=messages,
        )


def parse_channel_preview_html(html_text: str, username: str) -> ParsedWebChannelPage:
    """Parse Telegram web preview HTML for the given channel username."""
    parser = _TelegramWebPageParser(username)
    parser.feed(html_text or "")
    parser.close()
    return parser.finalize()


HtmlFetcher = Callable[[str], Awaitable[WebFetchResponse]]


class WebChannelMonitor:
    """Polls public Telegram channels via https://t.me/s/<username> without Telethon or personal login."""

    def __init__(
        self,
        config: AppConfig,
        storage: Storage,
        extractor: SubscriptionExtractor,
        *,
        on_task_enqueued: Optional[Callable[[], Awaitable[None] | None]] = None,
        fetch_html: Optional[HtmlFetcher] = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.extractor = extractor
        self.on_task_enqueued = on_task_enqueued
        self._custom_fetcher = fetch_html

        self._session: Optional[aiohttp.ClientSession] = None
        self._allowed_channels: Dict[int, ResolvedChannel] = {}
        self._poll_task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()
        self._running = False

    @property
    def allowed_channels(self) -> Dict[int, ResolvedChannel]:
        return dict(self._allowed_channels)

    async def _notify_enqueued(self) -> None:
        if self.on_task_enqueued is None:
            return
        res = self.on_task_enqueued()
        if asyncio.iscoroutine(res):
            await res

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(
                total=self.config.request_timeout,
                connect=min(10, self.config.request_timeout),
                sock_read=self.config.request_timeout,
            )
            connector = aiohttp.TCPConnector(limit=10, limit_per_host=5, ttl_dns_cache=300)
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                headers={
                    "User-Agent": _DEFAULT_USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
            )
        return self._session

    async def _fetch_page(self, url: str) -> WebFetchResponse:
        if self._custom_fetcher is not None:
            return await self._custom_fetcher(url)

        session = await self._ensure_session()
        proxy = self.config.web_monitor_proxy or None
        try:
            async with session.get(url, proxy=proxy, allow_redirects=True) as resp:
                retry_after: Optional[int] = None
                ra_header = resp.headers.get("Retry-After")
                if ra_header and ra_header.strip().isdigit():
                    retry_after = int(ra_header.strip())
                text = await resp.text(encoding="utf-8", errors="replace")
                return WebFetchResponse(
                    url=url,
                    final_url=str(resp.url),
                    status=resp.status,
                    html=text,
                    retry_after=retry_after,
                )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise WebFetchError(f"请求 t.me/s/ 超时: {url}", retryable=True) from exc
        except aiohttp.ClientError as exc:
            raise WebFetchError(
                f"请求 t.me/s/ 网络异常: {type(exc).__name__}", retryable=True
            ) from exc

    async def _fetch_and_parse(self, username: str, *, after_id: int = 0) -> ParsedWebChannelPage:
        url = f"https://t.me/s/{username}"
        if after_id > 0:
            url = f"{url}?after={after_id}"
        resp = await self._fetch_page(url)

        if resp.status == 429:
            raise WebFetchError(
                f"频道 @{username} 触发 HTTP 429 频率限制",
                status_code=429,
                retry_after=resp.retry_after or 60,
                retryable=True,
            )
        if resp.status >= 500:
            raise WebFetchError(
                f"Telegram 网页预览服务返回 HTTP {resp.status}",
                status_code=resp.status,
                retryable=True,
            )
        if resp.status != 200:
            raise WebFetchError(
                f"无法访问频道 @{username} 网页预览（HTTP {resp.status}）",
                status_code=resp.status,
                retryable=False,
            )
        if not _is_preview_url_for_channel(resp.final_url, username):
            raise WebFetchError(
                f"频道 @{username} 不存在或未开启网页预览（重定向至 {redact_url(resp.final_url)}）",
                status_code=resp.status,
                retryable=False,
            )

        page = parse_channel_preview_html(resp.html, username)
        if not page.is_valid_preview:
            raise WebFetchError(
                f"频道 @{username} 页面未包含有效的网页预览结构",
                status_code=resp.status,
                retryable=False,
            )
        return page

    async def _resolve_channels(self) -> Dict[int, ResolvedChannel]:
        resolved: Dict[int, ResolvedChannel] = {}
        for spec in self.config.source_channels:
            try:
                username = parse_web_channel_username(spec)
                page = await self._fetch_and_parse(username)
                cid = web_channel_id(username)
                resolved[cid] = ResolvedChannel(
                    spec=spec,
                    entity=username,
                    channel_id=cid,
                    title=page.title or username,
                    username=username,
                )
                logger.info(
                    "已校验网页预览来源频道 [web]: %s (@%s, id=%s, 当前页消息数=%d)",
                    page.title,
                    username,
                    cid,
                    len(page.messages),
                )
            except Exception as exc:
                logger.error("校验网页预览来源频道失败 (%s): %s", spec, exc)

        if not resolved:
            raise ChannelConfigError(
                "未能成功加载任何公开频道网页预览，请确认 SOURCE_CHANNELS 使用的是公开频道 @username 且可正常访问 https://t.me/s/<频道名>"
            )
        return resolved

    async def _process_web_message(
        self,
        channel: ResolvedChannel,
        msg: WebChannelMessage,
        *,
        source_type: str,
    ) -> bool:
        urls = self.extractor.extract_from_text_and_entities(msg.text, msg.link_entities)
        if not urls:
            await self.storage.set_channel_cursor(
                channel.channel_id, channel.title, channel.username, msg.message_id
            )
            return False

        message_link = f"https://t.me/{channel.username}/{msg.message_id}"
        result = await self.storage.enqueue_message_task(
            channel_id=channel.channel_id,
            channel_title=channel.title,
            channel_username=channel.username,
            message_id=msg.message_id,
            message_date=msg.date,
            message_link=message_link,
            urls=urls,
            source_type=source_type,
            max_retries=self.config.max_retries,
            advance_cursor=True,
        )
        if result.created:
            logger.info(
                "任务已入队 [web/%s]: task_id=%s channel=@%s msg_id=%s url_count=%d sample=%s",
                source_type,
                result.task_id,
                channel.username,
                msg.message_id,
                len(urls),
                redact_url(urls[0]),
            )
            await self._notify_enqueued()
            return True

        logger.debug(
            "跳过重复网页消息 [web/%s]: channel=@%s msg_id=%s",
            source_type,
            channel.username,
            msg.message_id,
        )
        return False

    async def poll_channel(
        self,
        channel: ResolvedChannel,
        *,
        source_type: str = "realtime",
    ) -> int:
        """Initialize baseline on first run, or fetch messages after stored cursor in ascending order."""
        enqueued = 0
        last_cursor = await self.storage.get_channel_cursor(channel.channel_id)

        if last_cursor is None:
            page = await self._fetch_and_parse(channel.username)
            if page.title and page.title != channel.title:
                channel = ResolvedChannel(
                    spec=channel.spec,
                    entity=channel.entity,
                    channel_id=channel.channel_id,
                    title=page.title,
                    username=channel.username,
                )
                self._allowed_channels[channel.channel_id] = channel

            if not page.messages:
                await self.storage.set_channel_cursor(
                    channel.channel_id, channel.title, channel.username, 0
                )
                logger.info("频道 @%s 暂无公开消息，已初始化游标为 0", channel.username)
                return 0

            if self.config.initial_backfill_enabled:
                selected = page.messages[-self.config.initial_backfill_limit :]
                for msg in selected:
                    if await self._process_web_message(channel, msg, source_type="compensation"):
                        enqueued += 1
                logger.info(
                    "频道 @%s 首次回溯完成 [web]（回溯 %d 条，入队 %d 条）",
                    channel.username,
                    len(selected),
                    enqueued,
                )
                return enqueued

            baseline_id = page.messages[-1].message_id
            await self.storage.set_channel_cursor(
                channel.channel_id, channel.title, channel.username, baseline_id
            )
            logger.info(
                "频道 @%s 首次启动已建立基线游标 [web]: last_scanned_message_id=%d（不批量发布历史消息）",
                channel.username,
                baseline_id,
            )
            return 0

        # Subsequent polling / restart recovery via ?after=<cursor>
        current_cursor = last_cursor
        scanned_count = 0
        max_scan = max(1, int(self.config.compensation_scan_limit))

        while not self._stop_event.is_set() and scanned_count < max_scan:
            page = await self._fetch_and_parse(channel.username, after_id=current_cursor)
            if not page.messages:
                break

            new_messages = [m for m in page.messages if m.message_id > current_cursor]
            if not new_messages:
                break

            for msg in new_messages:
                if scanned_count >= max_scan:
                    break
                if await self._process_web_message(channel, msg, source_type=source_type):
                    enqueued += 1
                current_cursor = msg.message_id
                scanned_count += 1

            if not page.has_next_link:
                break

        if enqueued > 0:
            logger.info(
                "频道 @%s 网页轮询完成 [%s]，新入队 %d 条任务（最新游标=%d）",
                channel.username,
                source_type,
                enqueued,
                current_cursor,
            )
        return enqueued

    async def poll_all_channels(self, *, source_type: str = "realtime") -> int:
        total = 0
        for channel in list(self._allowed_channels.values()):
            if self._stop_event.is_set():
                break
            try:
                total += await self.poll_channel(channel, source_type=source_type)
            except WebFetchError as exc:
                if exc.status_code == 429 and exc.retry_after:
                    logger.warning("网页轮询触发限流，等待 %d 秒: %s", exc.retry_after, exc)
                    await self._sleep_or_stop(exc.retry_after)
                else:
                    logger.warning("网页轮询频道 @%s 失败: %s", channel.username, exc)
            except Exception:
                logger.exception("网页轮询频道 @%s 出现未预期异常", channel.username)
        return total

    async def _sleep_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=max(0.1, seconds))
        except asyncio.TimeoutError:
            pass

    async def _poll_loop(self) -> None:
        interval = max(15, int(self.config.web_poll_interval))
        while not self._stop_event.is_set():
            await self._sleep_or_stop(interval)
            if self._stop_event.is_set():
                break
            await self.poll_all_channels(source_type="realtime")

    async def start(self) -> None:
        """Validate public channel web previews, establish/recover cursors, and start polling loop."""
        if self._running:
            return
        self._stop_event.clear()

        self._allowed_channels = await self._resolve_channels()
        await self.poll_all_channels(source_type="compensation")

        self._poll_task = asyncio.create_task(self._poll_loop(), name="web-channel-poller")
        self._running = True
        logger.info(
            "免 Telethon 网页预览轮询监听已启动，频道数=%d，轮询间隔=%ds",
            len(self._allowed_channels),
            self.config.web_poll_interval,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
            self._poll_task = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._running = False
        logger.info("网页预览轮询模块已安全停止")
