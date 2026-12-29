"""Main entry point orchestrating Telethon listener, SQLite pipeline, and aiogram Bot on one asyncio loop."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import signal
import sys
import uuid
from pathlib import Path
from typing import Dict, Optional, Union

from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import FSInputFile

from channel_monitor import ChannelConfigError, ChannelMonitor, SessionNotAuthorizedError
from config import AppConfig, ConfigError
from logging_utils import setup_logging
from pipeline import SubscriptionPipeline
from publish_profiles import PublishButton, build_callback_registry
from publisher import ChannelPublisher, build_manual_preview_caption
from storage import Storage
from subscription_extractor import SubscriptionExtractor
from subscription_service import SubscriptionService
from web_channel_monitor import WebChannelMonitor
from worker_client import WorkerClient

logger = logging.getLogger(__name__)


def build_callback_router(callback_registry: Dict[str, PublishButton]) -> Router:
    """Build aiogram Router handling popup alerts for profile text buttons (pbtn:*)."""
    router = Router(name="profile_button_callback_router")

    @router.callback_query(F.data.startswith("pbtn:"))
    async def handle_profile_button(callback: types.CallbackQuery) -> None:
        btn = callback_registry.get(callback.data or "")
        if btn is None:
            await callback.answer("按钮内容已更新或已失效。", show_alert=False)
            return
        popup_text = (btn.alert_text or btn.text).strip()[:200]
        await callback.answer(popup_text, show_alert=btn.show_alert)

    return router


def build_router(
    config: AppConfig,
    extractor: SubscriptionExtractor,
    subscription_service: SubscriptionService,
) -> Router:
    """Build aiogram Router preserving legacy manual /start and subscription link handling."""
    router = Router(name="manual_subscription_router")
    temp_dir = Path(config.temp_dir)

    @router.message(CommandStart(), F.chat.type != "channel")
    async def cmd_start(message: types.Message) -> None:
        await message.answer(
            "👋 发送给我一个或多个节点订阅链接，我帮你提取前 5 条预览，并生成完整节点的 TXT 导入文件！"
        )

    @router.message(F.chat.type != "channel", F.text | F.caption)
    async def handle_sub_link(message: types.Message) -> None:
        urls = extractor.extract_from_message(message)
        if not urls:
            return

        processing_msg = await message.reply("⏳ 正在下载并解析订阅包，请稍候...")
        tmp_path: Optional[Path] = None

        try:
            result = await subscription_service.process_urls(urls)
            if result.final_node_count == 0 or not result.renamed_nodes:
                detail = "; ".join(result.errors[:2]) or "未提取到有效节点"
                await processing_msg.edit_text(
                    f"❌ 解析失败：{html.escape(detail, quote=True)}"
                )
                return

            temp_dir.mkdir(parents=True, exist_ok=True)
            user_id = getattr(getattr(message, "from_user", None), "id", 0)
            tmp_path = temp_dir / f"manual_{user_id}_{uuid.uuid4().hex}.txt"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(SubscriptionService.render_txt(result.renamed_nodes))
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass

            caption_text = build_manual_preview_caption(result, max_preview=5)
            await message.reply_document(
                FSInputFile(str(tmp_path), filename="my_sub.txt"),
                caption=caption_text,
                parse_mode="HTML",
            )
            await processing_msg.delete()
        except Exception as exc:
            logger.exception("手动订阅处理失败")
            try:
                await processing_msg.edit_text(
                    f"⚠️ 生成或发送文件时出现问题: {html.escape(type(exc).__name__, quote=True)}"
                )
            except Exception:
                pass
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    logger.warning("清理手动任务临时文件失败: %s", tmp_path.name)

    return router


class Application:
    """Coordinates all services within a single shared asyncio event loop."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.storage = Storage(config.database_path)
        self.extractor = SubscriptionExtractor(
            domain_whitelist=config.subscription_domain_whitelist,
            domain_blacklist=config.subscription_domain_blacklist,
            url_exclude_patterns=config.subscription_url_exclude_patterns,
        )
        self.worker_client = WorkerClient(
            worker_url=config.cf_worker_url,
            worker_secret=config.cf_worker_secret,
            timeout=config.request_timeout,
            max_response_size=config.effective_max_response_size,
        )
        self.subscription_service = SubscriptionService(
            worker_client=self.worker_client,
            custom_suffix=config.custom_suffix,
            max_nodes_per_task=config.max_nodes_per_task,
        )
        self.bot = Bot(
            token=config.bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self.dp = Dispatcher()
        if config.enable_manual_bot:
            self.dp.include_router(
                build_router(config, self.extractor, self.subscription_service)
            )
        publish_profiles = (
            config.load_publish_profiles() if config.enable_channel_monitor else ()
        )
        self.callback_registry: Dict[str, PublishButton] = build_callback_registry(
            publish_profiles
        )
        if self.callback_registry:
            self.dp.include_router(build_callback_router(self.callback_registry))
        self.publisher = ChannelPublisher(
            bot=self.bot,
            output_channel_id=config.output_channel_id or "",
            temp_dir=config.temp_dir,
            profiles=publish_profiles or None,
            max_send_retries=max(1, config.max_retries),
            failure_notify_enabled=config.failure_notify_enabled,
            failure_notify_chat_id=config.failure_notify_chat_id,
        )
        self.pipeline = SubscriptionPipeline(
            config=config,
            storage=self.storage,
            subscription_service=self.subscription_service,
            publisher=self.publisher,
        )
        self._fatal_error: Optional[BaseException] = None
        self.monitor: Optional[Union[ChannelMonitor, WebChannelMonitor]] = None
        if config.enable_channel_monitor:
            if config.monitor_mode == "web":
                self.monitor = WebChannelMonitor(
                    config=config,
                    storage=self.storage,
                    extractor=self.extractor,
                    on_task_enqueued=self.pipeline.notify_new_task,
                )
            else:
                self.monitor = ChannelMonitor(
                    config=config,
                    storage=self.storage,
                    extractor=self.extractor,
                    on_task_enqueued=self.pipeline.notify_new_task,
                    on_fatal_error=self._handle_fatal_error,
                )
        self._shutdown_event = asyncio.Event()

    def _handle_fatal_error(self, exc: BaseException) -> None:
        self._fatal_error = exc
        self._shutdown_event.set()

    def request_shutdown(self) -> None:
        self._shutdown_event.set()

    async def start(self) -> None:
        await self.storage.init()
        await self.worker_client.start()
        if self.config.enable_channel_monitor:
            for p in self.publisher.profiles:
                flat_buttons = [btn for row in p.buttons for btn in row]
                text_cnt = sum(1 for b in flat_buttons if b.button_type == "text")
                copy_cnt = sum(1 for b in flat_buttons if b.button_type == "copy")
                url_cnt = sum(1 for b in flat_buttons if b.button_type == "url")
                logger.info(
                    "已加载发布版本: id=%s name=%s channels=%s prefix=%s buttons=%d(text=%d,copy=%d,url=%d)",
                    p.id,
                    p.name,
                    list(p.channel_ids),
                    p.filename_prefix,
                    len(flat_buttons),
                    text_cnt,
                    copy_cnt,
                    url_cnt,
                )
            await self.pipeline.start()
            assert self.monitor is not None
            await self.monitor.start()
            logger.info("频道采集模式已启动: MONITOR_MODE=%s", self.config.monitor_mode)
        logger.info("系统核心组件已启动完成")

    async def shutdown(self) -> None:
        logger.info("正在优雅关闭系统各模块...")
        if self.monitor is not None:
            await self.monitor.stop()
        if self.config.enable_channel_monitor:
            await self.pipeline.stop()
        await self.worker_client.close()
        await self.bot.session.close()
        await self.storage.close()
        logger.info("系统已完全关闭")

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_shutdown)
            except NotImplementedError:
                pass

        polling_task: Optional[asyncio.Task[None]] = None
        shutdown_waiter: Optional[asyncio.Task[bool]] = None
        try:
            await self.start()
            shutdown_waiter = asyncio.create_task(
                self._shutdown_event.wait(), name="shutdown-waiter"
            )
            wait_tasks = [shutdown_waiter]

            need_polling = self.config.enable_manual_bot or bool(self.callback_registry)
            if need_polling:
                polling_task = asyncio.create_task(
                    self.dp.start_polling(
                        self.bot,
                        handle_signals=False,
                        allowed_updates=self.dp.resolve_used_update_types(),
                    ),
                    name="aiogram-polling",
                )
                wait_tasks.append(polling_task)
                logger.info(
                    "aiogram Bot 轮询已启动（manual_bot=%s, text_callbacks=%d）",
                    self.config.enable_manual_bot,
                    len(self.callback_registry),
                )

            done, _pending = await asyncio.wait(
                wait_tasks, return_when=asyncio.FIRST_COMPLETED
            )
            if polling_task in done and not polling_task.cancelled():
                exc = polling_task.exception()
                if exc is not None:
                    logger.error("aiogram 轮询异常退出: %s", exc)
                    raise exc
        finally:
            if polling_task is not None and not polling_task.done():
                polling_task.cancel()
                await asyncio.gather(polling_task, return_exceptions=True)
            if shutdown_waiter is not None and not shutdown_waiter.done():
                shutdown_waiter.cancel()
                await asyncio.gather(shutdown_waiter, return_exceptions=True)
            await self.shutdown()
        if self._fatal_error is not None:
            raise self._fatal_error


async def main() -> int:
    try:
        config = AppConfig.from_env(load_dotenv_file=True)
    except ConfigError as exc:
        print(f"❌ 配置加载失败: {exc}", file=sys.stderr)
        return 1

    setup_logging(
        level=config.log_level,
        log_file=config.log_file,
        secrets=config.secrets_for_redaction(),
    )

    try:
        config.validate_for_runtime()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1

    if not config.enable_channel_monitor and not config.enable_manual_bot:
        logger.error("ENABLE_CHANNEL_MONITOR 与 ENABLE_MANUAL_BOT 不能同时为 false")
        return 1

    app = Application(config)
    try:
        await app.run()
        return 0
    except (SessionNotAuthorizedError, ChannelConfigError) as exc:
        logger.critical("%s", exc)
        return 2
    except KeyboardInterrupt:
        logger.info("收到中断信号，已退出")
        return 0
    except Exception:
        logger.exception("主程序运行出现致命异常")
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
