"""
Regression: Shopify price writes must target the variant GID.

Writes pass link.external_variant_id through PriceUpdateRequest into
ShopifyPricingMixin.update_price, which builds gid://shopify/ProductVariant/{id}.
"""

import sys
import types
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_stubs: dict[str, types.ModuleType] = {}
_needed = [
    "httpx",
    "services.integration.circuit_breaker",
    "services.integration.http_client",
    "services.integration.schemas",
]

for _mod_name in _needed:
    if _mod_name not in sys.modules:
        _stubs[_mod_name] = types.ModuleType(_mod_name)
        sys.modules[_mod_name] = _stubs[_mod_name]

_SENTINEL = object()
_saved_attrs = {}
for _key, _attr in [
    ("services.integration.circuit_breaker", "CircuitOpenError"),
    ("services.integration.http_client", "RetryableClient"),
    ("services.integration.schemas", "PriceUpdateRequest"),
    ("services.integration.schemas", "PriceUpdateResponse"),
    ("services.integration.schemas", "PriceUpdateResult"),
]:
    if _key in sys.modules:
        _saved_attrs[(_key, _attr)] = getattr(sys.modules[_key], _attr, _SENTINEL)


class _FakeCircuitOpenError(Exception):
    pass


class _FakePriceUpdateResult:
    SUCCESS = "success"
    FAILED = "failed"
    PRODUCT_NOT_FOUND = "product_not_found"
    UNAUTHORIZED = "unauthorized"
    RATE_LIMITED = "rate_limited"


class _FakePriceUpdateRequest:
    def __init__(self, **kw):
        self.external_product_id = kw.get("external_product_id")
        self.external_variant_id = kw.get("external_variant_id")
        self.new_price = kw.get("new_price", Decimal("0"))
        self.compare_at_price = kw.get("compare_at_price")


class _FakePriceUpdateResponse:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


sys.modules["services.integration.circuit_breaker"].CircuitOpenError = _FakeCircuitOpenError
sys.modules["services.integration.schemas"].PriceUpdateResult = _FakePriceUpdateResult
sys.modules["services.integration.schemas"].PriceUpdateRequest = _FakePriceUpdateRequest
sys.modules["services.integration.schemas"].PriceUpdateResponse = _FakePriceUpdateResponse


class _FakeRetryableClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


sys.modules["services.integration.http_client"].RetryableClient = _FakeRetryableClient

from services.integration.shopify_pricing import ShopifyPricingMixin  # noqa: E402


for _name, _mod in _stubs.items():
    if _name in sys.modules and sys.modules[_name] is _mod:
        del sys.modules[_name]
for (_mod_key, _attr_name), _orig_val in _saved_attrs.items():
    if _mod_key in sys.modules:
        if _orig_val is _SENTINEL:
            try:
                delattr(sys.modules[_mod_key], _attr_name)
            except AttributeError:
                pass
        else:
            setattr(sys.modules[_mod_key], _attr_name, _orig_val)


class _Harness(ShopifyPricingMixin):
    PRICE_VERIFICATION_TOLERANCE = Decimal("0.02")
    retry_config = None

    def __init__(self):
        self._graphql = AsyncMock(
            return_value={
                "productVariantsBulkUpdate": {
                    "productVariants": [{"id": "gid://shopify/ProductVariant/999", "price": "29.99"}],
                    "userErrors": [],
                }
            }
        )
        self.fetch_single_product = AsyncMock(
            return_value=MagicMock(
                price=Decimal("19.99"),
                variants=[MagicMock(id="999", price=Decimal("29.99"))],
            )
        )

    def _get_shop_domain(self, store_url):
        return "shop.myshopify.com"

    @staticmethod
    def _gid(resource, numeric_id):
        return f"gid://shopify/{resource}/{numeric_id}"

    def _auth_headers(self, token):
        return {}


@pytest.mark.asyncio
async def test_update_price_passes_variant_gid_in_mutation():
    harness = _Harness()
    request = _FakePriceUpdateRequest(
        external_product_id="123",
        external_variant_id="999",
        new_price=Decimal("29.99"),
    )

    with patch("services.integration.shopify_pricing.asyncio.sleep", new_callable=AsyncMock):
        with patch(
            "services.integration.shopify_pricing.RetryableClient",
            _FakeRetryableClient,
        ):
            result = await harness.update_price("https://shop.myshopify.com", "token", request)

    assert result.result == _FakePriceUpdateResult.SUCCESS
    # _graphql(rc, shop_domain, access_token, mutation, variables)
    variables = harness._graphql.await_args.args[4]
    assert variables["productId"] == "gid://shopify/Product/123"
    assert variables["variants"][0]["id"] == "gid://shopify/ProductVariant/999"
