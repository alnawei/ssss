"""Tests for auth_telethon one-time interactive authorization and session permissions."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from telethon import errors

from auth_telethon import MAX_OTP_ATTEMPTS, run_authorization
from config import AppConfig


@dataclass
class FakeUser:
    id: int = 123456
    username: str = "demo_user"


class FakeAuthClient:
    def __init__(
        self,
        session_file: Path,
        *,
        already_authorized: bool = False,
        require_2fa: bool = False,
        expected_code: str = "12345",
        expected_password: str = "s3cr3t-2fa",
    ) -> None:
        self.session_file = session_file
        self.authorized = already_authorized
        self.require_2fa = require_2fa
        self.expected_code = expected_code
        self.expected_password = expected_password
        self.code_attempts = 0
        self.password_attempts = 0
        self.sent_code = False

    async def connect(self) -> None:
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        self.session_file.write_bytes(b"sqlite-session-placeholder")

    async def disconnect(self) -> None:
        pass

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def send_code_request(self, _phone: str) -> None:
        self.sent_code = True

    async def sign_in(
        self,
        phone: Optional[str] = None,
        code: Optional[str] = None,
        password: Optional[str] = None,
    ) -> None:
        if password is not None:
            self.password_attempts += 1
            if password != self.expected_password:
                raise errors.PasswordHashInvalidError(request=None)
            self.authorized = True
            return
        self.code_attempts += 1
        if code != self.expected_code:
            raise errors.PhoneCodeInvalidError(request=None)
        if self.require_2fa:
            raise errors.SessionPasswordNeededError(request=None)
        self.authorized = True

    async def get_me(self) -> FakeUser:
        return FakeUser()


async def test_check_only_mode_valid_and_invalid(test_config: AppConfig):
    session_file = test_config.session_file_path()
    invalid_client = FakeAuthClient(session_file, already_authorized=False)
    rc_invalid = await run_authorization(
        test_config, check_only=True, client_factory=lambda _c: invalid_client
    )
    assert rc_invalid == 2
    assert invalid_client.sent_code is False

    valid_client = FakeAuthClient(session_file, already_authorized=True)
    rc_valid = await run_authorization(
        test_config, check_only=True, client_factory=lambda _c: valid_client
    )
    assert rc_valid == 0
    assert stat.S_IMODE(os.stat(session_file).st_mode) == 0o600


async def test_interactive_otp_and_2fa_authorization_sets_0600(test_config: AppConfig):
    session_file = test_config.session_file_path()
    client = FakeAuthClient(session_file, already_authorized=False, require_2fa=True)
    codes = iter(["00000", "12345"])
    passwords = iter(["wrong", "s3cr3t-2fa"])

    rc = await run_authorization(
        test_config,
        client_factory=lambda _c: client,
        code_prompt=lambda _p: next(codes),
        password_prompt=lambda _p: next(passwords),
    )
    assert rc == 0
    assert client.authorized is True
    assert client.code_attempts == 2
    assert client.password_attempts == 2
    assert stat.S_IMODE(os.stat(session_file).st_mode) == 0o600


async def test_bounded_otp_attempts_prevents_infinite_loop(test_config: AppConfig):
    session_file = test_config.session_file_path()
    client = FakeAuthClient(session_file, already_authorized=False)
    rc = await run_authorization(
        test_config,
        client_factory=lambda _c: client,
        code_prompt=lambda _p: "99999",
    )
    assert rc == 1
    assert client.code_attempts == MAX_OTP_ATTEMPTS
