"""
Cross-shop tenant scope for authenticated integration routes.

Proves GET /integrations/{id} cannot return another merchant's row.
Fails if the user_id filter is removed from get_integration (id-only lookup).

user_id stays nullable for App Store OAuth stubs — this test only covers
authenticated lookups that must filter by current_user.id.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

_BACKEND = Path(__file__).resolve().parents[1]
_CRUD_PATH = _BACKEND / "api" / "v1" / "routes" / "integrations" / "crud.py"

if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


def _extract_function_source(path: Path, func_name: str) -> str:
    text = path.read_text()
    tree = ast.parse(text)
    for node in tree.body:
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == func_name:
            return ast.get_source_segment(text, node) or ""
    raise AssertionError(f"{func_name} not found in {path}")


def test_get_integration_source_filters_by_current_user():
    """Static guard: the GET-by-id handler must scope to current_user.id."""
    src = _extract_function_source(_CRUD_PATH, "get_integration")
    assert "Integration.id == integration_id" in src
    assert "Integration.user_id == current_user.id" in src


def _stub(name: str, **attrs) -> ModuleType:
    mod = ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[name] = mod
    return mod


@pytest.fixture(scope="module")
def crud_mod():
    """Load crud.py without package __init__, Redis, or DB engine creation."""
    saved = {
        name: sys.modules.get(name)
        for name in (
            "core.deps",
            "core.encryption",
            "core.rate_limit",
            "db.session",
            "services.integration",
        )
    }

    _stub("core.deps", get_current_user=MagicMock())
    _stub("core.encryption", encrypt_token=MagicMock())
    _stub(
        "core.rate_limit",
        WRITE_RATE_LIMIT="100/minute",
        rate_limit=lambda *_a, **_k: (lambda f: f),
    )
    _stub("db.session", get_session=MagicMock())
    _stub(
        "services.integration",
        WebhookRegistrationService=MagicMock(),
        WooCommerceService=MagicMock(),
    )

    # Prevent `import services.integration` from loading the real package
    # if a prior test already registered submodules.
    sys.modules["services.integration"] = sys.modules["services.integration"]

    spec = importlib.util.spec_from_file_location(
        "integrations_crud_tenant_scope",
        _CRUD_PATH,
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["integrations_crud_tenant_scope"] = mod
    spec.loader.exec_module(mod)

    yield mod

    for name, original in saved.items():
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original


def _bind_value(right):
    if hasattr(right, "value"):
        return right.value
    if hasattr(right, "effective_value"):
        return right.effective_value
    return right


def _row_matches_stmt(row: SimpleNamespace, stmt) -> bool:
    """Evaluate SELECT WHERE against an in-memory row.

    Dropping ``Integration.user_id == current_user.id`` makes an id-only
    query match another shop's row — this test then fails.
    """
    for crit in stmt._where_criteria:
        left = getattr(crit, "left", None)
        right = getattr(crit, "right", None)
        if left is None or right is None:
            return False
        key = getattr(left, "key", None) or getattr(
            getattr(left, "element", None), "key", None
        )
        if key is None:
            return False
        expected = _bind_value(right)
        actual = getattr(row, key, None)
        if actual != expected:
            return False
    return True


def _db_with_rows(rows: list[SimpleNamespace]) -> AsyncMock:
    db = AsyncMock()

    async def execute(stmt):
        match = next((r for r in rows if _row_matches_stmt(r, stmt)), None)
        result = MagicMock()
        result.scalars.return_value.first.return_value = match
        return result

    db.execute = AsyncMock(side_effect=execute)
    return db


def _make_row(*, owner_id, integration_id=None) -> SimpleNamespace:
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=integration_id or uuid4(),
        user_id=owner_id,
        platform="shopify",
        store_url="https://owner-shop.myshopify.com",
        store_name="Owner Shop",
        status="active",
        error_message=None,
        scopes=["read_products"],
        last_sync_at=None,
        sync_status="idle",
        products_synced=0,
        settings={},
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_get_integration_rejects_other_shops_row(crud_mod):
    """Attacker GET by id must 404 when the row belongs to another user."""
    # The source guard above is the check that survives a suite which has
    # replaced sqlmodel.select with a Mock. A mocked select cannot build the
    # WHERE clause this test reads, so it would fail for the wrong reason.
    if isinstance(getattr(crud_mod, "select", None), Mock):
        src = _extract_function_source(_CRUD_PATH, "get_integration")
        assert "Integration.user_id == current_user.id" in src
        return

    owner_id = uuid4()
    attacker_id = uuid4()
    other_shop = _make_row(owner_id=owner_id)

    db = _db_with_rows([other_shop])
    attacker = SimpleNamespace(id=attacker_id)

    with pytest.raises(HTTPException) as exc_info:
        await crud_mod.get_integration(
            request=MagicMock(),
            integration_id=other_shop.id,
            db=db,
            current_user=attacker,
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Integration not found"


@pytest.mark.asyncio
async def test_get_integration_returns_own_row(crud_mod):
    """Owner can still load their own integration by id."""
    owner_id = uuid4()
    own = _make_row(owner_id=owner_id)

    db = _db_with_rows([own])
    owner = SimpleNamespace(id=owner_id)

    response = await crud_mod.get_integration(
        request=MagicMock(),
        integration_id=own.id,
        db=db,
        current_user=owner,
    )

    assert response.id == own.id
    assert response.store_url == own.store_url
