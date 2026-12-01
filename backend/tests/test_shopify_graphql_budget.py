"""Sync #7: one Shopify GraphQL budget per shop, from throttleStatus, in Redis."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from services.integration.rate_limit import RateLimitTracker


class FakeRedis:
    def __init__(self):
        self.values: dict[str, str] = {}

    async def get(self, key: str):
        return self.values.get(key)

    async def set(self, key: str, value: str):
        self.values[key] = value


def _throttle_body(currently_available, shop_maximum=1000, restore_rate=50):
    return {
        "data": {"shop": {"id": "gid://shopify/Shop/1"}},
        "extensions": {
            "cost": {
                "throttleStatus": {
                    "maximumAvailable": shop_maximum,
                    "currentlyAvailable": currently_available,
                    "restoreRate": restore_rate,
                }
            }
        },
    }


def _budget(redis):
    from services.integration.rate_limit import ShopifyGraphQLBudget

    return ShopifyGraphQLBudget(redis)


async def test_two_callers_share_one_shop_budget_and_a_second_shop_has_its_own_key():
    redis = FakeRedis()
    caller_a = _budget(redis)
    caller_b = _budget(redis)

    await caller_a.record_response("Alpha.myshopify.com", _throttle_body(990))
    assert await caller_a.remaining("alpha.myshopify.com") == 990
    assert await caller_b.remaining("https://alpha.myshopify.com") == 990

    await caller_b.record_response("beta.myshopify.com", _throttle_body(40))
    assert await caller_a.remaining("alpha.myshopify.com") == 990
    assert await caller_b.remaining("beta.myshopify.com") == 40
    assert len(redis.values) == 2
    assert set(redis.values) == {
        caller_a.budget_key("alpha.myshopify.com"),
        caller_a.budget_key("beta.myshopify.com"),
    }


async def test_missing_throttle_status_is_logged_and_not_unlimited(caplog):
    redis = FakeRedis()
    budget = _budget(redis)

    with caplog.at_level(logging.ERROR):
        await budget.record_response("alpha.myshopify.com", {"data": {"shop": {"id": "1"}}})

    assert any("throttleStatus" in rec.message for rec in caplog.records)
    assert await budget.remaining("alpha.myshopify.com") == 0
    stored = json.loads(next(iter(redis.values.values())))
    assert stored.get("unlimited") is not True
    assert stored["currentlyAvailable"] == 0


async def test_graphql_call_writes_the_shared_shop_budget():
    from services.integration import shopify_service as shopify_mod

    redis = FakeRedis()
    budget = _budget(redis)
    previous = shopify_mod.shopify_graphql_budget
    shopify_mod.shopify_graphql_budget = budget
    try:
        response = MagicMock()
        response.json.return_value = _throttle_body(1500, shop_maximum=2000, restore_rate=100)
        rc = SimpleNamespace(post=AsyncMock(return_value=response))
        data = await shopify_mod.ShopifyService()._graphql(
            rc,
            "alpha.myshopify.com",
            "token",
            "{ shop { id } }",
        )
    finally:
        shopify_mod.shopify_graphql_budget = previous

    assert data == {"shop": {"id": "gid://shopify/Shop/1"}}
    other = _budget(redis)
    assert await other.remaining("alpha.myshopify.com") == 1500


async def test_woocommerce_header_path_does_not_touch_the_graphql_budget():
    redis = FakeRedis()
    budget = _budget(redis)
    tracker = RateLimitTracker()

    await tracker.update_from_response(
        "https://woo.example",
        {"X-Shopify-Shop-Api-Call-Limit": "1/40"},
        platform="woocommerce",
    )

    assert redis.values == {}
    assert await budget.remaining("https://woo.example") is None
    state = await tracker.get_state("https://woo.example")
    assert state.remaining is None


def test_budget_module_does_not_log_a_redis_url():
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "services" / "integration" / "rate_limit.py"
    text = source.read_text()
    assert "logger" in text
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith('"""') or stripped.startswith("'''"):
            continue
        if "logger." in stripped or "print(" in stripped:
            assert "REDIS_URL" not in stripped
            assert "redis://" not in stripped
