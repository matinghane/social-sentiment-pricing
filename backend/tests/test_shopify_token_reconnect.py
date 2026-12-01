"""
313.01: one function returns a working Shopify token or marks the store
reconnect_required. A bad token must not be treated as a successful sync.

reconnect_required is a connection state. Sync status stays idle / error / syncing.
"""

import ast
import sys
import types
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

_MODEL_PATH = Path(__file__).resolve().parents[1] / "models" / "integration.py"


def _real_integration_status():
    """The enum as written in models/integration.py.

    Some earlier tests replace models.integration.IntegrationStatus with a
    stub and never put the real enum back. Read the class from the file so
    this test still checks the model, then install it only for this test.
    """
    tree = ast.parse(_MODEL_PATH.read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "IntegrationStatus":
            module = ast.Module(body=[node], type_ignores=[])
            namespace = {"StrEnum": StrEnum}
            exec(compile(module, str(_MODEL_PATH), "exec"), namespace)
            return namespace["IntegrationStatus"]
    raise AssertionError("IntegrationStatus is missing from models/integration.py")


def _install_real_status(monkeypatch):
    status = _real_integration_status()
    import models.integration as integration_mod

    monkeypatch.setattr(integration_mod, "IntegrationStatus", status, raising=False)
    return status


def _patch_decrypt(monkeypatch, impl):
    """Swap decrypt_token without importing the real Fernet module."""
    module = sys.modules.get("core.encryption")
    if module is None or isinstance(module, MagicMock):
        module = types.ModuleType("core.encryption")
        monkeypatch.setitem(sys.modules, "core.encryption", module)
    monkeypatch.setattr(module, "decrypt_token", impl, raising=False)


def _store(**overrides):
    status = _real_integration_status()
    store = SimpleNamespace(
        id=uuid4(),
        store_url="cool-store.myshopify.com",
        access_token_encrypted=b"pending",
        status=status.ACTIVE,
        sync_status="syncing",
        error_message=None,
        user_id=uuid4(),
    )
    for key, value in overrides.items():
        setattr(store, key, value)
    return store


class TestReconnectRequiredState:
    def test_connection_state_is_not_a_sync_status(self):
        status = _real_integration_status()
        assert status.RECONNECT_REQUIRED.value == "reconnect_required"
        assert status.RECONNECT_REQUIRED.value not in {"idle", "error", "syncing"}


class TestShopifyAccessToken:
    async def test_bad_ciphertext_marks_reconnect_and_does_not_return_a_token(self, monkeypatch):
        from services.integration.exceptions import CredentialsInvalidError
        from services.integration.shopify_token import get_shopify_access_token

        def _decrypt(_encrypted):
            raise ValueError("Token not set — reconnect required.")

        _patch_decrypt(monkeypatch, _decrypt)
        status = _install_real_status(monkeypatch)
        store = _store(access_token_encrypted=b"pending", sync_status="syncing")
        db = AsyncMock()
        db.add = MagicMock()
        shopify = AsyncMock()

        with pytest.raises(CredentialsInvalidError):
            await get_shopify_access_token(db, store, shopify=shopify)

        assert store.status == status.RECONNECT_REQUIRED
        assert store.error_message == "Stored credentials are invalid. Please reconnect."
        assert store.sync_status == "syncing"
        shopify.validate_token_or_raise.assert_not_called()
        shopify.fetch_products.assert_not_called()
        db.commit.assert_awaited()

    async def test_shopify_401_marks_reconnect_and_does_not_fetch_products(self, monkeypatch):
        from services.integration.exceptions import CredentialsInvalidError
        from services.integration.shopify_token import get_shopify_access_token

        _patch_decrypt(monkeypatch, lambda _encrypted: "shpat_revoked_token")
        status = _install_real_status(monkeypatch)
        store = _store(
            access_token_encrypted=b"ciphertext",
            sync_status="idle",
        )
        db = AsyncMock()
        db.add = MagicMock()
        shopify = AsyncMock()
        shopify.validate_token_or_raise.side_effect = CredentialsInvalidError(
            store_url=store.store_url,
            integration_id=str(store.id),
        )

        with pytest.raises(CredentialsInvalidError):
            await get_shopify_access_token(db, store, shopify=shopify)

        assert store.status == status.RECONNECT_REQUIRED
        assert store.sync_status == "idle"
        shopify.fetch_products.assert_not_called()
        shopify.fetch_product_cursors.assert_not_called()

    async def test_working_token_is_returned_and_status_stays_active(self, monkeypatch):
        from services.integration.shopify_token import get_shopify_access_token

        _patch_decrypt(monkeypatch, lambda _encrypted: "shpat_working_token")
        status = _install_real_status(monkeypatch)
        store = _store(
            access_token_encrypted=b"ciphertext",
            status=status.ACTIVE,
            sync_status="idle",
        )
        db = AsyncMock()
        shopify = AsyncMock()
        shopify.validate_token_or_raise.return_value = None

        token = await get_shopify_access_token(db, store, shopify=shopify)

        assert token == "shpat_working_token"
        assert store.status == status.ACTIVE
        assert store.sync_status == "idle"
        db.commit.assert_not_awaited()


class TestReinstallReplacesToken:
    def test_shop_lookup_matches_url_with_or_without_scheme(self):
        from services.integration.shop_domain import shopify_store_url_forms

        forms = shopify_store_url_forms("Cool-Store.myshopify.com")
        assert "cool-store.myshopify.com" in forms
        assert "https://cool-store.myshopify.com" in forms
        assert "http://cool-store.myshopify.com" in forms

    def test_reinstall_finds_https_store_url_from_shopify_shop_param(self):
        """Shopify's callback shop param has no scheme. The stored URL often does.
        The match is what lets the callback overwrite that row's token."""
        from services.integration.shop_domain import matching_store_url

        assert matching_store_url(
            "https://cool-store.myshopify.com",
            "cool-store.myshopify.com",
        )
        assert matching_store_url(
            "cool-store.myshopify.com",
            "https://cool-store.myshopify.com",
        )
        assert not matching_store_url(
            "https://other-store.myshopify.com",
            "cool-store.myshopify.com",
        )
