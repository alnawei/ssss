"""Tests for WorkerClient using an isolated local aiohttp mock server."""

from __future__ import annotations

import asyncio
import logging

import aiohttp
from aiohttp import web
import pytest

from logging_utils import SecretRedactingFilter
from worker_client import WorkerClient, WorkerPermanentError, WorkerRetryableError


async def _start_mock_server(handler):
    app = web.Application()
    app.router.add_post("/proxy", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}/proxy"


async def test_post_bearer_auth_and_success():
    captured = {}

    async def handler(request: web.Request) -> web.Response:
        captured["method"] = request.method
        captured["auth"] = request.headers.get("Authorization")
        captured["json"] = await request.json()
        return web.Response(text="vmess://test-payload", content_type="text/plain")

    runner, worker_url = await _start_mock_server(handler)
    try:
        async with WorkerClient(worker_url, "my-worker-secret", timeout=5) as client:
            body = await client.fetch_subscription("https://sub.example.com/path?token=secret999")
        assert body == "vmess://test-payload"
        assert captured["method"] == "POST"
        assert captured["auth"] == "Bearer my-worker-secret"
        assert captured["json"] == {"url": "https://sub.example.com/path?token=secret999"}
    finally:
        await runner.cleanup()


async def test_rejects_non_https_target_url_locally():
    async def handler(_request: web.Request) -> web.Response:
        raise AssertionError("Should not reach worker")

    runner, worker_url = await _start_mock_server(handler)
    try:
        async with WorkerClient(worker_url, "secret") as client:
            with pytest.raises(WorkerPermanentError):
                await client.fetch_subscription("http://plain.example.com/sub")
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    ("status", "payload", "expected_exc"),
    [
        (401, {"error": "unauthorized", "message": "missing"}, WorkerPermanentError),
        (403, {"error": "forbidden", "message": "bad token"}, WorkerPermanentError),
        (400, {"error": "invalid_url", "message": "bad"}, WorkerPermanentError),
        (413, {"error": "response_too_large", "message": "too big"}, WorkerPermanentError),
        (500, {"error": "internal", "message": "err"}, WorkerRetryableError),
        (503, {"error": "unavailable", "message": "busy"}, WorkerRetryableError),
        (504, {"error": "upstream_timeout", "message": "timeout"}, WorkerRetryableError),
        (502, {"error": "upstream_error", "upstream_status": 404, "message": "not found"}, WorkerPermanentError),
        (502, {"error": "upstream_error", "upstream_status": 503, "message": "down"}, WorkerRetryableError),
    ],
)
async def test_status_code_error_classification(status, payload, expected_exc):
    async def handler(_request: web.Request) -> web.Response:
        return web.json_response(payload, status=status)

    runner, worker_url = await _start_mock_server(handler)
    try:
        async with WorkerClient(worker_url, "secret", timeout=5) as client:
            with pytest.raises(expected_exc):
                await client.fetch_subscription("https://sub.example.com/sub?token=abc")
    finally:
        await runner.cleanup()


async def test_oversized_streaming_response_aborted():
    async def handler(_request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/plain"})
        await resp.prepare(_request)
        chunk = b"a" * 1024
        for _ in range(10):
            await resp.write(chunk)
        await resp.write_eof()
        return resp

    runner, worker_url = await _start_mock_server(handler)
    try:
        async with WorkerClient(worker_url, "secret", max_response_size=2048) as client:
            with pytest.raises(WorkerPermanentError) as exc_info:
                await client.fetch_subscription("https://sub.example.com/big")
            assert exc_info.value.status_code == 413
    finally:
        await runner.cleanup()


async def test_timeout_raises_retryable_and_logs_redact_url_and_secret(caplog):
    async def handler(_request: web.Request) -> web.Response:
        await asyncio.sleep(2.5)
        return web.Response(text="too late")

    runner, worker_url = await _start_mock_server(handler)
    caplog.set_level(logging.DEBUG, logger="worker_client")
    try:
        async with WorkerClient(worker_url, "ultra-secret-worker-token", timeout=1) as client:
            with pytest.raises(WorkerRetryableError):
                await client.fetch_subscription("https://sub.example.com/sub?token=private-sub-key")
    finally:
        await runner.cleanup()

    combined = "\n".join(r.getMessage() for r in caplog.records)
    assert "ultra-secret-worker-token" not in combined
    assert "private-sub-key" not in combined
