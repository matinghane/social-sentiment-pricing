"""
Route tests for api.v1.routes.integrations.sync.

Stored sync statuses stay idle / error / syncing.
failed → error.
"""

import importlib.util
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from kombu.exceptions import OperationalError
from starlette.requests import Request

from schemas.integration import SyncTriggerRequest


def _status_enum():
    from enum import StrEnum

    return StrEnum(
        "IntegrationStatus",
        {
            "ACTIVE": "active",
            "ERROR": "error",
            "PAUSED": "paused",
            "DISCONNECTED": "disconnected",
        },
    )


def _real_integration_module():
    """Mapped integration models, even if a previous test left a fake."""
    import models.integration as current

    integration = getattr(current, "Integration", None)
    status = getattr(current, "IntegrationStatus", None)
    sync_log = getattr(current, "IntegrationSyncLog", None)
    if (
        integration is not None
        and hasattr(integration, "__table__")
        and status is not None
        and hasattr(status, "ERROR")
        and hasattr(status, "DISCONNECTED")
        and sync_log is not None
        and hasattr(sync_log, "__table__")
    ):
        return current

    if integration is None or not hasattr(integration, "__table__") or sync_log is None or not hasattr(sync_log, "__table__"):
        from sqlmodel import SQLModel

        found = {mapper.class_.__name__: mapper.class_ for mapper in SQLModel._sa_registry.mappers}
        if "Integration" in found and "IntegrationSyncLog" in found:
            integration = found["Integration"]
            sync_log = found["IntegrationSyncLog"]
        else:
            path = os.path.abspath(
                os.path.join(os.path.dirname(__file__), "..", "models", "integration.py")
            )
            spec = importlib.util.spec_from_file_location("_trial_route_integration", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

    if status is None or not hasattr(status, "ERROR") or not hasattr(status, "DISCONNECTED"):
        status = _status_enum()
    return SimpleNamespace(Integration=integration, IntegrationStatus=status, IntegrationSyncLog=sync_log)


def _load_trigger_sync():
    """Load sync.py without importing the integrations package.

    The package __init__ imports oauth.py, which reads
    IntegrationStatus.DISCONNECTED. Other tests replace that enum with a
    fake that has no DISCONNECTED member.
    """
    import models.integration as integration_models

    saved = {
        name: getattr(integration_models, name, None)
        for name in ("Integration", "IntegrationStatus", "IntegrationSyncLog")
    }
    status = saved["IntegrationStatus"]
    sync_log = saved["IntegrationSyncLog"]
    needs_real = (
        status is None
        or not hasattr(status, "ERROR")
        or sync_log is None
        or not hasattr(sync_log, "__table__")
    )
    if needs_real:
        real = _real_integration_module()
        integration_models.Integration = real.Integration
        integration_models.IntegrationStatus = real.IntegrationStatus
        integration_models.IntegrationSyncLog = real.IntegrationSyncLog

    # Importing the route loads SyncService and binds whatever Integration
    # class is installed at that moment. Drop the cached module so
    # test_sync_service can import it again against the fakes it installs.
    # This route keeps the class object it already loaded.
    route_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "api", "v1", "routes", "integrations", "sync.py")
    )
    spec = importlib.util.spec_from_file_location("_trial_sync_route", route_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_trial_sync_route"] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if needs_real:
            for name, value in saved.items():
                if value is None:
                    if hasattr(integration_models, name):
                        delattr(integration_models, name)
                else:
                    setattr(integration_models, name, value)
        sys.modules.pop("services.integration.sync_service", None)
        package = sys.modules.get("services.integration")
        if package is not None:
            package.__dict__.pop("SyncService", None)
            package.__dict__.pop("SyncTemporarilyUnavailable", None)
    return module.trigger_sync, module.IntegrationSyncLog, module.IntegrationStatus


# Load while settings are still real. The autouse config mock replaces
# core.config before each test, and importing this route then cannot build
# the database engine or the encryption key.
trigger_sync, IntegrationSyncLog, IntegrationStatus = _load_trigger_sync()


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/integrations/x/sync",
            "headers": [],
            "client": ("127.0.0.1", 5000),
            "scheme": "http",
            "server": ("test", 80),
        }
    )


def _scalars_first(obj):
    scalars = MagicMock()
    scalars.first.return_value = obj
    result = MagicMock()
    result.scalars.return_value = scalars
    return result


class TestTriggerSyncDispatchFailure:
    @pytest.mark.asyncio
    async def test_broker_down_returns_503_and_closes_log(self):
        integration_id = uuid4()
        user_id = uuid4()
        integration = SimpleNamespace(
            id=integration_id,
            user_id=user_id,
            status=IntegrationStatus.ACTIVE,
            sync_status="idle",
            last_sync_at=None,
            products_synced=0,
            store_url="demo.myshopify.com",
            error_message=None,
        )
        added = []
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_scalars_first(integration))
        db.add = MagicMock(side_effect=added.append)

        with patch(
            "workers.tasks.sync_tasks.sync_integration_products.apply_async",
            side_effect=OperationalError("Error 111 connecting to localhost:6379"),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await trigger_sync(
                    _request(),
                    integration_id,
                    SyncTriggerRequest(sync_type="full"),
                    db,
                    SimpleNamespace(id=user_id),
                )

        assert exc_info.value.status_code == 503
        assert exc_info.value.detail
        assert integration.sync_status == "error"
        assert integration.error_message
        logs = [obj for obj in added if isinstance(obj, IntegrationSyncLog)]
        assert logs
        log = logs[0]
        assert all(item is log for item in logs)
        assert log.completed_at is not None
        assert log.success is False
        assert log.error_details
        assert db.commit.await_count >= 2


class TestSecondSyncWhileOneIsRunning:
    @pytest.mark.asyncio
    async def test_second_sync_while_one_is_running_does_not_duplicate_products(self):
        """second sync while one is running does not duplicate products"""
        integration_id = uuid4()
        user_id = uuid4()
        integration = SimpleNamespace(
            id=integration_id,
            user_id=user_id,
            status=IntegrationStatus.ACTIVE,
            sync_status="syncing",
            last_sync_at=None,
            products_synced=2,
            store_url="demo.myshopify.com",
            error_message=None,
        )
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_scalars_first(integration))
        db.add = MagicMock()

        with patch(
            "workers.tasks.sync_tasks.sync_integration_products.apply_async",
        ) as apply_async:
            with pytest.raises(HTTPException) as exc_info:
                await trigger_sync(
                    _request(),
                    integration_id,
                    SyncTriggerRequest(sync_type="full"),
                    db,
                    SimpleNamespace(id=user_id),
                )

        assert exc_info.value.status_code == 400
        assert "already in progress" in str(exc_info.value.detail).lower()
        apply_async.assert_not_called()
        db.add.assert_not_called()
        db.commit.assert_not_awaited()
        assert integration.sync_status == "syncing"
        assert integration.products_synced == 2
