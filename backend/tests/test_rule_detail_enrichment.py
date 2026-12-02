"""
217.04: GET /rules/{id} includes competitor_name and linked products.
"""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from models.pricing_rule import RuleAction, RuleType
from schemas.pricing import PricingRuleResponse, RuleLinkedProduct


USER_ID = uuid4()
RULE_ID = uuid4()
COMP_ID = uuid4()
PROD_A = uuid4()
PROD_B = uuid4()


def _base_rule_data(**overrides):
    data = {
        "id": RULE_ID,
        "user_id": USER_ID,
        "product_id": None,
        "applies_to_all_products": False,
        "applies_to_products": [str(PROD_A), str(PROD_B)],
        "applies_to_categories": None,
        "name": "Match Amazon",
        "description": None,
        "rule_type": RuleType.COMPETITOR_RELATIVE,
        "is_active": True,
        "priority": 1,
        "sentiment_threshold": None,
        "sentiment_direction": None,
        "competitor_id": COMP_ID,
        "competitor_margin_percent": Decimal("5"),
        "price_position": "below",
        "time_days": None,
        "time_start": None,
        "time_end": None,
        "volume_threshold": None,
        "volume_window_hours": None,
        "viral_threshold_reach": None,
        "viral_threshold_engagement": None,
        "viral_sentiment_min": None,
        "action": RuleAction.MATCH_COMPETITOR,
        "action_value": Decimal("0"),
        "min_price": None,
        "max_price": None,
        "max_change_percent": Decimal("15"),
        "cooldown_hours": 24,
        "last_triggered_at": None,
        "created_at": datetime.now(UTC),
        "updated_at": None,
    }
    data.update(overrides)
    return data


def _make_rule(**overrides):
    return SimpleNamespace(**_base_rule_data(**overrides))


class TestPricingRuleDetailApiShape:
    def test_response_includes_competitor_name_and_products(self):
        r = PricingRuleResponse(
            **_base_rule_data(
                competitor_name="Amazon",
                products=[
                    RuleLinkedProduct(id=PROD_A, name="Widget A"),
                    RuleLinkedProduct(id=PROD_B, name="Widget B"),
                ],
            )
        )
        payload = r.model_dump(mode="json")
        assert "competitor_name" in payload
        assert "products" in payload
        assert payload["competitor_name"] == "Amazon"
        assert payload["products"] == [
            {"id": str(PROD_A), "name": "Widget A"},
            {"id": str(PROD_B), "name": "Widget B"},
        ]

    def test_enrichment_fields_default_empty(self):
        r = PricingRuleResponse(**_base_rule_data(competitor_id=None, applies_to_products=None))
        payload = r.model_dump(mode="json")
        assert payload["competitor_name"] is None
        assert payload["products"] == []


@pytest.mark.asyncio
async def test_enrich_rule_response_resolves_names():
    from models.competitor import Competitor
    from models.product import Product
    from services.pricing.rule_detail import enrich_rule_response

    rule = _make_rule()
    competitor = SimpleNamespace(user_id=USER_ID, name="Amazon")
    product_a = SimpleNamespace(id=PROD_A, user_id=USER_ID, name="Widget A")
    product_b = SimpleNamespace(id=PROD_B, user_id=USER_ID, name="Widget B")

    async def fake_get(model, entity_id):
        if model is Competitor and entity_id == COMP_ID:
            return competitor
        if model is Product and entity_id == PROD_A:
            return product_a
        if model is Product and entity_id == PROD_B:
            return product_b
        return None

    db = AsyncMock()
    db.get = AsyncMock(side_effect=fake_get)

    result = await enrich_rule_response(rule, db, USER_ID)
    payload = result.model_dump(mode="json")

    assert payload["competitor_name"] == "Amazon"
    assert payload["products"] == [
        {"id": str(PROD_A), "name": "Widget A"},
        {"id": str(PROD_B), "name": "Widget B"},
    ]
