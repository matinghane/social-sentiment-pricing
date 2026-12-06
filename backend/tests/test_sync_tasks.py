"""
Tests for workers.tasks.sync_tasks exit paths.

Stored sync statuses stay idle / error / syncing.
Massa's words map as completed → idle and failed → error.
There is no stored "completed with errors" status.
"""

import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import httpx
import pytest
from celery.exceptions import SoftTimeLimitExceeded

from workers.tasks.sync_tasks import (
    _handle_sync_error,
    _orchestrate_sync,
    _sync_chunk,
)

_INTEGRATION_ID = "11111111-1111-1111-1111-111111111111"
_USER_ID = "22222222-2222-2222-2222-222222222222"


class _AsyncResultWithoutLinkError:
    """Celery 5.6 AsyncResult has no link_error. MagicMock would hide that."""

    id = "async-result-1"


def _scalars_first(obj):
    scalars = MagicMock()
    scalars.first.return_value = obj
    result = MagicMock()
    result.scalars.return_value = scalars
    return result


def _scalars_all(rows):
    scalars = MagicMock()
    scalars.all.return_value = rows
    result = MagicMock()
    result.scalars.return_value = scalars
    return result


def _session_maker(*execute_results):
    db = AsyncMock()
    db.add = MagicMock()
    if len(execute_results) == 1:
        db.execute = AsyncMock(return_value=execute_results[0])
    else:
        db.execute = AsyncMock(side_effect=list(execute_results))
    session = AsyncMock()
    session.__aenter__.return_value = db
    session.__aexit__.return_value = False
    return MagicMock(return_value=session), db


def _shopify_integration():
    return SimpleNamespace(
        id=UUID(_INTEGRATION_ID),
        user_id=UUID(_USER_ID),
        platform="shopify",
        store_url="demo.myshopify.com",
        access_token_encrypted=b"encrypted",
        sync_status="syncing",
        status="active",
        error_message=None,
        last_error=None,
        products_synced=0,
        last_sync_at=None,
    )


def _open_log():
    return SimpleNamespace(
        success=None,
        completed_at=None,
        products_created=0,
        products_updated=0,
        products_deleted=0,
        duration_seconds=None,
        error_details=None,
        started_at=datetime.now(UTC),
    )


class TestChordErrback:
    @pytest.mark.asyncio
    async def test_parallel_dispatch_attaches_errback_before_apply(self):
        integration = _shopify_integration()
        maker, _db = _session_maker(_scalars_first(integration))
        shopify = MagicMock()
        shopify.validate_token_or_raise = AsyncMock(return_value=None)
        shopify.fetch_product_cursors = AsyncMock(return_value=[None, "cursor-b", "cursor-c"])
        captured = {}

        def _fake_chord(header):
            def _apply(body):
                captured["header"] = header
                captured["callback"] = body
                return _AsyncResultWithoutLinkError()

            return _apply

        with (
            patch("workers.tasks.sync_tasks.get_task_session_maker", return_value=maker),
            patch("workers.tasks.sync_tasks.decrypt_token", return_value="token"),
            patch("workers.tasks.sync_tasks.chord", side_effect=_fake_chord),
            patch("services.integration.shopify_service.ShopifyService", return_value=shopify),
        ):
            result = await _orchestrate_sync(MagicMock(), _INTEGRATION_ID, _USER_ID)

        assert result["mode"] == "parallel"
        assert result["chunks_dispatched"] == 3
        errbacks = captured["callback"].options.get("link_error") or []
        assert errbacks, "errback must be attached on the callback signature"
        assert errbacks[0].task == "workers.tasks.sync_tasks.sync_integration_products_error"
        assert not hasattr(_AsyncResultWithoutLinkError(), "link_error")

    @pytest.mark.asyncio
    async def test_error_handler_marks_error_and_closes_log(self):
        """failed → stored status error. The handler closes the open sync log."""
        integration = _shopify_integration()
        log = _open_log()
        maker, db = _session_maker(_scalars_first(integration), _scalars_first(log))

        with patch("workers.tasks.sync_tasks.get_task_session_maker", return_value=maker):
            await _handle_sync_error(
                SimpleNamespace(id="task-1"),
                RuntimeError("chunk exhausted retries"),
                None,
                _INTEGRATION_ID,
                _USER_ID,
            )

        assert integration.sync_status == "error"
        assert integration.error_message
        assert "chunk exhausted retries" in integration.error_message
        assert log.success is False
        assert log.completed_at is not None
        assert log.error_details
        assert "Chord error" in log.error_details
        db.commit.assert_awaited()


class TestCursorFailureEndsSync:
    @pytest.mark.asyncio
    async def test_cursor_http_503_marks_sync_error_and_closes_log(self):
        """A cursor error that propagates must end the sync as error (failed)."""
        integration = _shopify_integration()
        log = _open_log()
        maker, db = _session_maker(
            _scalars_first(integration),
            _scalars_first(integration),
            _scalars_first(log),
        )
        request = httpx.Request("POST", "https://demo.myshopify.com/admin/api/graphql.json")
        response = httpx.Response(503, request=request)
        shopify = MagicMock()
        shopify.validate_token_or_raise = AsyncMock(return_value=None)
        shopify.fetch_product_cursors = AsyncMock(
            side_effect=httpx.HTTPStatusError("HTTP 503", request=request, response=response)
        )

        with (
            patch("workers.tasks.sync_tasks.get_task_session_maker", return_value=maker),
            patch("workers.tasks.sync_tasks.decrypt_token", return_value="token"),
            patch("services.integration.shopify_service.ShopifyService", return_value=shopify),
        ):
            with pytest.raises(httpx.HTTPStatusError):
                await _orchestrate_sync(MagicMock(), _INTEGRATION_ID, _USER_ID)

        assert integration.sync_status == "error"
        assert integration.error_message
        assert "503" in integration.error_message
        assert log.success is False
        assert log.completed_at is not None
        assert log.error_details
        db.commit.assert_awaited()


def _syncing_integration():
    integration = _shopify_integration()
    integration.sync_status = "syncing"
    integration.store_url = "demo.myshopify.com"
    return integration


def _mapped_pair():
    """Real Integration models after other tests have swapped in fakes.

    The class objects stay in the SQLAlchemy registry of any model that was
    mapped for real, even when models.integration.Integration is a fake and
    the sqlmodel module itself has been replaced.
    """
    from unittest.mock import Mock

    found = {}
    seen_registries = []
    for mod in list(sys.modules.values()):
        if mod is None:
            continue
        for value in list(getattr(mod, "__dict__", {}).values()):
            table = getattr(value, "__tablename__", None)
            if table in ("integrations", "integration_sync_logs"):
                found[table] = value
            if not isinstance(table, str):
                continue
            registry = getattr(value, "_sa_registry", None)
            if registry is None or registry in seen_registries or isinstance(registry, Mock):
                continue
            seen_registries.append(registry)
            mappers = getattr(registry, "mappers", None)
            if mappers is None or isinstance(mappers, Mock):
                continue
            for mapper in list(mappers):
                cls = getattr(mapper, "class_", None)
                mapped = getattr(cls, "__tablename__", None)
                if mapped in ("integrations", "integration_sync_logs"):
                    found[mapped] = cls
    integration = found.get("integrations")
    sync_log = found.get("integration_sync_logs")
    if integration is None or sync_log is None or not hasattr(integration, "sync_status"):
        raise RuntimeError("mapped integration models are not registered")
    return SimpleNamespace(Integration=integration, IntegrationSyncLog=sync_log)


class TestStuckSyncWatchdog:
    """The beat task already ends a sync whose open log is past 15 minutes."""

    @pytest.mark.asyncio
    async def test_open_log_past_deadline_marks_error_and_closes_log(self):
        integration = _syncing_integration()
        log = _open_log()
        log.started_at = datetime.now(UTC) - timedelta(minutes=20)
        maker, db = _session_maker(_scalars_all([integration]), _scalars_first(log))
        import workers.tasks.sync_verification_tasks as watchdog

        real = _mapped_pair()
        with (
            patch.object(watchdog, "Integration", real.Integration),
            patch.object(watchdog, "IntegrationSyncLog", real.IntegrationSyncLog),
            patch.object(watchdog, "get_task_session_maker", return_value=maker),
        ):
            result = await watchdog._recover_stuck_syncs()

        assert result["recovered"] == 1
        assert integration.sync_status == "error"
        assert integration.error_message
        assert log.success is False
        assert log.completed_at is not None
        assert log.error_details
        db.commit.assert_awaited()

    @pytest.mark.asyncio
    async def test_open_log_under_a_minute_is_left_alone(self):
        integration = _syncing_integration()
        log = _open_log()
        log.started_at = datetime.now(UTC) - timedelta(minutes=1)
        log.completed_at = None
        maker, db = _session_maker(_scalars_all([integration]), _scalars_first(log))
        import workers.tasks.sync_verification_tasks as watchdog

        real = _mapped_pair()
        with (
            patch.object(watchdog, "Integration", real.Integration),
            patch.object(watchdog, "IntegrationSyncLog", real.IntegrationSyncLog),
            patch.object(watchdog, "get_task_session_maker", return_value=maker),
        ):
            result = await watchdog._recover_stuck_syncs()

        assert result["recovered"] == 0
        assert result["still_running"] == 1
        assert integration.sync_status == "syncing"
        assert log.completed_at is None
        assert log.success is None
        db.commit.assert_not_awaited()


class TestChunkUpsertCommitsLinks:
    """BUG 303.02: chunk upserts must commit, or the links roll back.

    The commit is already in _sync_chunk. This test locks it in.
    Name-match fallback is out of scope.
    """

    @pytest.mark.asyncio
    async def test_chunk_upsert_commits_and_creates_link(self):
        integration = _shopify_integration()
        maker, db = _session_maker(_scalars_first(integration))
        order = []

        external = SimpleNamespace(
            id="ext-1",
            title="Widget",
            sku="SKU-1",
            price=12,
            compare_at_price=None,
            variants=None,
        )
        fetch = SimpleNamespace(success=True, products=[external], error=None)
        shopify = MagicMock()
        shopify.fetch_products = AsyncMock(return_value=fetch)

        product_repo = MagicMock()
        product_repo.find_by_sku = AsyncMock(return_value=None)
        product_repo.create = AsyncMock(return_value=SimpleNamespace(id=UUID(_USER_ID)))

        link_repo = MagicMock()
        link_repo.find_by_external_id = AsyncMock(return_value=None)
        link_repo.find_any_by_external_product = AsyncMock(return_value=None)

        async def _create_link(**kwargs):
            order.append(("link", kwargs))

        link_repo.create = AsyncMock(side_effect=_create_link)

        async def _commit():
            order.append("commit")

        db.commit = AsyncMock(side_effect=_commit)

        with (
            patch("workers.tasks.sync_tasks.get_task_session_maker", return_value=maker),
            patch("workers.tasks.sync_tasks.decrypt_token", return_value="token"),
            patch("services.integration.shopify_service.ShopifyService", return_value=shopify),
            patch(
                "services.integration.repositories.product_repo.ProductRepository",
                return_value=product_repo,
            ),
            patch(
                "services.integration.repositories.link_repo.LinkRepository",
                return_value=link_repo,
            ),
        ):
            result = await _sync_chunk(MagicMock(), _INTEGRATION_ID, _USER_ID, None, 100)

        assert result["success"] is True
        assert result["created"] == 1
        assert order[0][0] == "link"
        assert order[0][1]["external_product_id"] == "ext-1"
        assert order[0][1]["integration_id"] == integration.id
        assert order[1] == "commit"
        db.commit.assert_awaited()


class _MemoryProductRepo:
    def __init__(self):
        self.products = {}
        self.by_sku = {}

    async def find_by_sku(self, user_id, sku):
        return self.by_sku.get((user_id, sku))

    async def find_by_id(self, product_id):
        return self.products.get(product_id)

    async def create(self, **kwargs):
        product_id = UUID(int=len(self.products) + 1)
        product = SimpleNamespace(id=product_id, **kwargs)
        self.products[product_id] = product
        self.by_sku[(kwargs["user_id"], kwargs["sku"])] = product
        return product

    async def update(self, product, **kwargs):
        for key, value in kwargs.items():
            if value is not None:
                setattr(product, key, value)
        return product


class _MemoryLinkRepo:
    def __init__(self):
        self.links = []

    async def find_any_by_external_product(self, integration_id, external_product_id):
        for link in self.links:
            if link.integration_id == integration_id and link.external_product_id == external_product_id:
                return link
        return None

    async def find_by_external_id(self, integration_id, external_product_id, **_kwargs):
        for link in self.links:
            if (
                link.integration_id == integration_id
                and link.external_product_id == external_product_id
                and link.sync_enabled
            ):
                return link
        return None

    async def create(self, **kwargs):
        kwargs.setdefault("sync_enabled", True)
        link = SimpleNamespace(**kwargs)
        self.links.append(link)
        return link

    async def update_prices(self, link, **kwargs):
        for key, value in kwargs.items():
            setattr(link, key, value)
        return link

    async def count_active(self, integration_id):
        return sum(
            1
            for link in self.links
            if link.integration_id == integration_id and link.sync_enabled
        )

    async def disable_missing(self, integration_id, seen_external_ids):
        disabled = 0
        seen_products = set()
        for item in seen_external_ids:
            if isinstance(item, tuple):
                seen_products.add(str(item[0]))
            else:
                seen_products.add(str(item))
        for link in self.links:
            if link.integration_id != integration_id or not getattr(link, "sync_enabled", True):
                continue
            if str(link.external_product_id) not in seen_products:
                link.sync_enabled = False
                disabled += 1
        return disabled


def _external(external_id: str, title: str):
    from services.integration.schemas import ExternalProduct

    return ExternalProduct(id=external_id, title=title, sku=f"SKU-{external_id}", price=10.0)


class TestNamedSyncOutcomes:
    """Names match the trial checklist. Stored success is idle. Stored failure is error."""

    @pytest.mark.asyncio
    async def test_successful_sync_ends_in_final_success_state(self):
        """successful sync ends in final success state"""
        integration = _shopify_integration()
        log = _open_log()
        maker, db = _session_maker(
            _scalars_first(integration),
            _scalars_first(integration),
            _scalars_first(log),
        )
        shopify = MagicMock()
        shopify.validate_token_or_raise = AsyncMock(return_value=None)
        shopify.fetch_product_cursors = AsyncMock(return_value=[None])
        handler = MagicMock()
        handler.sync_all_products = AsyncMock(return_value=(2, 0, 0))

        with (
            patch("workers.tasks.sync_tasks.get_task_session_maker", return_value=maker),
            patch("workers.tasks.sync_tasks.decrypt_token", return_value="token"),
            patch("services.integration.shopify_service.ShopifyService", return_value=shopify),
            patch(
                "services.integration.handlers.product_sync_handler.ProductSyncHandler",
                return_value=handler,
            ),
        ):
            result = await _orchestrate_sync(MagicMock(), _INTEGRATION_ID, _USER_ID)

        assert result["success"] is True
        assert result["mode"] == "single_pass"
        assert integration.sync_status == "idle"
        assert integration.error_message is None
        assert log.success is True
        assert log.completed_at is not None
        assert log.error_details is None
        db.commit.assert_awaited()

    @pytest.mark.asyncio
    async def test_orchestrator_timeout_ends_in_failed_state_and_closes_the_log(self):
        """orchestrator timeout ends in failed state and closes the log"""
        integration = _shopify_integration()
        log = _open_log()
        maker, db = _session_maker(
            _scalars_first(integration),
            _scalars_first(integration),
            _scalars_first(log),
        )
        shopify = MagicMock()
        shopify.validate_token_or_raise = AsyncMock(return_value=None)
        shopify.fetch_product_cursors = AsyncMock(side_effect=SoftTimeLimitExceeded())

        with (
            patch("workers.tasks.sync_tasks.get_task_session_maker", return_value=maker),
            patch("workers.tasks.sync_tasks.decrypt_token", return_value="token"),
            patch("services.integration.shopify_service.ShopifyService", return_value=shopify),
        ):
            with pytest.raises(SoftTimeLimitExceeded):
                await _orchestrate_sync(MagicMock(), _INTEGRATION_ID, _USER_ID)

        assert integration.sync_status == "error"
        assert integration.error_message
        assert "timed out" in integration.error_message.lower()
        assert log.success is False
        assert log.completed_at is not None
        assert log.error_details
        assert "timed out" in log.error_details.lower()
        db.commit.assert_awaited()

    @pytest.mark.asyncio
    async def test_every_fetched_product_stays_linked_after_sync(self):
        """every fetched product stays linked after sync"""
        integration = _shopify_integration()
        maker, _db = _session_maker(_scalars_first(integration))
        fetched = [_external("101", "Hat"), _external("102", "Coat"), _external("103", "Scarf")]
        fetch = SimpleNamespace(success=True, products=fetched, error=None)
        shopify = MagicMock()
        shopify.fetch_products = AsyncMock(return_value=fetch)
        products = _MemoryProductRepo()
        links = _MemoryLinkRepo()

        with (
            patch("workers.tasks.sync_tasks.get_task_session_maker", return_value=maker),
            patch("workers.tasks.sync_tasks.decrypt_token", return_value="token"),
            patch("services.integration.shopify_service.ShopifyService", return_value=shopify),
            patch(
                "services.integration.repositories.product_repo.ProductRepository",
                return_value=products,
            ),
            patch(
                "services.integration.repositories.link_repo.LinkRepository",
                return_value=links,
            ),
        ):
            result = await _sync_chunk(MagicMock(), _INTEGRATION_ID, _USER_ID, None, 100)

        assert result["success"] is True
        assert result["created"] == 3
        linked_ids = {link.external_product_id for link in links.links if link.sync_enabled}
        assert linked_ids == {"101", "102", "103"}
        assert len(links.links) == 3
        assert all(link.integration_id == integration.id for link in links.links)
        assert len(products.products) == 3
