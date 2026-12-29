"""Telegram document publisher with HTML escaping, caption limits, temp-file isolation, and FloodWait handling."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Union

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import FSInputFile

from storage import SubscriptionTask
from subscription_service import SubscriptionProcessResult, SubscriptionService

logger = logging.getLogger(__name__)

TELEGRAM_CAPTION_LIMIT = 1024
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_-]+")
ChatTarget = Union[int, str]


class EmptySubscriptionError(RuntimeError):
    """Raised when attempting to publish zero nodes."""


class PublishRetryableError(RuntimeError):
    """Transient Telegram API/network error eligible for retry."""


class PublishPermanentError(RuntimeError):
    """Permanent Telegram permission/request error that should not be retried."""


def build_filename(channel_title: str, channel_id: int, message_id: int) -> str:
    safe_channel = _SAFE_FILENAME_RE.sub("_", (channel_title or "").strip()).strip("_")
    if not safe_channel:
        safe_channel = str(abs(channel_id))
    safe_channel = safe_channel[:40]
    return f"nodes_{safe_channel}_{message_id}.txt"


def _format_processed_time(dt: Optional[datetime]) -> str:
    target = dt or datetime.now(timezone.utc)
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return target.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def build_channel_caption(
    *,
    channel_title: str,
    message_link: str,
    result: SubscriptionProcessResult,
    processed_at: Optional[datetime] = None,
    limit: int = TELEGRAM_CAPTION_LIMIT,
) -> str:
    """Build an HTML-escaped channel caption strictly within Telegram's 1024-char limit."""
    counts = result.protocol_counts
    ts_str = _format_processed_time(processed_at)
    safe_link = html.escape(message_link or "", quote=True)

    def _render(title_text: str, include_link_href: bool = True) -> str:
        safe_title = html.escape(title_text, quote=True)
        if message_link and include_link_href:
            link_line = f'来源消息：<a href="{safe_link}">点击查看原消息</a>'
        elif message_link:
            link_line = f"来源消息：{safe_link}"
        else:
            link_line = "来源消息：无"

        lines = [
            "<b>「自动订阅更新」</b>",
            f"来源频道：{safe_title}",
            link_line,
            f"原始订阅链接数：{result.total_urls}",
            f"下载成功数：{result.success_urls}",
            f"下载失败数：{result.failed_urls}",
            f"原始节点数量：{result.raw_node_count}",
            f"重复节点数量：{result.duplicate_node_count}",
            f"最终节点数量：{result.final_node_count}",
            f"VMess 数量：{counts.get('vmess', 0)}",
            f"VLESS 数量：{counts.get('vless', 0)}",
            f"SS 数量：{counts.get('ss', 0)}",
            f"SSR 数量：{counts.get('ssr', 0)}",
            f"Trojan 数量：{counts.get('trojan', 0)}",
            f"处理时间：{ts_str}",
        ]
        if result.truncated_by_node_limit:
            lines.append("<i>（已按单任务节点上限截断）</i>")
        return "\n".join(lines)

    raw_title = (channel_title or "未知频道").strip()
    caption = _render(raw_title)
    if len(caption) <= limit:
        return caption

    # Iteratively trim channel title until escaped HTML fits within limit.
    base_title = raw_title[:200]
    while len(base_title) > 1:
        base_title = base_title[:-5] if len(base_title) > 10 else base_title[:-1]
        caption = _render(f"{base_title}...")
        if len(caption) <= limit:
            return caption

    caption = _render("...", include_link_href=False)
    if len(caption) <= limit:
        return caption

    # Extreme fallback if even link text is unusually long.
    return _render("...", include_link_href=False).replace(safe_link, "...")[:limit]


def build_manual_preview_caption(
    result: SubscriptionProcessResult,
    *,
    max_preview: int = 5,
    limit: int = TELEGRAM_CAPTION_LIMIT,
) -> str:
    """Build an HTML-escaped manual preview caption respecting Telegram's 1024-char limit."""
    header = "✅ <b>节点预览：（可直接点击复制单个节点导入）</b>\n\n"
    footer = (
        f"<i>(共获取 {result.raw_node_count} 条，去重 {result.duplicate_node_count} 条，"
        f"最终 {result.final_node_count} 条，完整内容请查看本文档)</i>"
    )
    budget = limit - len(header) - len(footer) - 8
    chunks = []
    used = 0
    for node in result.renamed_nodes[:max_preview]:
        escaped = html.escape(node, quote=True)
        entry = f"<code>{escaped}</code>\n\n"
        if used + len(entry) <= budget:
            chunks.append(entry)
            used += len(entry)
        else:
            break
    caption = header + "".join(chunks) + footer
    return caption if len(caption) <= limit else (header + footer)[:limit]


class ChannelPublisher:
    """Publishes finalized subscription TXT files to the configured output Telegram channel."""

    def __init__(
        self,
        bot: Bot,
        output_channel_id: ChatTarget,
        temp_dir: str = "./data/tmp",
        *,
        max_send_retries: int = 3,
        failure_notify_enabled: bool = False,
        failure_notify_chat_id: Optional[ChatTarget] = None,
    ) -> None:
        self.bot = bot
        self.output_channel_id = output_channel_id
        self.temp_dir = Path(temp_dir)
        self.max_send_retries = max(1, max_send_retries)
        self.failure_notify_enabled = failure_notify_enabled
        self.failure_notify_chat_id = failure_notify_chat_id

    async def publish_result(
        self,
        task: SubscriptionTask,
        result: SubscriptionProcessResult,
        *,
        processed_at: Optional[datetime] = None,
    ) -> int:
        if result.final_node_count <= 0 or not result.renamed_nodes:
            raise EmptySubscriptionError("最终节点数量为 0，禁止发布空订阅文件")

        self.temp_dir.mkdir(parents=True, exist_ok=True)
        unique_name = f"task_{task.id}_{task.message_id}_{uuid.uuid4().hex}.txt"
        tmp_path = self.temp_dir / unique_name
        download_filename = build_filename(task.channel_title, task.channel_id, task.message_id)
        caption = build_channel_caption(
            channel_title=task.channel_title,
            message_link=task.message_link,
            result=result,
            processed_at=processed_at,
        )
        content = SubscriptionService.render_txt(result.renamed_nodes)

        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(content)
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass

            last_error: Optional[Exception] = None
            for attempt in range(1, self.max_send_retries + 1):
                try:
                    sent = await self.bot.send_document(
                        chat_id=self.output_channel_id,
                        document=FSInputFile(str(tmp_path), filename=download_filename),
                        caption=caption,
                        parse_mode="HTML",
                    )
                    sent_id = int(getattr(sent, "message_id", 0))
                    logger.info(
                        "已自动发布订阅文件: task_id=%s channel=%s nodes=%d telegram_msg_id=%s",
                        task.id,
                        self.output_channel_id,
                        result.final_node_count,
                        sent_id,
                    )
                    return sent_id
                except TelegramRetryAfter as exc:
                    wait_seconds = max(1, int(getattr(exc, "retry_after", 5))) + 1
                    last_error = exc
                    logger.warning(
                        "发布触发 Telegram FloodWait，等待 %d 秒（第 %d/%d 次）",
                        wait_seconds,
                        attempt,
                        self.max_send_retries,
                    )
                    if attempt < self.max_send_retries:
                        await asyncio.sleep(wait_seconds)
                except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError, TimeoutError) as exc:
                    last_error = exc
                    wait_seconds = min(30, 2 ** attempt)
                    logger.warning(
                        "发布遇到临时网络/服务端异常（第 %d/%d 次）: %s",
                        attempt,
                        self.max_send_retries,
                        type(exc).__name__,
                    )
                    if attempt < self.max_send_retries:
                        await asyncio.sleep(wait_seconds)
                except (TelegramForbiddenError, TelegramBadRequest, TelegramUnauthorizedError) as exc:
                    raise PublishPermanentError(
                        f"Telegram 拒绝发布（{type(exc).__name__}）: {exc}"
                    ) from exc

            raise PublishRetryableError(
                f"发布文件连续失败 {self.max_send_retries} 次: {last_error}"
            )
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                logger.warning("清理临时文件失败: %s", tmp_path.name)

    async def send_failure_notification(self, task: SubscriptionTask, error_reason: str) -> None:
        if not self.failure_notify_enabled or not self.failure_notify_chat_id:
            return
        safe_title = html.escape(task.channel_title or str(task.channel_id), quote=True)
        safe_link = html.escape(task.message_link or "", quote=True)
        safe_reason = html.escape((error_reason or "")[:300], quote=True)
        text = (
            "⚠️ <b>自动订阅任务最终失败</b>\n"
            f"任务 ID：<code>{task.id}</code>\n"
            f"来源频道：{safe_title}\n"
            f"消息 ID：<code>{task.message_id}</code>\n"
            + (f'来源消息：<a href="{safe_link}">点击查看</a>\n' if safe_link else "")
            + f"原因：{safe_reason}"
        )
        try:
            await self.bot.send_message(
                chat_id=self.failure_notify_chat_id,
                text=text,
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.warning("发送失败通知异常: %s", type(exc).__name__)
