"""Unified subscription fetch, parse, merge, deduplicate, rename, and TXT generation service."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Protocol, Sequence, Set, Tuple

from logging_utils import redact_url
from node_parser import SUPPORTED_PROTOCOLS, parse_subscription
from node_renamer import rename_node
from worker_client import WorkerError, WorkerPermanentError, WorkerRetryableError

logger = logging.getLogger(__name__)


class SubscriptionFetcher(Protocol):
    async def fetch_subscription(self, target_url: str) -> str:
        ...


@dataclass
class SourceFetchOutcome:
    url_redacted: str
    success: bool
    node_count: int = 0
    invalid_node_count: int = 0
    format_detected: str = "unknown"
    error_reason: Optional[str] = None
    retryable: bool = False


@dataclass
class SubscriptionProcessResult:
    total_urls: int = 0
    success_urls: int = 0
    failed_urls: int = 0
    retryable_failures: bool = False
    raw_node_count: int = 0
    invalid_node_count: int = 0
    duplicate_node_count: int = 0
    final_node_count: int = 0
    protocol_counts: Dict[str, int] = field(
        default_factory=lambda: {proto: 0 for proto in SUPPORTED_PROTOCOLS}
    )
    renamed_nodes: List[str] = field(default_factory=list)
    # (fingerprint, protocol, region_label)
    node_records: List[Tuple[str, str, str]] = field(default_factory=list)
    outcomes: List[SourceFetchOutcome] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    truncated_by_node_limit: bool = False


class SubscriptionService:
    """Shared service used by both automated channel pipeline and manual Bot commands."""

    def __init__(
        self,
        worker_client: SubscriptionFetcher,
        custom_suffix: str = "",
        max_nodes_per_task: int = 5000,
    ) -> None:
        self.worker_client = worker_client
        self.custom_suffix = custom_suffix
        self.max_nodes_per_task = max_nodes_per_task

    async def process_urls(
        self,
        urls: Sequence[str],
        custom_suffix: Optional[str] = None,
    ) -> SubscriptionProcessResult:
        suffix = self.custom_suffix if custom_suffix is None else custom_suffix
        result = SubscriptionProcessResult(total_urls=len(urls))
        seen_fingerprints: Set[str] = set()

        for url in urls:
            redacted = redact_url(url)
            try:
                raw_text = await self.worker_client.fetch_subscription(url)
            except WorkerRetryableError as exc:
                result.failed_urls += 1
                result.retryable_failures = True
                reason = f"{redacted}: {exc}"
                result.errors.append(reason)
                result.outcomes.append(
                    SourceFetchOutcome(
                        url_redacted=redacted,
                        success=False,
                        error_reason=str(exc),
                        retryable=True,
                    )
                )
                logger.warning("订阅源下载失败（可重试）%s: %s", redacted, exc)
                continue
            except (WorkerPermanentError, WorkerError) as exc:
                result.failed_urls += 1
                reason = f"{redacted}: {exc}"
                result.errors.append(reason)
                result.outcomes.append(
                    SourceFetchOutcome(
                        url_redacted=redacted,
                        success=False,
                        error_reason=str(exc),
                        retryable=False,
                    )
                )
                logger.warning("订阅源下载失败（永久）%s: %s", redacted, exc)
                continue
            except Exception as exc:
                result.failed_urls += 1
                result.retryable_failures = True
                reason = f"{redacted}: 未预期异常 ({type(exc).__name__})"
                result.errors.append(reason)
                result.outcomes.append(
                    SourceFetchOutcome(
                        url_redacted=redacted,
                        success=False,
                        error_reason=str(exc),
                        retryable=True,
                    )
                )
                logger.exception("订阅源下载出现未预期异常 %s", redacted)
                continue

            parsed = parse_subscription(raw_text)
            result.invalid_node_count += parsed.invalid_count
            if parsed.invalid_count:
                logger.warning(
                    "订阅源 %s 隔离 %d 条损坏节点: %s",
                    redacted,
                    parsed.invalid_count,
                    "; ".join(parsed.invalid_reasons[:3]),
                )

            if not parsed.nodes:
                result.failed_urls += 1
                reason_text = parsed.unsupported_reason or "未解析出任何有效节点"
                result.errors.append(f"{redacted}: {reason_text}")
                result.outcomes.append(
                    SourceFetchOutcome(
                        url_redacted=redacted,
                        success=False,
                        invalid_node_count=parsed.invalid_count,
                        format_detected=parsed.format_detected,
                        error_reason=reason_text,
                        retryable=False,
                    )
                )
                logger.warning("订阅源 %s 解析失败: %s", redacted, reason_text)
                continue

            result.success_urls += 1
            result.raw_node_count += len(parsed.nodes)
            result.outcomes.append(
                SourceFetchOutcome(
                    url_redacted=redacted,
                    success=True,
                    node_count=len(parsed.nodes),
                    invalid_node_count=parsed.invalid_count,
                    format_detected=parsed.format_detected,
                )
            )

            for node in parsed.nodes:
                if node.fingerprint in seen_fingerprints:
                    result.duplicate_node_count += 1
                    continue
                if self.max_nodes_per_task > 0 and len(result.renamed_nodes) >= self.max_nodes_per_task:
                    result.truncated_by_node_limit = True
                    continue
                seen_fingerprints.add(node.fingerprint)
                renamed_uri, region_label = rename_node(node, suffix)
                result.renamed_nodes.append(renamed_uri)
                result.node_records.append((node.fingerprint, node.protocol, region_label))
                result.protocol_counts[node.protocol] = (
                    result.protocol_counts.get(node.protocol, 0) + 1
                )

        result.final_node_count = len(result.renamed_nodes)
        return result

    @staticmethod
    def render_txt(renamed_nodes: Sequence[str]) -> str:
        """Render finalized node URIs as UTF-8 TXT text."""
        return "\n".join(renamed_nodes)
