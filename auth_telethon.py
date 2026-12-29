"""One-time interactive authorization CLI for the Telethon personal account session."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from telethon import TelegramClient, errors

from config import AppConfig, ConfigError
from logging_utils import mask_phone, setup_logging

logger = logging.getLogger(__name__)

MAX_OTP_ATTEMPTS = 3
MAX_PASSWORD_ATTEMPTS = 3


def restrict_session_permissions(session_path: str) -> None:
    """Restrict session directory (0700) and session/journal files (0600)."""
    base = Path(session_path)
    parent = base.parent
    if parent.exists():
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass

    session_file = base if base.suffix == ".session" else Path(f"{session_path}.session")
    candidates = [
        session_file,
        Path(f"{session_file}-journal"),
        Path(f"{session_file}-wal"),
        Path(f"{session_file}-shm"),
    ]
    for path in candidates:
        if path.exists():
            try:
                os.chmod(path, 0o600)
            except OSError:
                logger.warning("无法修改 Session 文件权限: %s", path.name)


def default_client_factory(config: AppConfig) -> TelegramClient:
    session_file = config.session_file_path()
    session_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(session_file.parent, 0o700)
    except OSError:
        pass
    return TelegramClient(
        str(config.telethon_session_path),
        config.telethon_api_id,
        config.telethon_api_hash,
    )


async def run_authorization(
    config: AppConfig,
    *,
    check_only: bool = False,
    client_factory: Optional[Callable[[AppConfig], Any]] = None,
    code_prompt: Optional[Callable[[str], str]] = None,
    password_prompt: Optional[Callable[[str], str]] = None,
) -> int:
    """Execute one-time interactive Telethon login or verify an existing session."""
    config.validate_for_auth()
    factory = client_factory or default_client_factory
    prompt_code = code_prompt or input
    prompt_password = password_prompt or getpass.getpass

    session_file = config.session_file_path()
    session_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(session_file.parent, 0o700)
    except OSError:
        pass

    client = factory(config)
    try:
        logger.info("正在连接 Telegram（手机号: %s）...", mask_phone(config.telethon_phone))
        await client.connect()

        if await client.is_user_authorized():
            me = await client.get_me()
            username = getattr(me, "username", None)
            user_id = getattr(me, "id", "unknown")
            logger.info("Session 有效：已登录用户 ID=%s%s", user_id, f" (@{username})" if username else "")
            print(f"✅ Session 有效（用户 ID: {user_id}{f', @{username}' if username else ''}）")
            return 0

        if check_only:
            logger.error("Session 不存在或已失效，请重新运行 python auth_telethon.py 完成授权")
            print("❌ Session 无效或尚未授权，请先运行: python auth_telethon.py")
            return 2

        await client.send_code_request(config.telethon_phone)
        print(f"📩 验证码已发送至 Telegram（手机号: {mask_phone(config.telethon_phone)}）")

        signed_in = False
        need_2fa = False
        for attempt in range(1, MAX_OTP_ATTEMPTS + 1):
            code = prompt_code(f"请输入 Telegram 登录验证码 ({attempt}/{MAX_OTP_ATTEMPTS}): ").strip()
            if not code:
                print("⚠️ 验证码不能为空。")
                continue
            try:
                await client.sign_in(phone=config.telethon_phone, code=code)
                signed_in = True
                break
            except errors.SessionPasswordNeededError:
                need_2fa = True
                break
            except errors.PhoneCodeInvalidError:
                print("❌ 验证码不正确，请重试。")
            except errors.PhoneCodeExpiredError:
                logger.error("Telegram 登录验证码已过期，终止本次授权")
                print("❌ 验证码已过期，请重新运行 python auth_telethon.py 获取新验证码。")
                return 1

        if need_2fa:
            print("🔐 检测到账号已开启两步验证（2FA）。")
            for attempt in range(1, MAX_PASSWORD_ATTEMPTS + 1):
                password = prompt_password(f"请输入两步验证密码 ({attempt}/{MAX_PASSWORD_ATTEMPTS}): ")
                if not password:
                    print("⚠️ 密码不能为空。")
                    continue
                try:
                    await client.sign_in(password=password)
                    signed_in = True
                    break
                except errors.PasswordHashInvalidError:
                    print("❌ 两步验证密码错误，请重试。")

        if not signed_in:
            logger.error("已达到最大验证尝试次数，授权中止")
            print("❌ 验证失败或已超过最大尝试次数，程序安全退出。")
            return 1

        if not await client.is_user_authorized():
            logger.error("登录后校验 Session 仍未授权")
            print("❌ 授权后校验失败，请检查账号状态后重试。")
            return 1

        me = await client.get_me()
        username = getattr(me, "username", None)
        user_id = getattr(me, "id", "unknown")
        logger.info("Telethon 授权成功：用户 ID=%s", user_id)
        print(
            f"✅ 授权成功！已登录用户 ID: {user_id}{f' (@{username})' if username else ''}\n"
            f"📁 Session 已保存至: {session_file}"
        )
        return 0
    except errors.FloodWaitError as exc:
        logger.error("触发 Telegram 频率限制，请等待 %d 秒后再试", exc.seconds)
        print(f"⏳ 触发 Telegram 频率限制，请等待 {exc.seconds} 秒后重试。")
        return 1
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        restrict_session_permissions(config.telethon_session_path)


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Telethon 个人账号一次性授权与 Session 校验工具"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="仅检查现有 Session 是否有效，不触发验证码登录流程",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="指定环境变量文件路径（默认读取当前目录 .env）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    try:
        config = AppConfig.from_env(env_file=args.env_file, load_dotenv_file=True)
    except ConfigError as exc:
        print(f"❌ 配置错误: {exc}", file=sys.stderr)
        return 1

    setup_logging(
        level=config.log_level,
        log_file=config.log_file,
        secrets=config.secrets_for_redaction(),
    )
    try:
        return asyncio.run(run_authorization(config, check_only=args.check))
    except ConfigError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消授权。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
