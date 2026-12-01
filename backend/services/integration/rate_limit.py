# backend/services/integration/rate_limit.py

"""
Rate limit tracking for e-commerce APIs.

Proactively tracks API rate limits to avoid hitting them.
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

logger = logging.getLogger(__name__)


@dataclass
class RateLimitState:
    """Track rate limit state for a store"""

    remaining: int | None = None
    limit: int | None = None
    reset_at: datetime | None = None
    is_limited: bool = False
    last_request_at: datetime | None = None

    def update_from_shopify_headers(self, headers: dict):
        """Update state from Shopify response headers"""
        # Shopify: X-Shopify-Shop-Api-Call-Limit: 39/40
        call_limit = headers.get("X-Shopify-Shop-Api-Call-Limit")
        if call_limit and "/" in call_limit:
            current, limit = call_limit.split("/")
            self.remaining = int(limit) - int(current)
            self.limit = int(limit)
            self.is_limited = self.remaining <= 2
        self.last_request_at = datetime.now(UTC)

    def update_from_woocommerce_headers(self, headers: dict):
        """Update state from WooCommerce response headers"""
        # WooCommerce doesn't have standard rate limit headers
        self.last_request_at = datetime.now(UTC)

    def mark_rate_limited(self, retry_after: int | None = None):
        """Mark as rate limited (e.g., after receiving 429)"""
        from datetime import timedelta

        self.is_limited = True
        if retry_after:
            self.reset_at = datetime.now(UTC) + timedelta(seconds=retry_after)

    def should_wait(self) -> bool:
        """Check if we should wait before making a request"""
        if self.is_limited:
            if self.reset_at and datetime.now(UTC) > self.reset_at:
                self.is_limited = False
                return False
            return True
        return False

    def get_wait_time(self) -> float:
        """Get recommended wait time in seconds"""
        if not self.is_limited:
            return 0.0
        if self.reset_at:
            delta = (self.reset_at - datetime.now(UTC)).total_seconds()
            return max(0.0, delta)
        return 1.0


class RateLimitTracker:
    """
    Track rate limits per store to proactively avoid hitting limits.
    Thread-safe for use across async tasks.
    """

    def __init__(self):
        self._states: dict[str, RateLimitState] = {}
        self._lock = asyncio.Lock()

    async def get_state(self, store_url: str) -> RateLimitState:
        """Get rate limit state for a store"""
        async with self._lock:
            if store_url not in self._states:
                self._states[store_url] = RateLimitState()
            return self._states[store_url]

    async def update_from_response(self, store_url: str, headers: dict, platform: str = "shopify"):
        """Update rate limit state from response headers"""
        state = await self.get_state(store_url)
        async with self._lock:
            if platform == "shopify":
                state.update_from_shopify_headers(headers)
            elif platform == "woocommerce":
                state.update_from_woocommerce_headers(headers)

    async def mark_rate_limited(self, store_url: str, retry_after: int | None = None):
        """Mark a store as rate limited"""
        state = await self.get_state(store_url)
        async with self._lock:
            state.mark_rate_limited(retry_after)

    async def wait_if_needed(self, store_url: str) -> float:
        """
        Wait if rate limited. Returns actual wait time.
        """
        state = await self.get_state(store_url)
        if state.should_wait():
            wait_time = state.get_wait_time()
            if wait_time > 0:
                logger.info(f"Rate limit active for {store_url}, waiting {wait_time:.2f}s")
                await asyncio.sleep(wait_time)
                return wait_time
        return 0.0

    async def clear(self, store_url: str):
        """Clear rate limit state for a store"""
        async with self._lock:
            if store_url in self._states:
                del self._states[store_url]


# Global instance. WooCommerce keeps using this header path.
rate_limit_tracker = RateLimitTracker()


_GRAPHQL_BUDGET_PREFIX = "shopify:graphql:budget:"


def _normalize_shop_domain(shop_domain: str) -> str:
    domain = (shop_domain or "").strip().lower()
    if "://" in domain:
        domain = domain.split("://", 1)[1]
    return domain.split("/", 1)[0].rstrip("/")


def _throttle_status(body: object) -> dict | None:
    """Return throttleStatus only when currentlyAvailable is a real number."""
    if not isinstance(body, dict):
        return None
    extensions = body.get("extensions")
    if not isinstance(extensions, dict):
        return None
    cost = extensions.get("cost")
    if not isinstance(cost, dict):
        return None
    status = cost.get("throttleStatus")
    if not isinstance(status, dict):
        return None
    available = status.get("currentlyAvailable")
    if isinstance(available, bool) or not isinstance(available, (int, float)):
        return None
    return status


class ShopifyGraphQLBudget:
    """One GraphQL request budget per shop domain, shared across workers in Redis.

    The remaining points come from each response's
    extensions.cost.throttleStatus.currentlyAvailable. A missing
    throttleStatus is an error and is stored as zero remaining, never as
    unlimited.
    """

    def __init__(self, redis_client=None):
        self._redis = redis_client

    def budget_key(self, shop_domain: str) -> str:
        return f"{_GRAPHQL_BUDGET_PREFIX}{_normalize_shop_domain(shop_domain)}"

    async def _client(self):
        if self._redis is None:
            import redis.asyncio as aioredis

            from core.config import settings

            # Do not log settings.REDIS_URL.
            self._redis = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        return self._redis

    async def record_response(self, shop_domain: str, body: object) -> None:
        status = _throttle_status(body)
        client = await self._client()
        key = self.budget_key(shop_domain)
        if status is None:
            logger.error(
                "Shopify GraphQL response for shop %s is missing throttleStatus; "
                "not treating the request budget as unlimited",
                shop_domain,
            )
            payload = {
                "currentlyAvailable": 0,
                "maximumAvailable": None,
                "restoreRate": None,
                "unlimited": False,
                "missing": True,
            }
        else:
            payload = {
                "currentlyAvailable": status["currentlyAvailable"],
                "maximumAvailable": status.get("maximumAvailable"),
                "restoreRate": status.get("restoreRate"),
                "unlimited": False,
                "missing": False,
            }
        await client.set(key, json.dumps(payload))

    async def remaining(self, shop_domain: str):
        client = await self._client()
        raw = await client.get(self.budget_key(shop_domain))
        if raw is None:
            return None
        data = json.loads(raw)
        if data.get("unlimited") is True:
            raise RuntimeError(f"Shopify GraphQL budget for {shop_domain} was marked unlimited")
        return data.get("currentlyAvailable")


# Shared by every Shopify GraphQL call in this process. The Redis key is per shop.
shopify_graphql_budget = ShopifyGraphQLBudget()
