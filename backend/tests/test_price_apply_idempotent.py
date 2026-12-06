"""
217.05 / 217.06 — applying a recommendation is verified and idempotent.

Mock db.session before importing the service, same as the other pricing tests.
Shopify is not called; the push boundary is mocked. Two sessions share one
recommendation row and one asyncio lock so a SELECT ... FOR UPDATE is observable
without aiosqlite or Postgres.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault("DATABASE_URL", "postgresql://ssp_user:ssp_password@localhost:5432/ssp_db")
os.environ.setdefault("JWT_SECRET_KEY", secrets.token_urlsafe(32))
os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())

sys.modules["db.session"] = MagicMock()

import models.integration  # noqa: E402, F401
from models.price_recommendation import PriceRecommendation, RecommendationStatus  # noqa: E402
from models.product import Product  # noqa: E402
from services.pricing.approval_service import ApprovalError, ApprovalService  # noqa: E402
from services.pricing.ecommerce_push_service import EcommercePushService  # noqa: E402


def _recommendation(user_id, product_id, status=RecommendationStatus.PENDING):
    return PriceRecommendation(
        id=uuid4(),
        user_id=user_id,
        product_id=product_id,
        current_price=Decimal("49.99"),
        recommended_price=Decimal("59.99"),
        change_percent=Decimal("20.00"),
        confidence_score=Decimal("0.95"),
        reasoning="Competitor moved",
        status=status,
        valid_until=datetime.now(UTC) + timedelta(days=1),
    )


def _product(product_id):
    product = MagicMock()
    product.id = product_id
    product.current_price = Decimal("49.99")
    product.updated_at = None
    return product


class _Rows:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _Result:
    def __init__(self, row=None, scalar_value=0):
        self._row = row
        self._scalar = scalar_value

    def scalars(self):
        return _Rows(self._row)

    def scalar(self):
        return self._scalar


class _Session:
    """Two of these share one row. FOR UPDATE acquires the shared lock."""

    def __init__(self, shared, product):
        self.shared = shared
        self.product = product
        self.holding = False
        self.add = MagicMock()
        self.refresh = AsyncMock()

    async def execute(self, stmt):
        if getattr(stmt, "_for_update_arg", None) is not None:
            await self.shared.lock.acquire()
            self.holding = True
            self.shared.locks += 1
            return _Result(self.shared.rec)
        return _Result(None, 0)

    async def get(self, model, ident):
        if model is Product or getattr(model, "__name__", "") == "Product":
            return self.product
        return self.shared.rec

    async def commit(self):
        self._release()

    async def rollback(self):
        self._release()

    def _release(self):
        if self.holding and self.shared.lock.locked():
            self.shared.lock.release()
            self.holding = False


def _shared(rec):
    return SimpleNamespace(
        rec=rec,
        lock=asyncio.Lock(),
        locks=0,
        pushes=0,
        entered=asyncio.Event(),
        release=asyncio.Event(),
    )


async def _push(shared, _self, product):
    shared.pushes += 1
    if shared.pushes == 1:
        shared.entered.set()
        await shared.release.wait()
    return {"success": True, "platform": "shopify"}


async def _wait_until_second_attempt(shared):
    for _ in range(100):
        waiters = getattr(shared.lock, "_waiters", None)
        if (waiters and len(waiters) > 0) or shared.pushes > 1:
            return
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_reapply_same_recommendation_does_not_push():
    user_id = uuid4()
    product_id = uuid4()
    rec = _recommendation(user_id, product_id)
    product = _product(product_id)
    shared = _shared(rec)
    service = ApprovalService(_Session(shared, product))

    async def once(_self, product, write_key=None):
        shared.pushes += 1
        return {"success": True, "platform": "shopify"}

    with (
        patch.object(EcommercePushService, "push_price", once),
        patch.object(ApprovalService, "_record_decision", new=AsyncMock()),
    ):
        applied = await service.auto_approve_and_apply(rec.id, user_id)
        assert applied.status == RecommendationStatus.APPLIED
        assert shared.pushes == 1

        with pytest.raises(ApprovalError) as exc_info:
            await service.auto_approve_and_apply(rec.id, user_id)

    assert exc_info.value.error_code == "INVALID_STATUS"
    assert shared.pushes == 1


@pytest.mark.asyncio
async def test_push_verification_failure_does_not_mark_applied():
    user_id = uuid4()
    product_id = uuid4()
    rec = _recommendation(user_id, product_id)
    product = _product(product_id)
    service = ApprovalService(_Session(_shared(rec), product))

    async def failed_push(_self, product, write_key=None):
        return {
            "success": False,
            "error": "Price verification failed: Expected $59.99, but Shopify shows $49.99",
            "error_code": "PLATFORM_PUSH_FAILED",
        }

    with (
        patch.object(EcommercePushService, "push_price", failed_push),
        patch.object(ApprovalService, "_record_decision", new=AsyncMock()),
    ):
        with pytest.raises(ApprovalError) as exc_info:
            await service.auto_approve_and_apply(rec.id, user_id)

    assert exc_info.value.error_code == "PLATFORM_PUSH_FAILED"
    assert rec.status == RecommendationStatus.PENDING


@pytest.mark.asyncio
async def test_concurrent_pending_applies_result_in_one_push():
    user_id = uuid4()
    product_id = uuid4()
    rec = _recommendation(user_id, product_id)
    product = _product(product_id)
    shared = _shared(rec)
    first = ApprovalService(_Session(shared, product))
    second = ApprovalService(_Session(shared, product))

    async def push(self, product, write_key=None):
        return await _push(shared, self, product)

    with (
        patch.object(EcommercePushService, "push_price", push),
        patch.object(ApprovalService, "_record_decision", new=AsyncMock()),
    ):
        task_a = asyncio.create_task(first.auto_approve_and_apply(rec.id, user_id))
        await asyncio.wait_for(shared.entered.wait(), timeout=2)
        task_b = asyncio.create_task(second.auto_approve_and_apply(rec.id, user_id))
        await _wait_until_second_attempt(shared)
        shared.release.set()
        results = await asyncio.gather(task_a, task_b, return_exceptions=True)

    assert shared.pushes == 1, f"Shopify was pushed {shared.pushes} times for one pending recommendation"
    assert shared.locks == 2
    successes = [r for r in results if isinstance(r, PriceRecommendation)]
    errors = [r for r in results if isinstance(r, ApprovalError)]
    assert len(successes) == 1
    assert len(errors) == 1
    assert errors[0].error_code == "INVALID_STATUS"
    assert rec.status == RecommendationStatus.APPLIED
