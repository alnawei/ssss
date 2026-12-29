"""Application configuration loader and validator."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple, Union
from urllib.parse import urlsplit

from dotenv import load_dotenv

ChatTarget = Union[int, str]


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


def parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ConfigError(f"无效的布尔配置值: {value!r}")


def parse_int(
    value: Optional[str],
    default: int,
    *,
    name: str,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    if value is None or str(value).strip() == "":
        result = default
    else:
        try:
            result = int(str(value).strip())
        except ValueError as exc:
            raise ConfigError(f"配置项 {name} 必须是整数，当前值: {value!r}") from exc
    if minimum is not None and result < minimum:
        raise ConfigError(f"配置项 {name} 不能小于 {minimum}，当前值: {result}")
    if maximum is not None and result > maximum:
        raise ConfigError(f"配置项 {name} 不能大于 {maximum}，当前值: {result}")
    return result


def parse_csv_list(value: Optional[str]) -> Tuple[str, ...]:
    if not value:
        return ()
    items = [item.strip() for item in str(value).split(",")]
    return tuple(item for item in items if item)


def parse_chat_id(value: Optional[str], *, name: str = "CHAT_ID") -> Optional[ChatTarget]:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.lstrip("-").isdigit():
        return int(raw)
    if raw.startswith("@") and len(raw) > 1:
        return raw
    raise ConfigError(f"配置项 {name} 必须是数字 ID 或 @username，当前值: {raw!r}")


@dataclass(frozen=True)
class AppConfig:
    """Strongly typed configuration loaded from environment variables."""

    # Telegram Bot
    bot_token: str = ""

    # Telethon personal account
    telethon_api_id: int = 0
    telethon_api_hash: str = ""
    telethon_phone: str = ""
    telethon_session_path: str = "./data/telethon_listener"

    # Source / output channels
    source_channels: Tuple[str, ...] = ()
    output_channel_id: Optional[ChatTarget] = None
    publish_profiles_dir: str = "./publish_profiles"

    # Cloudflare Worker
    cf_worker_url: str = ""
    cf_worker_secret: str = ""

    # Subscription settings
    custom_suffix: str = ""
    max_concurrent_jobs: int = 2
    max_retries: int = 3
    request_timeout: int = 20
    max_subscription_size: int = 5 * 1024 * 1024
    worker_max_response_size: int = 5 * 1024 * 1024
    subscription_domain_whitelist: Tuple[str, ...] = ()
    subscription_domain_blacklist: Tuple[str, ...] = ()
    subscription_url_exclude_patterns: Tuple[str, ...] = ()
    max_nodes_per_task: int = 5000
    retry_base_delay: int = 5
    retry_max_delay: int = 300

    # Failure notification
    failure_notify_enabled: bool = False
    failure_notify_chat_id: Optional[ChatTarget] = None

    # Compensation & backfill
    compensation_scan_interval: int = 300
    compensation_scan_limit: int = 100
    initial_backfill_enabled: bool = False
    initial_backfill_limit: int = 5

    # Feature flags & monitor mode
    monitor_mode: str = "telethon"
    web_poll_interval: int = 60
    web_monitor_proxy: str = ""
    enable_channel_monitor: bool = True
    enable_manual_bot: bool = True

    # Storage & temp
    database_path: str = "./data/subscriptions.db"
    temp_dir: str = "./data/tmp"

    # Logging
    log_level: str = "INFO"
    log_file: str = "./logs/app.log"

    @classmethod
    def from_env(
        cls,
        env_file: Optional[str] = None,
        load_dotenv_file: bool = True,
    ) -> "AppConfig":
        if load_dotenv_file:
            if env_file:
                load_dotenv(dotenv_path=env_file, override=False)
            else:
                load_dotenv(override=False)

        max_sub_size = parse_int(
            os.getenv("MAX_SUBSCRIPTION_SIZE"),
            5 * 1024 * 1024,
            name="MAX_SUBSCRIPTION_SIZE",
            minimum=1024,
        )
        worker_max_resp = parse_int(
            os.getenv("WORKER_MAX_RESPONSE_SIZE"),
            max_sub_size,
            name="WORKER_MAX_RESPONSE_SIZE",
            minimum=1024,
        )

        # Support legacy CF_WORKER_TOKEN only as a fallback alias if CF_WORKER_SECRET is unset.
        worker_secret = (
            os.getenv("CF_WORKER_SECRET")
            or os.getenv("CF_WORKER_TOKEN")
            or ""
        ).strip()

        return cls(
            bot_token=os.getenv("BOT_TOKEN", "").strip(),
            telethon_api_id=parse_int(
                os.getenv("TELETHON_API_ID"),
                0,
                name="TELETHON_API_ID",
                minimum=0,
            ),
            telethon_api_hash=os.getenv("TELETHON_API_HASH", "").strip(),
            telethon_phone=os.getenv("TELETHON_PHONE", "").strip(),
            telethon_session_path=os.getenv(
                "TELETHON_SESSION_PATH", "./data/telethon_listener"
            ).strip()
            or "./data/telethon_listener",
            source_channels=parse_csv_list(os.getenv("SOURCE_CHANNELS")),
            output_channel_id=parse_chat_id(
                os.getenv("OUTPUT_CHANNEL_ID"), name="OUTPUT_CHANNEL_ID"
            ),
            publish_profiles_dir=os.getenv(
                "PUBLISH_PROFILES_DIR", "./publish_profiles"
            ).strip()
            or "./publish_profiles",
            cf_worker_url=os.getenv("CF_WORKER_URL", "").strip().rstrip("/"),
            cf_worker_secret=worker_secret,
            custom_suffix=os.getenv("CUSTOM_SUFFIX", "").strip(),
            max_concurrent_jobs=parse_int(
                os.getenv("MAX_CONCURRENT_JOBS"),
                2,
                name="MAX_CONCURRENT_JOBS",
                minimum=1,
                maximum=32,
            ),
            max_retries=parse_int(
                os.getenv("MAX_RETRIES"),
                3,
                name="MAX_RETRIES",
                minimum=0,
                maximum=20,
            ),
            request_timeout=parse_int(
                os.getenv("REQUEST_TIMEOUT"),
                20,
                name="REQUEST_TIMEOUT",
                minimum=3,
                maximum=180,
            ),
            max_subscription_size=max_sub_size,
            worker_max_response_size=worker_max_resp,
            subscription_domain_whitelist=tuple(
                d.lower() for d in parse_csv_list(os.getenv("SUBSCRIPTION_DOMAIN_WHITELIST"))
            ),
            subscription_domain_blacklist=tuple(
                d.lower() for d in parse_csv_list(os.getenv("SUBSCRIPTION_DOMAIN_BLACKLIST"))
            ),
            subscription_url_exclude_patterns=parse_csv_list(
                os.getenv("SUBSCRIPTION_URL_EXCLUDE_PATTERNS")
            ),
            max_nodes_per_task=parse_int(
                os.getenv("MAX_NODES_PER_TASK"),
                5000,
                name="MAX_NODES_PER_TASK",
                minimum=1,
            ),
            retry_base_delay=parse_int(
                os.getenv("RETRY_BASE_DELAY"),
                5,
                name="RETRY_BASE_DELAY",
                minimum=1,
                maximum=3600,
            ),
            retry_max_delay=parse_int(
                os.getenv("RETRY_MAX_DELAY"),
                300,
                name="RETRY_MAX_DELAY",
                minimum=1,
                maximum=86400,
            ),
            failure_notify_enabled=parse_bool(
                os.getenv("FAILURE_NOTIFY_ENABLED"), default=False
            ),
            failure_notify_chat_id=parse_chat_id(
                os.getenv("FAILURE_NOTIFY_CHAT_ID"), name="FAILURE_NOTIFY_CHAT_ID"
            ),
            compensation_scan_interval=parse_int(
                os.getenv("COMPENSATION_SCAN_INTERVAL"),
                300,
                name="COMPENSATION_SCAN_INTERVAL",
                minimum=30,
            ),
            compensation_scan_limit=parse_int(
                os.getenv("COMPENSATION_SCAN_LIMIT"),
                100,
                name="COMPENSATION_SCAN_LIMIT",
                minimum=1,
                maximum=1000,
            ),
            initial_backfill_enabled=parse_bool(
                os.getenv("INITIAL_BACKFILL_ENABLED"), default=False
            ),
            initial_backfill_limit=parse_int(
                os.getenv("INITIAL_BACKFILL_LIMIT"),
                5,
                name="INITIAL_BACKFILL_LIMIT",
                minimum=1,
                maximum=100,
            ),
            monitor_mode=(os.getenv("MONITOR_MODE", "telethon").strip().lower() or "telethon"),
            web_poll_interval=parse_int(
                os.getenv("WEB_POLL_INTERVAL"),
                60,
                name="WEB_POLL_INTERVAL",
                minimum=15,
                maximum=3600,
            ),
            web_monitor_proxy=os.getenv("WEB_MONITOR_PROXY", "").strip(),
            enable_channel_monitor=parse_bool(
                os.getenv("ENABLE_CHANNEL_MONITOR"), default=True
            ),
            enable_manual_bot=parse_bool(
                os.getenv("ENABLE_MANUAL_BOT"), default=True
            ),
            database_path=os.getenv(
                "DATABASE_PATH", "./data/subscriptions.db"
            ).strip()
            or "./data/subscriptions.db",
            temp_dir=os.getenv("TEMP_DIR", "./data/tmp").strip() or "./data/tmp",
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
            log_file=os.getenv("LOG_FILE", "./logs/app.log").strip(),
        )

    @property
    def effective_max_response_size(self) -> int:
        return min(self.max_subscription_size, self.worker_max_response_size)

    def session_file_path(self) -> Path:
        base = Path(self.telethon_session_path)
        if base.suffix == ".session":
            return base
        return Path(f"{self.telethon_session_path}.session")

    def secrets_for_redaction(self) -> List[str]:
        candidates = [
            self.bot_token,
            self.telethon_api_hash,
            self.cf_worker_secret,
            self.telethon_phone,
        ]
        if self.web_monitor_proxy:
            try:
                proxy_password = urlsplit(self.web_monitor_proxy).password
                if proxy_password:
                    candidates.append(proxy_password)
            except ValueError:
                pass
        return [c for c in candidates if c]

    def validate_for_auth(self) -> None:
        errors: List[str] = []
        if self.telethon_api_id <= 0:
            errors.append("缺少或无效的 TELETHON_API_ID（必须为正整数）")
        if not self.telethon_api_hash:
            errors.append("缺少 TELETHON_API_HASH")
        if not self.telethon_phone:
            errors.append("缺少 TELETHON_PHONE（示例：+8613800138000）")
        if not self.telethon_session_path:
            errors.append("缺少 TELETHON_SESSION_PATH")
        if errors:
            raise ConfigError("Telethon 授权配置错误：\n- " + "\n- ".join(errors))

    def load_publish_profiles(self):
        from publish_profiles import load_publish_profiles

        return load_publish_profiles(
            self.publish_profiles_dir,
            fallback_channel_id=self.output_channel_id,
        )

    def validate_for_runtime(self) -> None:
        errors: List[str] = []
        if not self.bot_token:
            errors.append("缺少 BOT_TOKEN")
        if not self.cf_worker_url:
            errors.append("缺少 CF_WORKER_URL")
        else:
            parsed = urlsplit(self.cf_worker_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                errors.append("CF_WORKER_URL 必须是合法的 URL（推荐 HTTPS）")
        if not self.cf_worker_secret:
            errors.append("缺少 CF_WORKER_SECRET")
        if self.retry_base_delay > self.retry_max_delay:
            errors.append("RETRY_BASE_DELAY 不能大于 RETRY_MAX_DELAY")
        if self.monitor_mode not in {"telethon", "web"}:
            errors.append(
                f"无效的 MONITOR_MODE: {self.monitor_mode!r}（仅支持 telethon 或 web）"
            )
        if self.web_monitor_proxy:
            parsed_proxy = urlsplit(self.web_monitor_proxy)
            if parsed_proxy.scheme not in {"http", "https"} or not parsed_proxy.hostname:
                errors.append("WEB_MONITOR_PROXY 必须是合法的 HTTP/HTTPS 代理 URL")
        if self.enable_channel_monitor:
            if not self.source_channels:
                errors.append("启用频道监听时必须配置至少一个 SOURCE_CHANNELS")
            try:
                profiles = self.load_publish_profiles()
                if not profiles:
                    errors.append(
                        f"启用频道监听时必须在 {self.publish_profiles_dir} 中配置至少一个 *.env（或 *.json）发布文件，"
                        "或在 .env 中配置 OUTPUT_CHANNEL_ID"
                    )
            except ConfigError as exc:
                errors.append(str(exc))
            if self.monitor_mode == "telethon":
                if self.telethon_api_id <= 0:
                    errors.append("telethon 模式下必须配置有效的 TELETHON_API_ID")
                if not self.telethon_api_hash:
                    errors.append("telethon 模式下必须配置 TELETHON_API_HASH")
            elif self.monitor_mode == "web" and self.source_channels:
                from web_channel_monitor import parse_web_channel_username

                for spec in self.source_channels:
                    try:
                        parse_web_channel_username(spec)
                    except ValueError as exc:
                        errors.append(str(exc))
        if self.failure_notify_enabled and not self.failure_notify_chat_id:
            errors.append("启用 FAILURE_NOTIFY_ENABLED=true 时必须配置 FAILURE_NOTIFY_CHAT_ID")
        if self.subscription_url_exclude_patterns:
            import re

            for pattern in self.subscription_url_exclude_patterns:
                try:
                    re.compile(pattern, re.IGNORECASE)
                except re.error as exc:
                    errors.append(
                        f"无效的 SUBSCRIPTION_URL_EXCLUDE_PATTERNS 正则 {pattern!r}: {exc}"
                    )
        if errors:
            raise ConfigError("运行配置校验失败：\n- " + "\n- ".join(errors))
