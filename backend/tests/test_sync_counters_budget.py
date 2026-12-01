"""Sync #5, #6, and the 15-minute watchdog backstop.

Imports that pull SQLAlchemy or Celery happen inside each test so collection
does not replace the real modules before other test modules stub them.
"""

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from cryptography.fernet import Fernet

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://ssp_user:ssp_password@localhost:5432/ssp_db",
)
os.environ.setdefault("JWT_SECRET_KEY", "sync-counters-budget-test-secret-key")
os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())

# Bind a real Fernet before the autouse config mock replaces core.config.
import core.encryption  # noqa: F401


class _SessionCM:
    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _task_session_maker(session):
    """Match get_task_session_maker(): it returns a session factory."""

    def get_task_session_maker():
        return lambda: _SessionCM(session)

    return get_task_session_maker


def _scalars_first(obj):
    result = MagicMock()
    result.scalars.return_value.first.return_value = obj
    return result


def _scalars_all(rows):
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    return result


class _RecordingSession:
    """Captures statements. The first execute returns the integration row."""

    def __init__(self, integration, counts):
        self.integration = integration
        self.counts = counts
        self.statements = []
        self.committed = False

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _scalars_first(self.integration)

    def add(self, obj):
        return None

    async def commit(self):
        self.committed = True


def _sql_increments(statements):
    increments = []
    for stmt in statements:
        try:
            compiled = stmt.compile()
        except Exception:
            continue
        sql = str(compiled)
        if "products_created + " not in sql:
            continue
        increments.append((sql, compiled.params))
    return increments


class _Handler:
    def __init__(self, db, product_repo, link_repo):
        self._counts = db.counts

    async def upsert_products(self, integration, external_products):
        return self._counts


class _Shopify:
    def __init__(self, *args, **kwargs):
        pass

    async def fetch_products(self, **kwargs):
        return SimpleNamespace(success=True, products=["product"], error=None)


async def test_two_concurrent_chunks_increment_in_sql_without_losing_a_count():
    """Two chunk commits must each be `column = column + :n`, then sum."""
    import asyncio
    import sys
    import types

    from workers.tasks import sync_tasks

    handler_mod = types.ModuleType("services.integration.handlers.product_sync_handler")
    handler_mod.ProductSyncHandler = _Handler
    previous = sys.modules.get("services.integration.handlers.product_sync_handler")
    sys.modules["services.integration.handlers.product_sync_handler"] = handler_mod

    first = _RecordingSession(SimpleNamespace(store_url="a.myshopify.com", access_token_encrypted=b"t"), (2, 4, 1))
    second = _RecordingSession(SimpleNamespace(store_url="a.myshopify.com", access_token_encrypted=b"t"), (3, 5, 0))
    sessions = iter((first, second))

    def get_task_session_maker():
        session = next(sessions)
        return lambda: _SessionCM(session)

    try:
        with (
            patch.object(sync_tasks, "get_task_session_maker", get_task_session_maker),
            patch.object(sync_tasks, "decrypt_token", return_value="token"),
            patch("services.integration.shopify_service.ShopifyService", _Shopify),
        ):
            await asyncio.gather(
                sync_tasks._sync_chunk(SimpleNamespace(), str(uuid4()), str(uuid4()), "c1", 100),
                sync_tasks._sync_chunk(SimpleNamespace(), str(uuid4()), str(uuid4()), "c2", 100),
            )
    finally:
        if previous is None:
            sys.modules.pop("services.integration.handlers.product_sync_handler", None)
        else:
            sys.modules["services.integration.handlers.product_sync_handler"] = previous

    increments = _sql_increments(first.statements) + _sql_increments(second.statements)
    assert len(increments) == 2
    created = updated = deleted = 0
    for sql, params in increments:
        assert "products_updated + " in sql
        assert "products_deleted + " in sql
        assert "SET products_created=" not in sql.replace(" ", "") or "products_created + " in sql
        created += params["products_created_1"]
        updated += params["products_updated_1"]
        deleted += params["products_deleted_1"]
    # A read-modify-write would keep only one chunk's absolute total.
    assert (created, updated, deleted) == (5, 9, 1)
    assert first.committed and second.committed


async def test_completion_reads_sql_counters_instead_of_summing_chunk_dicts():
    from workers.tasks import sync_tasks

    integration = SimpleNamespace(
        sync_status="syncing",
        products_synced=0,
        last_sync_at=None,
        error_message="stale",
    )
    log = SimpleNamespace(
        success=None,
        completed_at=None,
        products_created=5,
        products_updated=4,
        products_deleted=2,
        error_details=None,
        started_at=datetime.now(UTC),
        duration_seconds=None,
    )
    calls = {"n": 0}

    async def execute(stmt):
        calls["n"] += 1
        return _scalars_first(integration if calls["n"] == 1 else log)

    session = SimpleNamespace(execute=execute, add=lambda obj: None, commit=AsyncMock())
    chunk_results = [{"success": True, "created": 1, "updated": 0, "deleted": 0}]

    with patch.object(sync_tasks, "get_task_session_maker", _task_session_maker(session)):
        summary = await sync_tasks._mark_sync_complete(chunk_results, str(uuid4()), str(uuid4()), 2)

    assert log.products_created == 5
    assert log.products_updated == 4
    assert log.products_deleted == 2
    assert integration.products_synced == 9
    assert integration.sync_status == "idle"
    assert log.success is True
    assert log.completed_at is not None
    assert summary["total_created"] == 5
    assert summary["total_updated"] == 4
    assert summary["total_deleted"] == 2
    session.commit.assert_awaited()


class _AsyncResultWithoutLinkError:
    """Celery 5.6 AsyncResult has no link_error."""

    def __getattr__(self, name):
        if name == "link_error":
            raise AttributeError("AsyncResult has no link_error")
        raise AttributeError(name)


class _CursorShopify:
    def __init__(self, *args, **kwargs):
        pass

    async def validate_token_or_raise(self, **kwargs):
        return None

    async def fetch_product_cursors(self, **kwargs):
        return ["cursor-a", "cursor-b"]


async def test_killed_chunk_uses_signature_on_error_and_marks_sync_failed():
    from models.integration import IntegrationStatus
    from workers.tasks import sync_tasks

    integration_id = str(uuid4())
    user_id = str(uuid4())
    captured = {}

    def fake_chord(_header):
        def apply(callback):
            captured["errbacks"] = list(callback.options.get("link_error") or [])
            return _AsyncResultWithoutLinkError()

        return apply

    integration = SimpleNamespace(
        platform="shopify",
        store_url="demo.myshopify.com",
        access_token_encrypted=b"enc",
        sync_status="syncing",
        status=IntegrationStatus.ACTIVE,
    )
    db = SimpleNamespace(execute=AsyncMock(return_value=_scalars_first(integration)), commit=AsyncMock())

    with (
        patch.object(sync_tasks, "chord", fake_chord),
        patch.object(sync_tasks, "decrypt_token", return_value="token"),
        patch("services.integration.shopify_service.ShopifyService", _CursorShopify),
    ):
        result = await sync_tasks._orchestrate_sync_inner(
            SimpleNamespace(),
            integration_id,
            user_id,
            _task_session_maker(db)(),
        )

    assert result["chunks_dispatched"] == 2
    assert captured["errbacks"], "error callback was not attached with on_error before the chord ran"
    assert captured["errbacks"][0].task == "workers.tasks.sync_tasks.sync_integration_products_error"

    failed = SimpleNamespace(sync_status="syncing", error_message=None, last_error=None)
    open_log = SimpleNamespace(
        success=None,
        completed_at=None,
        products_created=4,
        products_updated=1,
        products_deleted=0,
        error_details=None,
        started_at=datetime.now(UTC),
        duration_seconds=None,
    )
    calls = {"n": 0}

    async def execute(stmt):
        calls["n"] += 1
        return _scalars_first(failed if calls["n"] == 1 else open_log)

    err_session = SimpleNamespace(execute=execute, add=lambda obj: None, commit=AsyncMock())
    with patch.object(sync_tasks, "get_task_session_maker", _task_session_maker(err_session)):
        await sync_tasks._handle_sync_error(
            SimpleNamespace(id="chunk-task"),
            RuntimeError("chunk worker killed"),
            None,
            integration_id,
            user_id,
        )

    assert failed.sync_status == "error"
    assert "chunk worker killed" in failed.error_message
    assert open_log.success is False
    assert open_log.completed_at is not None
    assert "chunk worker killed" in (open_log.error_details or "")
    assert open_log.products_created == 4
    err_session.commit.assert_awaited()


class _QueryColumn:
    """Stand-in so a stubbed Integration model can build the watchdog query."""

    def __eq__(self, other):
        return ("eq", other)

    def __lt__(self, other):
        return ("lt", other)

    def is_(self, other):
        return ("is", other)

    def desc(self):
        return "desc"


def _ensure_query_attr(owner, name):
    from contextlib import nullcontext

    if hasattr(owner, name):
        return nullcontext()
    return patch.object(owner, name, _QueryColumn(), create=True)


async def test_watchdog_fails_open_sync_older_than_15_minutes_and_leaves_younger_syncing():
    """Already true on develop: the beat task is the 15-minute backstop."""
    from contextlib import ExitStack

    from workers.tasks import sync_verification_tasks as watchdog_mod
    from workers.tasks.sync_verification_tasks import (
        STUCK_SYNC_TIMEOUT_MINUTES,
        _recover_stuck_syncs,
    )

    assert STUCK_SYNC_TIMEOUT_MINUTES == 15

    old = SimpleNamespace(
        id=uuid4(),
        store_url="old.myshopify.com",
        sync_status="syncing",
        error_message=None,
    )
    young = SimpleNamespace(
        id=uuid4(),
        store_url="young.myshopify.com",
        sync_status="syncing",
        error_message=None,
    )
    old_log = SimpleNamespace(
        started_at=datetime.now(UTC) - timedelta(minutes=20),
        completed_at=None,
        success=None,
        error_details=None,
        duration_seconds=None,
    )
    young_log = SimpleNamespace(
        started_at=datetime.now(UTC) - timedelta(minutes=1),
        completed_at=None,
        success=None,
        error_details=None,
        duration_seconds=None,
    )
    session = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                _scalars_all([old, young]),
                _scalars_first(old_log),
                _scalars_first(young_log),
            ]
        ),
        add=MagicMock(),
        commit=AsyncMock(),
    )

    with ExitStack() as stack:
        # Other tests sometimes leave a fake Integration on the model module.
        # The watchdog still compares an open log's age to the 15-minute window.
        for owner, name in (
            (watchdog_mod.Integration, "sync_status"),
            (watchdog_mod.IntegrationSyncLog, "integration_id"),
            (watchdog_mod.IntegrationSyncLog, "completed_at"),
            (watchdog_mod.IntegrationSyncLog, "started_at"),
        ):
            stack.enter_context(_ensure_query_attr(owner, name))
        stack.enter_context(
            patch(
                "workers.tasks.sync_verification_tasks.get_task_session_maker",
                _task_session_maker(session),
            )
        )
        result = await _recover_stuck_syncs()

    assert old.sync_status == "error"
    assert old_log.success is False
    assert old_log.completed_at is not None
    assert young.sync_status == "syncing"
    assert young_log.completed_at is None
    assert result["recovered"] == 1
    assert result["still_running"] == 1
    session.commit.assert_awaited()
