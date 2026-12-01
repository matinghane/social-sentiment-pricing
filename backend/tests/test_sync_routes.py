"""
Route tests for api.v1.routes.integrations.sync.

Stored sync statuses stay idle / error / syncing.
failed → error.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from kombu.exceptions import OperationalError
from starlette.requests import Request

from models.integration import IntegrationStatus, IntegrationSyncLog
from schemas.integration import SyncTriggerRequest

# Import trigger_sync inside the test. Importing api.v1.routes.integrations
# at collection time loads oauth.py, which reads IntegrationStatus.DISCONNECTED.
# Earlier test modules temporarily replace that enum with a fake that has no
# DISCONNECTED, and collection then errors. The fakes are restored before tests run.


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

        from api.v1.routes.integrations.sync import trigger_sync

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
