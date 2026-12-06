"""
BUG-078: sentiment fetch task must return 403 for another user's product.

Unmodified code filters Product.user_id in the query and returns 404 when the
row is missing for the caller — this test requires 403 instead.

Place at: backend/tests/test_sentiment_task_ownership.py
Run: pytest backend/tests/test_sentiment_task_ownership.py -v
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

_BACKEND = Path(__file__).resolve().parents[1]
_TASKS_PATH = _BACKEND / "api" / "v1" / "routes" / "sentiment" / "tasks.py"

_TOUCHED_MODULES = (
    "celery.result",
    "celery",
    "db.session",
    "core.deps",
    "core.rate_limit",
    "workers",
    "workers.tasks",
    "workers.tasks.ingestion_tasks",
)


async def _stub_get_session():
    raise NotImplementedError("override in tests")
    yield  # pragma: no cover


async def _stub_get_current_user():
    raise NotImplementedError("override in tests")


class _PassthroughLimiter:
    def limit(self, *_args, **_kwargs):
        def decorator(func):
            return func

        return decorator


def _load_tasks():
    saved = {name: sys.modules.get(name) for name in _TOUCHED_MODULES}
    removed_models = {}
    try:
        # celery.result can hang on import in some envs
        celery_result = types.ModuleType("celery.result")
        celery_result.AsyncResult = MagicMock()
        sys.modules["celery.result"] = celery_result
        if "celery" not in sys.modules:
            sys.modules["celery"] = types.ModuleType("celery")

        sys.modules["db.session"] = types.SimpleNamespace(get_session=_stub_get_session)
        sys.modules["core.deps"] = types.SimpleNamespace(get_current_user=_stub_get_current_user)
        sys.modules["core.rate_limit"] = types.SimpleNamespace(
            limiter=_PassthroughLimiter(),
            BULK_RATE_LIMIT="10/minute",
        )
        for pkg, rel in (("workers", "workers"), ("workers.tasks", "workers/tasks")):
            if pkg not in sys.modules or not hasattr(sys.modules[pkg], "__path__"):
                mod = types.ModuleType(pkg)
                mod.__path__ = [str(_BACKEND / rel)]
                sys.modules[pkg] = mod
        ingestion = types.ModuleType("workers.tasks.ingestion_tasks")
        ingestion.fetch_for_product = MagicMock()
        ingestion.process_pending_mentions = MagicMock()
        sys.modules["workers.tasks.ingestion_tasks"] = ingestion

        # Drop a polluted MagicMock models stub if a prior test left one.
        for key in list(sys.modules):
            if key == "models" or key.startswith("models."):
                obj = sys.modules[key]
                if isinstance(obj, MagicMock):
                    removed_models[key] = sys.modules.pop(key)

        spec = importlib.util.spec_from_file_location("sentiment_tasks_bug078", _TASKS_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module, ingestion
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
        sys.modules.update(removed_models)


_mod, _ingestion = _load_tasks()
fetch_product_mentions = _mod.fetch_product_mentions


def _session_returning(product):
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = product
    session.execute = AsyncMock(return_value=result)
    return session


@pytest.mark.asyncio
async def test_fetch_product_mentions_other_users_product_returns_403():
    """Someone else's product must be 403, not 404 (BUG-078)."""
    owner_id = uuid4()
    caller_id = uuid4()
    product_id = uuid4()

    product = MagicMock()
    product.id = product_id
    product.user_id = owner_id

    current_user = MagicMock()
    current_user.id = caller_id
    session = _session_returning(product)
    _ingestion.fetch_for_product.delay.reset_mock()

    with pytest.raises(HTTPException) as exc_info:
        await fetch_product_mentions(
            request=MagicMock(),
            product_id=product_id,
            current_user=current_user,
            session=session,
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Not your product"
    _ingestion.fetch_for_product.delay.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_product_mentions_missing_product_returns_404():
    current_user = MagicMock()
    current_user.id = uuid4()
    session = _session_returning(None)
    _ingestion.fetch_for_product.delay.reset_mock()

    with pytest.raises(HTTPException) as exc_info:
        await fetch_product_mentions(
            request=MagicMock(),
            product_id=uuid4(),
            current_user=current_user,
            session=session,
        )

    assert exc_info.value.status_code == 404
    _ingestion.fetch_for_product.delay.assert_not_called()
