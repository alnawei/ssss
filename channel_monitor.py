"""Telethon public channel listener with allowlist filtering, reconnect recovery, and gap compensation."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

from telethon import TelegramClient, errors, events, utils

from config import AppConfig
from logging_utils import redact_url
from storage import Storage
from subscription_extractor import SubscriptionExtractor

logger = logging.getLogger(__name__)

_TG_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,63}$")


class SessionNotAuthorizedError(RuntimeError):
    """Raised when the Telethon session file is missing, revoked, or unauthorized."""


class ChannelConfigError(ValueError):
    """Raised when a configured source channel cannot be parsed or resolved."""


@dataclass(frozen=True)
class ResolvedChannel:
    spec: str
    entity: Any
    channel_id: int  # Marked Telegram ID, e.g. -1001234567890
    title: str
    username: str = ""


def parse_channel_spec(spec: str) -> Union[str, int]:
    """Parse @username, public t.me URL, or numeric ID into a Telethon entity identifier."""
    raw = (spec or "").strip()
    if not raw:
        raise ChannelConfigError("来源频道配置不能为空")

    # Numeric IDs (e.g. -1001234567890 or 1234567890)
    if raw.lstrip("-").isdigit():
        return int(raw)

    if raw.startswith("@"):
        username = raw[1:].strip()
        if not _USERNAME_RE.match(username):
            raise ChannelConfigError(f"无效的频道用户名: {raw!r}")
        return username

    # Public channel links (reject invite links like t.me/+xxx or t.me/joinchat/xxx)
    candidate = raw if "://" in raw else f"https://{raw}"
    parsed = urlsplit(candidate)
    host = (parsed.hostname or "").lower()
    if host in _TG_HOSTS:
        parts = [p for p in parsed.path.split("/") if p]
        if not parts:
            raise ChannelConfigError(f"无效的 Telegram 频道链接: {raw!r}")
        if parts[0].startswith("+") or parts[0].lower() == "joinchat":
            raise ChannelConfigError(
                f"不支持私有邀请链接 {raw!r}，请先使用个人账号加入频道后改用 @username 或数字 ID"
            )
        if parts[0].lower() == "s" and len(parts) >= 2:
            username = parts[1]
        elif parts[0].lower() == "c" and len(parts) >= 2 and parts[1].isdigit():
            return int(f"-100{parts[1]}")
        else:
            username = parts[0]
        if not _USERNAME_RE.match(username):
            raise ChannelConfigError(f"无法从链接解析合法频道用户名: {raw!r}")
        return username

    if _USERNAME_RE.match(raw):
        return raw

    raise ChannelConfigError(f"无法识别的来源频道配置: {raw!r}")


def normalize_channel_id(entity_or_id: Any) -> int:
    """Normalize a Telethon channel entity or integer into a marked -100... channel ID."""
    if isinstance(entity_or_id, int):
        if entity_or_id < 0:
            return entity_or_id
        return int(f"-100{entity_or_id}")

    try:
        peer_id = utils.get_peer_id(entity_or_id)
        if isinstance(peer_id, int):
            return peer_id
    except Exception:
        pass

    raw_id = getattr(entity_or_id, "id", None)
    if isinstance(raw_id, int):
        return raw_id if raw_id < 0 else int(f"-100{raw_id}")

    raise ChannelConfigError(f"无法提取频道数字 ID: {entity_or_id!r}")


def build_message_link(channel: ResolvedChannel, message_id: int) -> str:
    if channel.username:
        return f"https://t.me/{channel.username}/{message_id}"
    raw_id = str(abs(channel.channel_id))
    if raw_id.startswith("100") and len(raw_id) > 3:
        raw_id = raw_id[3:]
    return f"https://t.me/c/{raw_id}/{message_id}"


def _default_client_factory(config: AppConfig) -> TelegramClient:
    return TelegramClient(
        str(config.telethon_session_path),
        config.telethon_api_id,
        config.telethon_api_hash,
        auto_reconnect=True,
        connection_retries=None,
        retry_delay=5,
    )


class ChannelMonitor:
    """Monitors allowlisted public channels via Telethon on the shared asyncio event loop."""

    def __init__(
        self,
        config: AppConfig,
        storage: Storage,
        extractor: SubscriptionExtractor,
        *,
        on_task_enqueued: Optional[Callable[[], Awaitable[None] | None]] = None,
        on_fatal_error: Optional[Callable[[BaseException], None]] = None,
        client_factory: Optional[Callable[[AppConfig], Any]] = None,
        reconnect_check_interval: float = 15.0,
    ) -> None:
        self.config = config
        self.storage = storage
        self.extractor = extractor
        self.on_task_enqueued = on_task_enqueued
        self.on_fatal_error = on_fatal_error
        self._client_factory = client_factory or _default_client_factory
        self._reconnect_check_interval = reconnect_check_interval

        self._client: Any = None
        self._allowed_channels: Dict[int, ResolvedChannel] = {}
        self._handler_ref: Any = None
        self._supervisor_task: Optional[asyncio.Task[None]] = None
        self._compensation_task: Optional[asyncio.Task[None]] = None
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

    async def _resolve_channels(self) -> Dict[int, ResolvedChannel]:
        resolved: Dict[int, ResolvedChannel] = {}
        for spec in self.config.source_channels:
            try:
                identifier = parse_channel_spec(spec)
                entity = await self._client.get_entity(identifier)
                channel_id = normalize_channel_id(entity)
                title = (
                    getattr(entity, "title", None)
                    or getattr(entity, "username", None)
                    or str(channel_id)
                )
                username = getattr(entity, "username", "") or ""
                resolved[channel_id] = ResolvedChannel(
                    spec=spec,
                    entity=entity,
                    channel_id=channel_id,
                    title=str(title),
                    username=str(username),
                )
                logger.info(
                    "已解析并校验来源频道: %s (id=%s, username=%s)",
                    title,
                    channel_id,
                    username or "-",
                )
            except Exception as exc:
                logger.error("解析来源频道失败 (%s): %s", spec, exc)

        if not resolved:
            raise ChannelConfigError("未能成功解析任何来源频道，请检查 SOURCE_CHANNELS 配置和账号是否已加入频道")
        return resolved

    async def _handle_message(
        self,
        message: Any,
        *,
        chat_id_override: Optional[int] = None,
        source_type: str = "realtime",
        advance_cursor_atomically: bool = False,
    ) -> bool:
        """Process a single Telethon message. Returns True if a new task was enqueued."""
        if message is None:
            return False
        message_id = getattr(message, "id", None)
        if not isinstance(message_id, int) or message_id <= 0:
            return False

        # Strict allowlist verification
        if chat_id_override is not None:
            channel_id = chat_id_override
        else:
            raw_peer = getattr(message, "chat_id", None)
            if raw_peer is None:
                raw_peer = getattr(message, "peer_id", None)
            if raw_peer is None:
                return False
            try:
                channel_id = normalize_channel_id(raw_peer)
            except ChannelConfigError:
                return False

        channel = self._allowed_channels.get(channel_id)
        if channel is None:
            logger.debug("忽略非白名单频道消息: channel_id=%s message_id=%s", channel_id, message_id)
            return False

        urls = self.extractor.extract_from_message(message)
        if not urls:
            if advance_cursor_atomically:
                await self.storage.set_channel_cursor(
                    channel.channel_id, channel.title, channel.username, message_id
                )
            elif source_type == "realtime":
                await self.storage.advance_channel_cursor_if_contiguous(
                    channel.channel_id, channel.title, channel.username, message_id
                )
            return False

        message_link = build_message_link(channel, message_id)
        message_date = getattr(message, "date", None)
        result = await self.storage.enqueue_message_task(
            channel_id=channel.channel_id,
            channel_title=channel.title,
            channel_username=channel.username,
            message_id=message_id,
            message_date=message_date,
            message_link=message_link,
            urls=urls,
            source_type=source_type,
            max_retries=self.config.max_retries,
            advance_cursor=advance_cursor_atomically,
        )
        if not advance_cursor_atomically and source_type == "realtime":
            await self.storage.advance_channel_cursor_if_contiguous(
                channel.channel_id, channel.title, channel.username, message_id
            )

        if result.created:
            logger.info(
                "任务已入队 [%s]: task_id=%s channel=%s msg_id=%s url_count=%d sample=%s",
                source_type,
                result.task_id,
                channel.title,
                message_id,
                len(urls),
                redact_url(urls[0]),
            )
            await self._notify_enqueued()
            return True

        logger.debug(
            "跳过重复消息 [%s]: channel_id=%s msg_id=%s existing_task_id=%s",
            source_type,
            channel.channel_id,
            message_id,
            result.task_id,
        )
        return False

    async def on_new_message_event(self, event: Any) -> None:
        """Telethon events.NewMessage callback with strict exception logging."""
        try:
            message = getattr(event, "message", None)
            chat_id = getattr(event, "chat_id", None)
            override = normalize_channel_id(chat_id) if chat_id is not None else None
            await self._handle_message(
                message,
                chat_id_override=override,
                source_type="realtime",
                advance_cursor_atomically=False,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("处理 Telethon 新消息事件时发生未捕获异常")

    async def _collect_messages(
        self,
        entity: Any,
        *,
        limit: Optional[int] = None,
        min_id: int = 0,
        reverse: bool = False,
    ) -> List[Any]:
        kwargs: Dict[str, Any] = {}
        if limit is not None:
            kwargs["limit"] = limit
        if min_id > 0:
            kwargs["min_id"] = min_id
        if reverse:
            kwargs["reverse"] = reverse

        messages: List[Any] = []
        async for msg in self._client.iter_messages(entity, **kwargs):
            messages.append(msg)
        return messages

    async def compensate_channel(self, channel: ResolvedChannel) -> int:
        """Initialize baseline on first launch or scan missed messages after last cursor."""
        enqueued = 0
        last_cursor = await self.storage.get_channel_cursor(channel.channel_id)

        if last_cursor is None:
            if self.config.initial_backfill_enabled:
                recent = await self._collect_messages(
                    channel.entity,
                    limit=self.config.initial_backfill_limit,
                    reverse=False,
                )
                recent.sort(key=lambda m: getattr(m, "id", 0))
                if not recent:
                    await self.storage.set_channel_cursor(
                        channel.channel_id, channel.title, channel.username, 0
                    )
                    logger.info("频道 %s 暂无消息，已初始化游标为 0", channel.title)
                    return 0
                for msg in recent:
                    if await self._handle_message(
                        msg,
                        chat_id_override=channel.channel_id,
                        source_type="compensation",
                        advance_cursor_atomically=True,
                    ):
                        enqueued += 1
                logger.info(
                    "频道 %s 首次回溯完成（回溯 %d 条，入队 %d 条）",
                    channel.title,
                    len(recent),
                    enqueued,
                )
                return enqueued

            latest = await self._collect_messages(channel.entity, limit=1, reverse=False)
            baseline_id = int(getattr(latest[0], "id", 0)) if latest else 0
            await self.storage.set_channel_cursor(
                channel.channel_id, channel.title, channel.username, baseline_id
            )
            logger.info(
                "频道 %s 首次启动已建立基线游标: last_scanned_message_id=%d（不批量发布历史消息）",
                channel.title,
                baseline_id,
            )
            return 0

        # Subsequent startup / periodic / post-reconnect compensation scan in ascending message ID order.
        current_cursor = last_cursor
        while not self._stop_event.is_set():
            batch = await self._collect_messages(
                channel.entity,
                min_id=current_cursor,
                reverse=True,
                limit=self.config.compensation_scan_limit,
            )
            if not batch:
                break
            batch.sort(key=lambda m: getattr(m, "id", 0))
            progressed = False
            for msg in batch:
                msg_id = getattr(msg, "id", None)
                if not isinstance(msg_id, int) or msg_id <= current_cursor:
                    continue
                if await self._handle_message(
                    msg,
                    chat_id_override=channel.channel_id,
                    source_type="compensation",
                    advance_cursor_atomically=True,
                ):
                    enqueued += 1
                current_cursor = msg_id
                progressed = True
            if not progressed or len(batch) < self.config.compensation_scan_limit:
                break

        if enqueued > 0:
            logger.info(
                "频道 %s 历史补偿完成，新入队 %d 条任务（最新游标=%d）",
                channel.title,
                enqueued,
                current_cursor,
            )
        return enqueued

    async def compensate_all_channels(self) -> int:
        total = 0
        for channel in self._allowed_channels.values():
            if self._stop_event.is_set():
                break
            try:
                total += await self.compensate_channel(channel)
            except errors.FloodWaitError as exc:
                logger.warning(
                    "补偿扫描频道 %s 触发 FloodWait，等待 %d 秒",
                    channel.title,
                    exc.seconds,
                )
                await self._sleep_or_stop(exc.seconds + 1)
            except Exception:
                logger.exception("补偿扫描频道 %s 失败，将在下次周期重试", channel.title)
        return total

    async def _sleep_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=max(0.1, seconds))
        except asyncio.TimeoutError:
            pass

    async def _reconnect_with_backoff(self) -> None:
        backoff = 5.0
        while not self._stop_event.is_set():
            try:
                logger.warning("检测到 Telethon 连接断开，正在尝试重连...")
                await self._client.connect()
                if not await self._client.is_user_authorized():
                    raise SessionNotAuthorizedError(
                        "Telethon Session 已失效，请重新运行 python auth_telethon.py 完成授权"
                    )
                logger.info("Telethon 已重新连接，执行断线期间消息补偿扫描...")
                await self.compensate_all_channels()
                return
            except SessionNotAuthorizedError:
                raise
            except errors.FloodWaitError as exc:
                wait_for = exc.seconds + 1
                logger.warning("Telethon 重连触发 FloodWait，等待 %d 秒", wait_for)
                await self._sleep_or_stop(wait_for)
            except Exception as exc:
                logger.error("Telethon 重连失败: %s（%.0f 秒后重试）", exc, backoff)
                await self._sleep_or_stop(backoff)
                backoff = min(backoff * 2, 120.0)

    async def _supervisor_loop(self) -> None:
        while not self._stop_event.is_set():
            await self._sleep_or_stop(self._reconnect_check_interval)
            if self._stop_event.is_set():
                break
            try:
                if not self._client.is_connected():
                    await self._reconnect_with_backoff()
            except SessionNotAuthorizedError as exc:
                logger.critical("Telethon Session 已失效，停止监听任务")
                self._stop_event.set()
                if self.on_fatal_error is not None:
                    self.on_fatal_error(exc)
                raise
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Telethon 连接监控循环出现异常")

    async def _compensation_loop(self) -> None:
        interval = max(30, int(self.config.compensation_scan_interval))
        while not self._stop_event.is_set():
            await self._sleep_or_stop(interval)
            if self._stop_event.is_set():
                break
            if self._client.is_connected():
                await self.compensate_all_channels()

    async def start(self) -> None:
        """Connect using existing session, validate allowlist, register NewMessage handler, and compensate."""
        if self._running:
            return
        self._stop_event.clear()

        self._client = self._client_factory(self.config)
        await self._client.connect()

        if not await self._client.is_user_authorized():
            session_file = self.config.session_file_path()
            await self._safe_disconnect()
            raise SessionNotAuthorizedError(
                f"Telethon Session 无效或未找到（{session_file}）。"
                "请先执行一次性授权命令：python auth_telethon.py"
            )

        self._allowed_channels = await self._resolve_channels()

        entities = [ch.entity for ch in self._allowed_channels.values()]
        event_builder = events.NewMessage(chats=entities)
        self._handler_ref = self.on_new_message_event
        self._client.add_event_handler(self._handler_ref, event_builder)

        # Run initial baseline or restart recovery compensation after attaching event handler
        # so messages arriving during compensation are deduplicated by SQLite unique constraint.
        await self.compensate_all_channels()

        self._supervisor_task = asyncio.create_task(
            self._supervisor_loop(), name="telethon-supervisor"
        )
        self._compensation_task = asyncio.create_task(
            self._compensation_loop(), name="telethon-compensation"
        )
        self._running = True
        logger.info("Telethon 公开频道监听已启动，白名单频道数=%d", len(self._allowed_channels))

    async def _safe_disconnect(self) -> None:
        if self._client is None:
            return
        try:
            if self._handler_ref is not None:
                self._client.remove_event_handler(self._handler_ref)
        except Exception:
            pass
        self._handler_ref = None
        try:
            await self._client.disconnect()
        except Exception:
            pass

    async def stop(self) -> None:
        self._stop_event.set()
        tasks = [t for t in (self._supervisor_task, self._compensation_task) if t is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._supervisor_task = None
        self._compensation_task = None
        await self._safe_disconnect()
        self._running = False
        logger.info("Telethon 监听模块已安全停止")
