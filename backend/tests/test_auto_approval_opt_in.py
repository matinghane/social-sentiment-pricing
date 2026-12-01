"""
C5 / BUG-054: auto-approval stays off unless the merchant opted in,
the change is inside the merchant's percent range, the recommendation
has the numbers it needs, and the product is not locked.

"Locked" is not a column. These tests treat Product.auto_pricing_enabled
False as locked. "Missing data" means change percent, confidence, or
current price is absent.
"""

import sys
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

sys.modules["db.session"] = MagicMock()
sys.modules.pop("services.pricing.approval_service", None)

import models.integration  # noqa: F401
from models.price_recommendation import RecommendationStatus
from models.pricing_settings import PricingSettings
from services.pricing.approval_service import ApprovalService


def _settings(
    *,
    enabled=True,
    max_increase=Decimal("5.0"),
    max_decrease=Decimal("10.0"),
    min_confidence=Decimal("0.70"),
    require_above=None,
):
    settings = MagicMock()
    settings.auto_approve_enabled = enabled
    settings.auto_approve_max_increase = max_increase
    settings.auto_approve_max_decrease = max_decrease
    settings.auto_approve_min_confidence = min_confidence
    settings.require_approval_above_price = require_above
    return settings


def _recommendation(
    *,
    change_percent=Decimal("3.00"),
    confidence_score=Decimal("0.80"),
    current_price=Decimal("100.00"),
    recommended_price=Decimal("103.00"),
):
    rec = MagicMock()
    rec.id = uuid4()
    rec.user_id = uuid4()
    rec.product_id = uuid4()
    rec.status = RecommendationStatus.PENDING
    rec.change_percent = change_percent
    rec.confidence_score = confidence_score
    rec.current_price = current_price
    rec.recommended_price = recommended_price
    rec.rejection_reason = None
    return rec


def _product(*, auto_pricing_enabled=True):
    product = MagicMock()
    product.id = uuid4()
    product.auto_pricing_enabled = auto_pricing_enabled
    product.current_price = Decimal("100.00")
    return product


async def _run(rec, settings, product):
    db = AsyncMock()
    pending = MagicMock()
    pending.scalars.return_value.all.return_value = [rec]
    db.execute = AsyncMock(return_value=pending)
    db.get = AsyncMock(return_value=product)
    db.add = MagicMock()
    db.flush = AsyncMock()

    service = ApprovalService(db)
    service._get_user_settings = AsyncMock(return_value=settings)
    service.auto_approve_and_apply = AsyncMock(return_value=rec)
    applied = await service.process_auto_approvals(uuid4())
    return applied, service


class TestNewSettingsDefaultOff:
    def test_model_field_default_is_off(self):
        assert PricingSettings.model_fields["auto_approve_enabled"].default is False

    def test_new_row_is_off(self):
        row = PricingSettings(user_id=uuid4())
        assert row.auto_approve_enabled is False


class TestProcessAutoApprovals:
    @pytest.mark.asyncio
    async def test_opted_out_applies_nothing(self):
        rec = _recommendation()
        applied, service = await _run(rec, _settings(enabled=False), _product())
        assert applied == []
        service.auto_approve_and_apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_inside_increase_range_is_applied(self):
        rec = _recommendation(change_percent=Decimal("3.00"), recommended_price=Decimal("103.00"))
        applied, service = await _run(rec, _settings(), _product(auto_pricing_enabled=True))
        assert applied == [rec]
        service.auto_approve_and_apply.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_inside_decrease_range_is_applied(self):
        rec = _recommendation(change_percent=Decimal("-4.00"), recommended_price=Decimal("96.00"))
        applied, service = await _run(rec, _settings(), _product(auto_pricing_enabled=True))
        assert applied == [rec]
        service.auto_approve_and_apply.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_outside_increase_range_is_not_applied(self):
        rec = _recommendation(change_percent=Decimal("8.00"), recommended_price=Decimal("108.00"))
        applied, service = await _run(rec, _settings(max_increase=Decimal("5.0")), _product())
        assert applied == []
        service.auto_approve_and_apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_outside_decrease_range_is_not_applied(self):
        rec = _recommendation(change_percent=Decimal("-15.00"), recommended_price=Decimal("85.00"))
        applied, service = await _run(rec, _settings(max_decrease=Decimal("10.0")), _product())
        assert applied == []
        service.auto_approve_and_apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_increase_at_max_is_applied(self):
        rec = _recommendation(change_percent=Decimal("5.00"), recommended_price=Decimal("105.00"))
        applied, service = await _run(rec, _settings(max_increase=Decimal("5.0")), _product())
        assert applied == [rec]
        service.auto_approve_and_apply.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_missing_confidence_is_not_applied(self):
        rec = _recommendation(confidence_score=None)
        applied, service = await _run(rec, _settings(), _product())
        assert applied == []
        service.auto_approve_and_apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_current_price_is_not_applied(self):
        rec = _recommendation(current_price=None)
        applied, service = await _run(rec, _settings(), _product())
        assert applied == []
        service.auto_approve_and_apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_recommended_price_is_not_applied(self):
        rec = _recommendation(recommended_price=None)
        applied, service = await _run(rec, _settings(), _product())
        assert applied == []
        service.auto_approve_and_apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_locked_product_is_not_applied(self):
        rec = _recommendation()
        applied, service = await _run(rec, _settings(), _product(auto_pricing_enabled=False))
        assert applied == []
        service.auto_approve_and_apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_prices_stay_decimal(self):
        rec = _recommendation()
        await _run(rec, _settings(), _product())
        assert isinstance(rec.current_price, Decimal)
        assert isinstance(rec.recommended_price, Decimal)
        assert isinstance(rec.change_percent, Decimal)
