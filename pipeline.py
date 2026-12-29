"""Bounded concurrent task pipeline bridging SQLite queue, SubscriptionService, and ChannelPublisher."""

from __future__ import annotations

import asyncio
import logging
from typing import List, Optional, Set, Tuple

from config import AppConfig
from publisher import (
    ChannelPublisher,
    EmptySubscriptionError,
)
from storage import Storage, SubscriptionTask
from subscription_service import SubscriptionService

logger = logging.getLogger(__name__)


class SubscriptionPipeline:
    """Consumes queued tasks from SQLite with bounded concurrency and crash recovery."""

    def __init__(
        self,
        config: AppConfig,
        storage: Storage,
        subscription_service: SubscriptionService,
        publisher: ChannelPublisher,
        *,
        poll_interval: float = 2.0,
    ) -> None:
        self.config = config
        self.storage = storage
        self.subscription_service = subscription_service
        self.publisher = publisher
        self.poll_interval = poll_interval

        self._stop_event = asyncio.Event()
        self._wakeup_event = asyncio.Event()
        self._workers: List[asyncio.Task[None]] = []
        self._active_messages: Set[Tuple[int, int]] = set()
        self._active_lock = asyncio.Lock()
        self._running = False

    def notify_new_task(self) -> None:
        self._wakeup_event.set()

    async def start(self) -> int:
        if self._running:
            return 0
        self._stop_event.clear()
        recovered = await self.storage.recover_interrupted_tasks()
        if recovered:
            logger.info("启动恢复：已将 %d 个上次中断的 processing 任务重置为 pending", recovered)

        worker_count = max(1, int(self.config.max_concurrent_jobs))
        self._workers = [
            asyncio.create_task(self._worker_loop(i + 1), name=f"sub-worker-{i + 1}")
            for i in range(worker_count)
        ]
        self._running = True
        self._wakeup_event.set()
        logger.info("任务调度流水线已启动，并发工作协程数=%d", worker_count)
        return recovered

    async def stop(self) -> None:
        self._stop_event.set()
        self._wakeup_event.set()
        if self._workers:
            for worker in self._workers:
                worker.cancel()
            await asyncio.gather(*self._workers, return_exceptions=True)
            self._workers.clear()
        self._running = False
        logger.info("任务调度流水线已安全停止")

    async def _worker_loop(self, worker_idx: int) -> None:
        while not self._stop_event.is_set():
            try:
                task = await self.storage.claim_next_task()
                if task is None:
                    self._wakeup_event.clear()
                    try:
                        await asyncio.wait_for(
                            self._wakeup_event.wait(),
                            timeout=self.poll_interval,
                        )
                    except asyncio.TimeoutError:
                        pass
                    continue
                await self.process_one_task(task)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("工作协程 #%d 出现未捕获异常", worker_idx)
                await asyncio.sleep(1.0)

    async def process_one_task(self, task: SubscriptionTask) -> str:
        """Process a claimed task end-to-end and return its resulting status."""
        msg_key = (task.channel_id, task.message_id)
        async with self._active_lock:
            if msg_key in self._active_messages:
                logger.warning("检测到同消息并发冲突，跳过重复执行: %s", msg_key)
                return task.status
            self._active_messages.add(msg_key)

        try:
            logger.info(
                "开始处理任务: task_id=%s channel=%s msg_id=%s urls=%d retry=%d/%d",
                task.id,
                task.channel_title,
                task.message_id,
                len(task.urls),
                task.retry_count,
                task.max_retries,
            )
            result = await self.subscription_service.process_urls(task.urls)

            partial_stats = {
                "success_url_count": result.success_urls,
                "failed_url_count": result.failed_urls,
                "raw_node_count": result.raw_node_count,
                "duplicate_node_count": result.duplicate_node_count,
                "node_count": result.final_node_count,
                "protocol_counts": result.protocol_counts,
            }

            if result.final_node_count == 0:
                reason = "; ".join(result.errors[:3]) or "所有订阅链接均未提取出有效节点"
                status = await self.storage.mark_task_retry_or_failed(
                    task.id,
                    reason,
                    retryable=result.retryable_failures,
                    base_delay=self.config.retry_base_delay,
                    max_delay=self.config.retry_max_delay,
                    partial_stats=partial_stats,
                )
                logger.warning(
                    "任务无有效节点（不发布空文件）: task_id=%s -> status=%s reason=%s",
                    task.id,
                    status,
                    reason,
                )
                if status == "failed":
                    await self.publisher.send_failure_notification(task, reason)
                return status

            already_done = await self.storage.get_succeeded_profile_ids(task.id)
            try:
                outcome = await self.publisher.publish_to_profiles(
                    task,
                    result,
                    skip_profile_ids=sorted(already_done),
                )
            except EmptySubscriptionError as exc:
                status = await self.storage.mark_task_retry_or_failed(
                    task.id,
                    str(exc),
                    retryable=False,
                    base_delay=self.config.retry_base_delay,
                    max_delay=self.config.retry_max_delay,
                    partial_stats=partial_stats,
                )
                if status == "failed":
                    await self.publisher.send_failure_notification(task, str(exc))
                return status

            for pub in outcome.results:
                await self.storage.record_task_publication(
                    task_id=task.id,
                    profile_id=pub.profile_id,
                    channel_id=pub.channel_id,
                    status="succeeded" if pub.succeeded else "failed",
                    published_message_id=pub.published_message_id,
                    error_reason=pub.error_reason,
                )

            if not outcome.all_succeeded:
                reason = outcome.error_summary or "部分发布版本发送失败"
                status = await self.storage.mark_task_retry_or_failed(
                    task.id,
                    reason,
                    retryable=outcome.any_retryable,
                    base_delay=self.config.retry_base_delay,
                    max_delay=self.config.retry_max_delay,
                    partial_stats=partial_stats,
                )
                logger.warning(
                    "任务部分或全部版本发布失败: task_id=%s -> status=%s reason=%s",
                    task.id,
                    status,
                    reason,
                )
                if status == "failed":
                    await self.publisher.send_failure_notification(task, reason)
                return status

            first_msg_id = outcome.first_published_message_id
            if first_msg_id is None and already_done:
                existing_pubs = await self.storage.get_task_publications(task.id)
                for pub in existing_pubs:
                    if pub.status == "succeeded" and pub.published_message_id is not None:
                        first_msg_id = pub.published_message_id
                        break

            await self.storage.mark_task_succeeded(
                task.id,
                success_url_count=result.success_urls,
                failed_url_count=result.failed_urls,
                raw_node_count=result.raw_node_count,
                duplicate_node_count=result.duplicate_node_count,
                node_count=result.final_node_count,
                protocol_counts=result.protocol_counts,
                node_records=result.node_records,
                published_message_id=first_msg_id,
            )
            logger.info(
                "任务处理成功: task_id=%s nodes=%d (raw=%d dup=%d) profiles_sent=%d skipped=%d first_msg_id=%s",
                task.id,
                result.final_node_count,
                result.raw_node_count,
                result.duplicate_node_count,
                len(outcome.results),
                len(outcome.skipped_profile_ids),
                first_msg_id,
            )
            return "succeeded"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = f"任务执行未预期异常: {type(exc).__name__}: {exc}"
            logger.exception("任务 %s 执行失败", task.id)
            status = await self.storage.mark_task_retry_or_failed(
                task.id,
                reason,
                retryable=True,
                base_delay=self.config.retry_base_delay,
                max_delay=self.config.retry_max_delay,
            )
            if status == "failed":
                await self.publisher.send_failure_notification(task, reason)
            return status
        finally:
            async with self._active_lock:
                self._active_messages.discard(msg_key)
