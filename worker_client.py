"""Async HTTP client for the upgraded POST-based Cloudflare Worker proxy."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional
from urllib.parse import urlsplit

import aiohttp

from logging_utils import redact_url

logger = logging.getLogger(__name__)

_PERMANENT_WORKER_STATUSES = {400, 401, 403, 404, 405, 413}
_PERMANENT_UPSTREAM_STATUSES = {400, 401, 403, 404, 410}


class WorkerError(Exception):
    """Base error for Cloudflare Worker requests."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status_code: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


class WorkerRetryableError(WorkerError):
    """Transient network/timeout/5xx error eligible for exponential backoff retry."""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message, retryable=True, status_code=status_code)


class WorkerPermanentError(WorkerError):
    """Permanent client/auth/policy/size error that should not be retried."""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message, retryable=False, status_code=status_code)


def _validate_target_url_for_worker(target_url: str) -> str:
    raw = (target_url or "").strip()
    if not raw:
        raise WorkerPermanentError("目标订阅链接为空")
    parsed = urlsplit(raw)
    if parsed.scheme.lower() != "https":
        raise WorkerPermanentError("Worker 仅允许代理 HTTPS 订阅地址")
    if not parsed.hostname:
        raise WorkerPermanentError("目标订阅链接缺少有效主机名")
    if parsed.username or parsed.password:
        raise WorkerPermanentError("禁止在订阅链接中包含用户名或密码")
    return raw


def _safe_error_summary(raw_body: bytes, status_code: int) -> tuple[str, Optional[int]]:
    """Parse structured JSON error returned by Worker without leaking target URLs."""
    try:
        data = json.loads(raw_body.decode("utf-8", errors="replace"))
        if isinstance(data, dict):
            code = str(data.get("error", "")).strip()
            msg = str(data.get("message", "")).strip()
            upstream_status = data.get("upstream_status")
            if isinstance(upstream_status, int):
                return f"{code or 'upstream_error'} (status={upstream_status}): {msg}", upstream_status
            if code or msg:
                return f"{code or 'worker_error'}: {msg}", None
    except Exception:
        pass
    return f"Worker 返回 HTTP {status_code}", None


class WorkerClient:
    """Pooled aiohttp client talking to the hardened Cloudflare Worker endpoint."""

    def __init__(
        self,
        worker_url: str,
        worker_secret: str,
        *,
        timeout: int = 20,
        max_response_size: int = 5 * 1024 * 1024,
        max_connections: int = 20,
        max_connections_per_host: int = 10,
    ) -> None:
        self.worker_url = worker_url.strip().rstrip("/")
        self._worker_secret = worker_secret.strip()
        self.timeout_seconds = timeout
        self.max_response_size = max_response_size
        self.max_connections = max_connections
        self.max_connections_per_host = max_connections_per_host
        self._session: Optional[aiohttp.ClientSession] = None

    async def start(self) -> None:
        if self._session is not None and not self._session.closed:
            return
        connector = aiohttp.TCPConnector(
            limit=self.max_connections,
            limit_per_host=self.max_connections_per_host,
            ttl_dns_cache=300,
        )
        timeout = aiohttp.ClientTimeout(
            total=self.timeout_seconds,
            connect=min(10, self.timeout_seconds),
            sock_read=self.timeout_seconds,
        )
        self._session = aiohttp.ClientSession(connector=connector, timeout=timeout)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def __aenter__(self) -> "WorkerClient":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            raise RuntimeError("WorkerClient 会话尚未初始化，请先调用 start()")
        return self._session

    async def _read_bounded_bytes(self, response: aiohttp.ClientResponse) -> bytes:
        content_length = response.content_length
        if content_length is not None and content_length > self.max_response_size:
            raise WorkerPermanentError(
                f"订阅响应超过最大限制（{content_length} > {self.max_response_size} 字节）",
                status_code=413,
            )
        buf = bytearray()
        async for chunk in response.content.iter_chunked(64 * 1024):
            buf.extend(chunk)
            if len(buf) > self.max_response_size:
                raise WorkerPermanentError(
                    f"订阅响应超过最大限制（>{self.max_response_size} 字节）",
                    status_code=413,
                )
        return bytes(buf)

    async def fetch_subscription(self, target_url: str) -> str:
        validated_url = _validate_target_url_for_worker(target_url)
        redacted = redact_url(validated_url)
        session = self._ensure_session()

        headers = {
            "Authorization": f"Bearer {self._worker_secret}",
            "Content-Type": "application/json",
            "Accept": "text/plain, application/json;q=0.9, */*;q=0.5",
        }
        payload = {"url": validated_url}

        logger.debug("通过 Worker 获取订阅: %s", redacted)
        try:
            async with session.post(
                self.worker_url,
                json=payload,
                headers=headers,
                allow_redirects=False,
            ) as response:
                status = response.status
                raw_bytes = await self._read_bounded_bytes(response)
        except WorkerError:
            raise
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise WorkerRetryableError(f"请求 Worker 超时（{self.timeout_seconds}s）") from exc
        except aiohttp.ClientError as exc:
            raise WorkerRetryableError(f"Worker 网络异常: {type(exc).__name__}") from exc

        if status == 200:
            try:
                return raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                return raw_bytes.decode("utf-8", errors="replace")

        summary, upstream_status = _safe_error_summary(raw_bytes, status)
        if status in _PERMANENT_WORKER_STATUSES:
            raise WorkerPermanentError(summary, status_code=status)
        if status == 502 and upstream_status in _PERMANENT_UPSTREAM_STATUSES:
            raise WorkerPermanentError(summary, status_code=status)
        if status in {429, 500, 502, 503, 504}:
            raise WorkerRetryableError(summary, status_code=status)
        raise WorkerPermanentError(summary, status_code=status)
