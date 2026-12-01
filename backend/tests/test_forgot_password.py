"""
Forgot-password must email the reset token and must not log or print it.

The route module is loaded from its file, not through api.v1.routes, so the
package init does not import every other router. sys.modules is restored
afterwards so this file does not change what later tests import.
"""

import importlib.util
import logging
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

# Settings loads at import. This worktree has no backend/.env.
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://ssp_user:ssp_password@localhost:5432/ssp_db",
)
os.environ.setdefault("JWT_SECRET_KEY", "unit-test-jwt-secret-key-32chars")
os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())

# Private module name so loading the file does not run routes/__init__.py.
_AUTH_MODULE_NAME = "d1_forgot_password_route"
_AUTH_PATH = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "auth.py"

# Not a signed token. Assertions compare against this so a failure cannot
# print a real reset JWT.
TOKEN = "reset-token-sentinel"
GENERIC = {"message": "If that email exists, a reset link has been sent"}
KNOWN_EMAIL = "merchant@example.com"


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override the global fixture. Loading the route needs real settings."""
    yield


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override the global fixture. Loading the route needs real settings."""
    yield


@pytest.fixture(scope="module")
def auth_route():
    """Load forgot_password without importing the rest of the API package."""
    saved_modules = dict(sys.modules)
    if "db.session" not in sys.modules:
        # db.session builds database engines at import.
        sys.modules["db.session"] = MagicMock()

    spec = importlib.util.spec_from_file_location(_AUTH_MODULE_NAME, _AUTH_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_AUTH_MODULE_NAME] = module
    spec.loader.exec_module(module)
    try:
        yield module
    finally:
        limit_key = f"{_AUTH_MODULE_NAME}.forgot_password"
        existing_rate_limit = saved_modules.get("core.rate_limit")
        if existing_rate_limit is not None and hasattr(existing_rate_limit, "limiter"):
            existing_rate_limit.limiter._route_limits.pop(limit_key, None)
        for key in list(sys.modules):
            if key not in saved_modules:
                del sys.modules[key]
        for key, saved in saved_modules.items():
            sys.modules[key] = saved


def _user(is_active=True):
    user = MagicMock()
    user.id = uuid4()
    user.email = KNOWN_EMAIL
    user.is_active = is_active
    return user


def _session(user):
    result = MagicMock()
    result.scalars.return_value.first.return_value = user
    session = AsyncMock()
    session.execute = AsyncMock(return_value=result)
    return session


def _token_leaked(token: str, capsys, caplog) -> bool:
    """True when the token showed up in stdout, stderr, or a log record."""
    captured = capsys.readouterr()
    if token in captured.out or token in captured.err:
        return True
    for record in caplog.records:
        if token in record.getMessage():
            return True
        if record.exc_text and token in record.exc_text:
            return True
        args = record.args if isinstance(record.args, tuple) else (record.args,)
        for arg in args:
            if arg is not None and token in str(arg):
                return True
    return False


async def _invoke(auth_route, session, send_result=None, send_side_effect=None):
    payload = auth_route.ForgotPasswordRequest(email=KNOWN_EMAIL)
    mock_send = AsyncMock(side_effect=send_side_effect, return_value=send_result)
    with (
        patch.object(auth_route, "EmailService", create=True) as mock_service,
        patch.object(auth_route, "create_reset_token", return_value=TOKEN),
    ):
        mock_service.return_value.send_alert_email = mock_send
        body = await auth_route.forgot_password.__wrapped__(MagicMock(), payload, session)
    return body, mock_send


class TestForgotPasswordEmail:
    async def test_known_active_user_sends_token_in_email_body(self, auth_route):
        body, mock_send = await _invoke(
            auth_route,
            _session(_user()),
            send_result=MagicMock(success=True, message_id="msg-1", error=None),
        )

        assert body == GENERIC
        mock_send.assert_awaited_once()
        kwargs = mock_send.await_args.kwargs
        assert TOKEN in kwargs["alert_message"]
        assert kwargs["to_email"] == KNOWN_EMAIL
        assert TOKEN not in kwargs["subject"]
        assert TOKEN not in kwargs["alert_title"]

    async def test_token_absent_from_logs_and_stdout(self, auth_route, capsys, caplog):
        caplog.set_level(logging.DEBUG, logger=_AUTH_MODULE_NAME)
        await _invoke(
            auth_route,
            _session(_user()),
            send_result=MagicMock(success=True, message_id="msg-1", error=None),
        )

        assert not _token_leaked(TOKEN, capsys, caplog), "reset token appeared in logs or stdout"

    async def test_unknown_email_does_not_send_and_returns_generic_message(self, auth_route):
        body, mock_send = await _invoke(auth_route, _session(None))

        mock_send.assert_not_called()
        assert body == GENERIC

    async def test_inactive_user_does_not_send_and_returns_generic_message(self, auth_route):
        body, mock_send = await _invoke(auth_route, _session(_user(is_active=False)))

        mock_send.assert_not_called()
        assert body == GENERIC

    def test_route_status_is_generic_200(self, auth_route):
        matches = [
            route for route in auth_route.router.routes if getattr(route, "path", None) == "/auth/forgot-password"
        ]
        assert len(matches) == 1
        assert matches[0].status_code == 200

    async def test_send_failure_is_logged_without_token_or_recipient(self, auth_route, capsys, caplog):
        caplog.set_level(logging.DEBUG, logger=_AUTH_MODULE_NAME)
        body, _mock_send = await _invoke(
            auth_route,
            _session(_user()),
            send_result=MagicMock(success=False, message_id=None, error="SendGrid not configured"),
        )

        assert body == GENERIC
        error_records = [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert error_records, "password reset email failure was not logged"
        for record in error_records:
            message = record.getMessage()
            assert TOKEN not in message
            assert KNOWN_EMAIL not in message
            if record.exc_text:
                assert TOKEN not in record.exc_text
                assert KNOWN_EMAIL not in record.exc_text
        assert not _token_leaked(TOKEN, capsys, caplog), "reset token appeared in logs or stdout"

    async def test_send_exception_is_logged_and_still_returns_generic(self, auth_route, capsys, caplog):
        caplog.set_level(logging.DEBUG, logger=_AUTH_MODULE_NAME)
        body, _mock_send = await _invoke(
            auth_route,
            _session(_user()),
            send_side_effect=RuntimeError("delivery failed"),
        )

        assert body == GENERIC
        error_records = [record for record in caplog.records if record.levelno >= logging.ERROR]
        assert error_records, "password reset email failure was not logged"
        assert not _token_leaked(TOKEN, capsys, caplog), "reset token appeared in logs or stdout"
        for record in error_records:
            assert KNOWN_EMAIL not in record.getMessage()


class TestForgotPasswordRateLimit:
    def test_route_is_limited_with_password_reset_rate_limit(self, auth_route):
        from limits import parse

        assert auth_route.PASSWORD_RESET_RATE_LIMIT == "3/minute"
        expected = parse(auth_route.PASSWORD_RESET_RATE_LIMIT)
        applied = auth_route.limiter._route_limits.get(f"{_AUTH_MODULE_NAME}.forgot_password", [])
        assert applied, "forgot_password is not rate limited"
        assert any(item.limit == expected for item in applied)
