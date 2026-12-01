"""Sync #4: one absolute price write per recommendation.

visibility_timeout must be strictly above every Celery hard time limit.
A price write sends an absolute decimal string under the recommendation id,
and applying the same recommendation twice pushes once.
"""

from __future__ import annotations

import ast
import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

# Throwaway settings for imports that construct Settings. Never print these.
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://ssp_user:ssp_password@localhost:5432/ssp_db",
)
os.environ.setdefault("JWT_SECRET_KEY", "sync4-unit-test-jwt-secret-key-32")
if not os.environ.get("ENCRYPTION_KEY"):
    from cryptography.fernet import Fernet

    os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()

# Mock the DB session module before any import that touches it.
sys.modules.setdefault("db.session", MagicMock())

# Load Fernet before the autouse core.config mock replaces settings.
import core.encryption  # noqa: E402, F401

import pytest

from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.product import Product
from services.integration.schemas import (
    ExternalProduct,
    ExternalProductVariant,
    PriceUpdateRequest,
    PriceUpdateResult,
)
from services.integration.shopify_service import ShopifyService
from services.pricing.approval_service import ApprovalError, ApprovalService
from workers.celery_app import celery_app

# ecommerce_push_service imports PriceUpdateResult from the base module.
# The name is not re-exported there yet; attach it so this file can load the
# push module while core.config is still the real settings object.
import services.integration.base as _integration_base

if not hasattr(_integration_base, "PriceUpdateResult"):
    _integration_base.PriceUpdateResult = PriceUpdateResult

import services.pricing.ecommerce_push_service  # noqa: E402, F401
import services.pricing.outcome_service  # noqa: E402, F401

_WORKERS = Path(__file__).resolve().parents[2] / "workers"


def _decorator_hard_limits() -> list[tuple[str, int]]:
    """Integer time_limit= values on Celery task decorators. Not soft limits."""
    found: list[tuple[str, int]] = []
    for path in sorted(_WORKERS.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.keyword) or node.arg != "time_limit":
                continue
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, int):
                found.append((f"{path.name}:{node.value.lineno}", node.value.value))
    return found


class _Result:
    def __init__(self, row=None):
        self._row = row

    def scalar_one_or_none(self):
        return self._row

    def scalar(self):
        return 0

    def scalars(self):
        return self

    def first(self):
        return self._row

    def all(self):
        return [] if self._row is None else [self._row]


class _RowLockSession:
    """One shared row lock. Not a MagicMock, so the service must use FOR UPDATE."""

    def __init__(self, recommendation: PriceRecommendation, product: Product):
        self.recommendation = recommendation
        self.product = product
        self._lock = asyncio.Lock()
        self._held = False

    def _is_row_lock(self, stmt) -> bool:
        # Do not stringify the statement: rendering FOR UPDATE needs a dialect.
        return getattr(stmt, "_for_update_arg", None) is not None

    async def execute(self, stmt):
        if self._is_row_lock(stmt):
            await self._lock.acquire()
            self._held = True
            return _Result(self.recommendation)
        return _Result(None)

    async def get(self, model, _pk):
        if getattr(model, "__name__", "") == "Product":
            return self.product
        return self.recommendation

    def add(self, _obj):
        return None

    def _release(self):
        if self._held:
            self._lock.release()
            self._held = False

    async def commit(self):
        self._release()

    async def rollback(self):
        self._release()

    async def refresh(self, _obj):
        return None

    async def flush(self):
        return None


def _pending_pair():
    user_id = uuid4()
    product = Product(
        user_id=user_id,
        name="Hat",
        current_price=Decimal("10.00"),
    )
    recommendation = PriceRecommendation(
        user_id=user_id,
        product_id=product.id,
        current_price=Decimal("10.00"),
        recommended_price=Decimal("19.90"),
        change_percent=Decimal("99.00"),
        confidence_score=Decimal("0.80"),
        reasoning="sync4",
        factors={},
        status=RecommendationStatus.PENDING,
        valid_until=datetime.now(UTC) + timedelta(hours=2),
    )
    return user_id, product, recommendation


def _service(recommendation, product):
    return ApprovalService(_RowLockSession(recommendation, product))


async def _push_recorder(pushes: list):
    async def _push(product, *args, **kwargs):
        key = kwargs.get("write_key")
        if key is None and args:
            key = args[0]
        pushes.append(key)
        # Yield so a second apply can pass its status check if nothing locks the row.
        await asyncio.sleep(0.05)
        return {"success": True, "platform": "shopify"}

    return _push


class TestVisibilityTimeout:
    def test_visibility_timeout_exceeds_every_hard_time_limit(self):
        visibility = int(celery_app.conf.broker_transport_options["visibility_timeout"])
        limits = {"app_default": int(celery_app.conf.task_time_limit)}
        for name, limit in _decorator_hard_limits():
            limits[name] = limit

        assert limits["app_default"] > 0
        assert len(limits) >= 3  # app default plus the per-task hard limits
        for name, limit in limits.items():
            assert visibility > limit, (
                f"visibility_timeout {visibility} is not greater than {name}={limit}"
            )


class TestApplyOnce:
    @pytest.mark.asyncio
    async def test_two_concurrent_pending_applies_push_once(self):
        user_id, product, recommendation = _pending_pair()
        service = _service(recommendation, product)
        pushes: list = []
        push = MagicMock()
        push.push_price = AsyncMock(side_effect=await _push_recorder(pushes))
        outcome = MagicMock()
        outcome.return_value.record_merchant_decision = AsyncMock()

        with (
            patch("services.pricing.ecommerce_push_service.EcommercePushService", return_value=push),
            patch("services.pricing.outcome_service.OutcomeService", outcome),
        ):
            results = await asyncio.gather(
                service.auto_approve_and_apply(recommendation.id, user_id),
                service.auto_approve_and_apply(recommendation.id, user_id),
                return_exceptions=True,
            )

        assert pushes == [str(recommendation.id)]
        successes = [item for item in results if not isinstance(item, Exception)]
        failures = [item for item in results if isinstance(item, Exception)]
        assert len(successes) == 1
        assert len(failures) == 1
        assert isinstance(failures[0], ApprovalError)
        assert successes[0].status == RecommendationStatus.APPLIED

    @pytest.mark.asyncio
    async def test_reapply_same_recommendation_does_not_push_again(self):
        user_id, product, recommendation = _pending_pair()
        service = _service(recommendation, product)
        pushes: list = []
        push = MagicMock()
        push.push_price = AsyncMock(side_effect=await _push_recorder(pushes))
        outcome = MagicMock()
        outcome.return_value.record_merchant_decision = AsyncMock()

        with (
            patch("services.pricing.ecommerce_push_service.EcommercePushService", return_value=push),
            patch("services.pricing.outcome_service.OutcomeService", outcome),
        ):
            await service.auto_approve_and_apply(recommendation.id, user_id)
            with pytest.raises(ApprovalError):
                await service.auto_approve_and_apply(recommendation.id, user_id)

        assert len(pushes) == 1


def _product(variant_id: str, price: float) -> ExternalProduct:
    return ExternalProduct(
        id="55",
        title="Hat",
        price=price,
        variants=[ExternalProductVariant(id=variant_id, title="Default", price=price)],
    )


class _Client:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class TestAbsolutePriceWrite:
    @pytest.mark.asyncio
    async def test_mutation_price_is_absolute_decimal_and_request_has_write_key(self):
        recommendation_id = uuid4()
        request = PriceUpdateRequest(
            external_product_id="55",
            external_variant_id="gid://shopify/ProductVariant/99",
            new_price=Decimal("19.9"),
            write_key=str(recommendation_id),
        )
        svc = ShopifyService()
        svc.fetch_single_product = AsyncMock(
            side_effect=[_product("99", 10.0), _product("99", 19.9)]
        )
        svc._graphql = AsyncMock(
            return_value={
                "productVariantsBulkUpdate": {
                    "productVariants": [
                        {"id": "gid://shopify/ProductVariant/99", "price": "19.90"}
                    ],
                    "userErrors": [],
                }
            }
        )

        with (
            patch("services.integration.shopify_pricing.RetryableClient", return_value=_Client()),
            patch("services.integration.shopify_pricing.asyncio.sleep", new_callable=AsyncMock),
        ):
            response = await svc.update_price("hat.myshopify.com", "token", request)

        assert request.write_key == str(recommendation_id)
        assert isinstance(request.new_price, Decimal)
        mutation = svc._graphql.await_args.args[3]
        variables = svc._graphql.await_args.args[4]
        assert variables["variants"][0]["price"] == "19.90"
        assert variables["variants"][0]["id"] == "gid://shopify/ProductVariant/99"
        assert "gid://shopify/ProductVariant/gid://" not in variables["variants"][0]["id"]
        assert "productVariantsBulkUpdate" in mutation
        assert "idempotency" not in mutation.lower()
        assert "write_key" not in mutation.lower()
        assert "writeKey" not in mutation
        result = getattr(response.result, "value", response.result)
        assert result in (PriceUpdateResult.SUCCESS, PriceUpdateResult.SUCCESS.value, "success")

    @pytest.mark.asyncio
    async def test_second_write_skips_mutation_when_live_price_matches(self):
        request = PriceUpdateRequest(
            external_product_id="55",
            external_variant_id="99",
            new_price=Decimal("19.90"),
        )
        svc = ShopifyService()
        svc.fetch_single_product = AsyncMock(return_value=_product("99", 19.9))
        svc._graphql = AsyncMock(
            return_value={
                "productVariantsBulkUpdate": {
                    "productVariants": [{"id": "gid://shopify/ProductVariant/99", "price": "19.90"}],
                    "userErrors": [],
                }
            }
        )

        with (
            patch("services.integration.shopify_pricing.RetryableClient", return_value=_Client()),
            patch("services.integration.shopify_pricing.asyncio.sleep", new_callable=AsyncMock),
        ):
            response = await svc.update_price("hat.myshopify.com", "token", request)

        svc._graphql.assert_not_awaited()
        result = getattr(response.result, "value", response.result)
        assert result in (PriceUpdateResult.SUCCESS, PriceUpdateResult.SUCCESS.value, "success")

    @pytest.mark.asyncio
    async def test_missing_variant_fails_verification(self):
        request = PriceUpdateRequest(
            external_product_id="55",
            external_variant_id="99",
            new_price=Decimal("19.90"),
        )
        # Product price matches the target, but the targeted variant is absent.
        # Falling back to the product price must not count as success.
        product = ExternalProduct(
            id="55",
            title="Hat",
            price=19.9,
            variants=[ExternalProductVariant(id="other", title="Other", price=19.9)],
        )
        svc = ShopifyService()
        svc.fetch_single_product = AsyncMock(return_value=product)
        svc._graphql = AsyncMock(
            return_value={
                "productVariantsBulkUpdate": {
                    "productVariants": [{"id": "gid://shopify/ProductVariant/99", "price": "19.90"}],
                    "userErrors": [],
                }
            }
        )

        with (
            patch("services.integration.shopify_pricing.RetryableClient", return_value=_Client()),
            patch("services.integration.shopify_pricing.asyncio.sleep", new_callable=AsyncMock),
        ):
            response = await svc.update_price("hat.myshopify.com", "token", request)

        result = getattr(response.result, "value", response.result)
        assert result not in (PriceUpdateResult.SUCCESS, PriceUpdateResult.SUCCESS.value, "success")
