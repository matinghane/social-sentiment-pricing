"""
313.01: the process must refuse to start when ENCRYPTION_KEY is not a Fernet key.

These cases are the ones that have shown up in staging and in .env.example:
an empty value, a non-base64 string, a key that decodes to the wrong number
of bytes, and secrets.token_hex(32) (64 hex characters, not a Fernet key).
"""

import secrets
import sys
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError


@pytest.fixture(autouse=True)
def _throwaway_settings_env(monkeypatch):
    """config.py builds Settings() at import. Use a throwaway key for that import only."""
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/testdb")
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret-key-for-testing-only-32")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())


def _settings_class():
    """Load the real Settings class. The autouse fixture mocks core.config."""
    if isinstance(sys.modules.get("core.config"), MagicMock):
        del sys.modules["core.config"]
    from core.config import Settings

    return Settings


def _make_settings(encryption_key):
    Settings = _settings_class()
    return Settings(
        DATABASE_URL="postgresql+asyncpg://user:pass@localhost/testdb",
        JWT_SECRET_KEY="test-secret-key-for-testing-only-32",
        ENCRYPTION_KEY=encryption_key,
        _env_file=None,
    )


class TestEncryptionKeyRefusesStartup:
    def test_valid_fernet_key_is_accepted(self):
        key = Fernet.generate_key().decode()
        settings = _make_settings(key)
        assert settings.ENCRYPTION_KEY == key

    @pytest.mark.parametrize(
        "invalid_key",
        [
            "",
            "not a fernet key !!!",
            "aaaa",  # valid base64 alphabet, decodes to 3 bytes
            secrets.token_hex(32),
        ],
        ids=["empty", "non_base64", "wrong_length", "token_hex_32"],
    )
    def test_invalid_key_refuses_startup(self, invalid_key):
        with pytest.raises(ValidationError):
            _make_settings(invalid_key)
