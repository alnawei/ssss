"""Telegram document publisher with multi-profile captions, inline buttons, HTML escaping, temp-file isolation, and FloodWait handling."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import string
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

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

from publish_profiles import PublishProfile, build_inline_keyboard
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


@dataclass(frozen=True)
class ProfilePublishResult:
    profile_id: str
    channel_id: ChatTarget
    succeeded: bool
    published_message_id: Optional[int] = None
    error_reason: Optional[str] = None
    retryable: bool = False


@dataclass(frozen=True)
class MultiPublishOutcome:
    results: Tuple[ProfilePublishResult, ...] = ()
    skipped_profile_ids: Tuple[str, ...] = ()

    @property
    def failed_results(self) -> Tuple[ProfilePublishResult, ...]:
        return tuple(r for r in self.results if not r.succeeded)

    @property
    def all_succeeded(self) -> bool:
        return len(self.failed_results) == 0

    @property
    def any_retryable(self) -> bool:
        return any(r.retryable for r in self.failed_results)

    @property
    def first_published_message_id(self) -> Optional[int]:
        for r in self.results:
            if r.succeeded and r.published_message_id is not None:
                return r.published_message_id
        return None

    @property
    def error_summary(self) -> str:
        return "; ".join(
            f"[{r.profile_id}] {r.error_reason or '发布失败'}"
            for r in self.failed_results[:5]
        )


def build_filename(
    channel_title: str,
    channel_id: int,
    message_id: int,
    *,
    filename_prefix: str = "nodes",
) -> str:
    safe_prefix = _SAFE_FILENAME_RE.sub("_", (filename_prefix or "").strip()).strip("_") or "nodes"
    safe_prefix = safe_prefix[:30]
    safe_channel = _SAFE_FILENAME_RE.sub("_", (channel_title or "").strip()).strip("_")
    if not safe_channel:
        safe_channel = str(abs(channel_id))
    safe_channel = safe_channel[:40]
    return f"{safe_prefix}_{safe_channel}_{message_id}.txt"


def _format_processed_time(dt: Optional[datetime]) -> str:
    target = dt or datetime.now(timezone.utc)
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return target.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _safe_render_template(template: str, context: Dict[str, str]) -> str:
    """Render plain-text template escaping both literals and placeholder values for HTML parse_mode."""
    formatter = string.Formatter()
    parts: List[str] = []
    for literal, field_name, _format_spec, _conversion in formatter.parse(template):
        if literal:
            parts.append(html.escape(literal, quote=False))
        if field_name is not None:
            if field_name in context:
                parts.append(html.escape(str(context[field_name]), quote=True))
            else:
                parts.append(html.escape("{" + field_name + "}", quote=False))
    return "".join(parts)


def _trim_escaped_plain_text(raw_text: str, limit: int) -> str:
    """Trim plain text iteratively until its HTML-escaped form fits within limit."""
    if len(html.escape(raw_text, quote=False)) <= limit:
        return html.escape(raw_text, quote=False)
    if limit <= 3:
        return "." * max(0, limit)
    trimmed = raw_text[:limit]
    while trimmed:
        candidate = html.escape(f"{trimmed}...", quote=False)
        if len(candidate) <= limit:
            return candidate
        step = 10 if len(trimmed) > 30 else 1
        trimmed = trimmed[:-step]
    return "..."


def build_channel_caption(
    *,
    channel_title: str,
    message_link: str,
    result: SubscriptionProcessResult,
    processed_at: Optional[datetime] = None,
    profile: Optional[PublishProfile] = None,
    limit: int = TELEGRAM_CAPTION_LIMIT,
) -> str:
    """Build an HTML-escaped channel caption strictly within Telegram's 1024-char limit."""
    counts = result.protocol_counts
    ts_str = _format_processed_time(processed_at)
    raw_title = (channel_title or "未知频道").strip()
    safe_link = html.escape(message_link or "", quote=True)

    # Custom plain-text template mode
    if profile is not None and profile.caption_template.strip():
        def _build_ctx(title_val: str) -> Dict[str, str]:
            return {
                "profile_id": profile.id,
                "profile_name": profile.name,
                "channel_title": title_val,
                "message_link": message_link or "无",
                "total_urls": str(result.total_urls),
                "success_urls": str(result.success_urls),
                "failed_urls": str(result.failed_urls),
                "raw_node_count": str(result.raw_node_count),
                "duplicate_node_count": str(result.duplicate_node_count),
                "final_node_count": str(result.final_node_count),
                "vmess": str(counts.get("vmess", 0)),
                "vless": str(counts.get("vless", 0)),
                "ss": str(counts.get("ss", 0)),
                "ssr": str(counts.get("ssr", 0)),
                "trojan": str(counts.get("trojan", 0)),
                "processed_at": ts_str,
            }

        rendered = _safe_render_template(profile.caption_template, _build_ctx(raw_title))
        if len(rendered) <= limit:
            return rendered

        # First try trimming channel_title
        base_title = raw_title[:200]
        while len(base_title) > 1:
            base_title = base_title[:-5] if len(base_title) > 10 else base_title[:-1]
            candidate = _safe_render_template(
                profile.caption_template, _build_ctx(f"{base_title}...")
            )
            if len(candidate) <= limit:
                return candidate

        # Fallback: unescape back isn't needed; re-render plain string and safely escape.
        plain_fallback = profile.caption_template
        for k, v in _build_ctx("...").items():
            plain_fallback = plain_fallback.replace("{" + k + "}", v)
        return _trim_escaped_plain_text(plain_fallback, limit)

    title_str = profile.caption_title if profile is not None else "「自动订阅更新」"
    header_raw = profile.caption_header.strip() if profile is not None else ""
    footer_raw = profile.caption_footer.strip() if profile is not None else ""
    include_stats = profile.include_stats if profile is not None else True

    def _render(
        title_val: str,
        header_val: str,
        footer_val: str,
        *,
        include_link_href: bool = True,
    ) -> str:
        sections: List[str] = []
        if title_str:
            sections.append(f"<b>{html.escape(title_str, quote=True)}</b>")
        if header_val:
            sections.append(html.escape(header_val, quote=False))

        if include_stats:
            safe_title = html.escape(title_val, quote=True)
            if message_link and include_link_href:
                link_line = f'来源消息：<a href="{safe_link}">点击查看原消息</a>'
            elif message_link:
                link_line = f"来源消息：{safe_link}"
            else:
                link_line = "来源消息：无"

            lines = [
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
            sections.append("\n".join(lines))

        if footer_val:
            sections.append(html.escape(footer_val, quote=False))
        return "\n".join(sections)

    caption = _render(raw_title, header_raw, footer_raw)
    if len(caption) <= limit:
        return caption

    # 1. Trim channel title
    cur_title = raw_title[:200]
    while include_stats and len(cur_title) > 1:
        cur_title = cur_title[:-5] if len(cur_title) > 10 else cur_title[:-1]
        caption = _render(f"{cur_title}...", header_raw, footer_raw)
        if len(caption) <= limit:
            return caption

    # 2. Trim footer
    cur_footer = footer_raw
    while len(cur_footer) > 1:
        step = 15 if len(cur_footer) > 40 else 1
        cur_footer = cur_footer[:-step]
        caption = _render("...", header_raw, f"{cur_footer}..." if cur_footer else "")
        if len(caption) <= limit:
            return caption
    caption = _render("...", header_raw, "")
    if len(caption) <= limit:
        return caption

    # 3. Trim header
    cur_header = header_raw
    while len(cur_header) > 1:
        step = 15 if len(cur_header) > 40 else 1
        cur_header = cur_header[:-step]
        caption = _render("...", f"{cur_header}..." if cur_header else "", "")
        if len(caption) <= limit:
            return caption
    caption = _render("...", "", "")
    if len(caption) <= limit:
        return caption

    # 4. Drop link href if still exceeding limit
    caption = _render("...", "", "", include_link_href=False)
    if len(caption) <= limit:
        return caption

    return _trim_escaped_plain_text(f"{title_str}\n{header_raw}", limit)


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
    """Publishes finalized subscription TXT files to one or multiple independent publish profiles."""

    def __init__(
        self,
        bot: Bot,
        output_channel_id: ChatTarget = "",
        temp_dir: str = "./data/tmp",
        *,
        profiles: Optional[Sequence[PublishProfile]] = None,
        max_send_retries: int = 3,
        failure_notify_enabled: bool = False,
        failure_notify_chat_id: Optional[ChatTarget] = None,
    ) -> None:
        self.bot = bot
        if profiles:
            self.profiles: Tuple[PublishProfile, ...] = tuple(profiles)
            self.output_channel_id: ChatTarget = (
                output_channel_id if str(output_channel_id).strip() else self.profiles[0].channel_id
            )
        else:
            self.output_channel_id = output_channel_id
            self.profiles = (PublishProfile.default_for_channel(output_channel_id),)
        self.temp_dir = Path(temp_dir)
        self.max_send_retries = max(1, max_send_retries)
        self.failure_notify_enabled = failure_notify_enabled
        self.failure_notify_chat_id = failure_notify_chat_id

    async def _send_profile_document(
        self,
        *,
        task: SubscriptionTask,
        result: SubscriptionProcessResult,
        profile: PublishProfile,
        content: str,
        target_channel_id: Optional[ChatTarget] = None,
        delivery_key: Optional[str] = None,
        processed_at: Optional[datetime] = None,
    ) -> int:
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        chat_id = (
            target_channel_id
            if target_channel_id is not None
            else profile.channel_id
        )
        key_label = delivery_key or profile.id
        safe_key = _SAFE_FILENAME_RE.sub("_", key_label).strip("_") or profile.id
        unique_name = f"task_{task.id}_{safe_key}_{task.message_id}_{uuid.uuid4().hex}.txt"
        tmp_path = self.temp_dir / unique_name
        download_filename = build_filename(
            task.channel_title,
            task.channel_id,
            task.message_id,
            filename_prefix=profile.filename_prefix,
        )
        caption = build_channel_caption(
            channel_title=task.channel_title,
            message_link=task.message_link,
            result=result,
            processed_at=processed_at,
            profile=profile,
        )
        reply_markup = build_inline_keyboard(profile.buttons)

        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(content)
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass

            send_kwargs = {
                "chat_id": chat_id,
                "document": FSInputFile(str(tmp_path), filename=download_filename),
                "caption": caption,
                "parse_mode": "HTML",
            }
            if reply_markup is not None:
                send_kwargs["reply_markup"] = reply_markup

            last_error: Optional[Exception] = None
            for attempt in range(1, self.max_send_retries + 1):
                try:
                    sent = await self.bot.send_document(**send_kwargs)
                    sent_id = int(getattr(sent, "message_id", 0))
                    logger.info(
                        "已自动发布订阅文件: task_id=%s target=%s channel=%s nodes=%d telegram_msg_id=%s",
                        task.id,
                        key_label,
                        chat_id,
                        result.final_node_count,
                        sent_id,
                    )
                    return sent_id
                except TelegramRetryAfter as exc:
                    wait_seconds = max(1, int(getattr(exc, "retry_after", 5))) + 1
                    last_error = exc
                    logger.warning(
                        "发布触发 Telegram FloodWait (target=%s)，等待 %d 秒（第 %d/%d 次）",
                        key_label,
                        wait_seconds,
                        attempt,
                        self.max_send_retries,
                    )
                    if attempt < self.max_send_retries:
                        await asyncio.sleep(wait_seconds)
                except (
                    TelegramNetworkError,
                    TelegramServerError,
                    asyncio.TimeoutError,
                    TimeoutError,
                ) as exc:
                    last_error = exc
                    wait_seconds = min(30, 2 ** attempt)
                    logger.warning(
                        "发布遇到临时网络/服务端异常 (target=%s, 第 %d/%d 次): %s",
                        key_label,
                        attempt,
                        self.max_send_retries,
                        type(exc).__name__,
                    )
                    if attempt < self.max_send_retries:
                        await asyncio.sleep(wait_seconds)
                except (
                    TelegramForbiddenError,
                    TelegramBadRequest,
                    TelegramUnauthorizedError,
                ) as exc:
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

    async def publish_result(
        self,
        task: SubscriptionTask,
        result: SubscriptionProcessResult,
        *,
        profile: Optional[PublishProfile] = None,
        processed_at: Optional[datetime] = None,
    ) -> int:
        if result.final_node_count <= 0 or not result.renamed_nodes:
            raise EmptySubscriptionError("最终节点数量为 0，禁止发布空订阅文件")
        target_profile = profile or self.profiles[0]
        content = SubscriptionService.render_txt(result.renamed_nodes)
        return await self._send_profile_document(
            task=task,
            result=result,
            profile=target_profile,
            content=content,
            processed_at=processed_at,
        )

    async def publish_to_profiles(
        self,
        task: SubscriptionTask,
        result: SubscriptionProcessResult,
        *,
        skip_profile_ids: Sequence[str] = (),
        processed_at: Optional[datetime] = None,
    ) -> MultiPublishOutcome:
        if result.final_node_count <= 0 or not result.renamed_nodes:
            raise EmptySubscriptionError("最终节点数量为 0，禁止发布空订阅文件")

        content = SubscriptionService.render_txt(result.renamed_nodes)
        skip_set = set(skip_profile_ids)
        outcomes: List[ProfilePublishResult] = []
        skipped: List[str] = []

        for profile in self.profiles:
            for delivery_key, target_chat_id in profile.delivery_targets():
                if delivery_key in skip_set:
                    skipped.append(delivery_key)
                    continue
                try:
                    sent_id = await self._send_profile_document(
                        task=task,
                        result=result,
                        profile=profile,
                        content=content,
                        target_channel_id=target_chat_id,
                        delivery_key=delivery_key,
                        processed_at=processed_at,
                    )
                    outcomes.append(
                        ProfilePublishResult(
                            profile_id=delivery_key,
                            channel_id=target_chat_id,
                            succeeded=True,
                            published_message_id=sent_id,
                        )
                    )
                except PublishPermanentError as exc:
                    logger.error(
                        "目标 %s 发布永久失败 (task_id=%s): %s",
                        delivery_key,
                        task.id,
                        exc,
                    )
                    outcomes.append(
                        ProfilePublishResult(
                            profile_id=delivery_key,
                            channel_id=target_chat_id,
                            succeeded=False,
                            error_reason=str(exc),
                            retryable=False,
                        )
                    )
                except PublishRetryableError as exc:
                    logger.warning(
                        "目标 %s 发布临时失败 (task_id=%s): %s",
                        delivery_key,
                        task.id,
                        exc,
                    )
                    outcomes.append(
                        ProfilePublishResult(
                            profile_id=delivery_key,
                            channel_id=target_chat_id,
                            succeeded=False,
                            error_reason=str(exc),
                            retryable=True,
                        )
                    )

        return MultiPublishOutcome(
            results=tuple(outcomes),
            skipped_profile_ids=tuple(skipped),
        )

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
