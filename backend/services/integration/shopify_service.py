# backend/services/integration/shopify_service.py
"""
Shopify Integration Service.

MIGRATED (2026-02-15): REST Admin API → GraphQL Admin API
Shopify requires all new apps to use GraphQL as of April 2025.
https://shopify.dev/docs/apps/build/graphql/migrate

PATCHED (2025-01-07): Added price verification after push to detect
when Shopify silently rejects or modifies price updates.

FIXED (2026-02-16): _graphql() now routes through RetryableClient
instead of bypassing it via raw httpx.AsyncClient. This restores
retry, rate limiting, and circuit breaker protections.

MODULARIZED (2026-02-17): Split into mixins for maintainability.
  - shopify_products.py  → Product fetching + parsing
  - shopify_pricing.py   → Price updates + verification
  - shopify_orders.py    → Orders API for outcome measurement
  - shopify_webhooks.py  → Webhook registration + verification

All downstream callers unchanged: ShopifyService().method() still works.

FIXED (2026-03-20): generate_oauth_url now uses admin.shopify.com/store/{name}
format instead of {shop}.myshopify.com/admin/oauth/authorize. Shopify's unified
admin intercepts the old format and routes based on active browser session,
causing installs to land on the wrong store. The explicit store path format
forces Shopify to use the correct store regardless of session state.

DEBUG (2026-03-21): Added detailed logging to exchange_oauth_code to capture
the exact Shopify error response when token exchange fails.

FIXED (2026-03-29): AP-002 — Added validate_token_or_raise().
Previously, operations (sync, price push) called the Shopify API directly
without first checking if the stored token was still accepted. A revoked
or expired token produced a generic 401 deep inside a mixin, which was
either swallowed or surfaced as an opaque 500. Now:
  - validate_token_or_raise() runs a lightweight { shop { id } } GraphQL call
  - On 401 → raises CredentialsInvalidError (typed, not ValueError)
  - Callers (sync_service, price_push_service, Celery health check) catch
    CredentialsInvalidError and set integration.status = ERROR with
    error_message = CREDENTIALS_INVALID_RECONNECT_REQUIRED
  - Frontend IntegrationCard.tsx shows reconnect CTA when status == ERROR
  - OAuth init already allows reconnect from ERROR state (oauth.py line ~60)
"""

import logging
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlencode

import httpx

from core.config import settings

from .base import EcommerceService
from .exceptions import CredentialsInvalidError, RateLimitedError
from .http_client import RetryableClient
from .rate_limit import shopify_graphql_budget
from .retry import RetryConfig, execute_with_retry
from .schemas import ConnectionStatus, OAuthResult
from .shopify_orders import ShopifyOrdersMixin
from .shopify_pricing import ShopifyPricingMixin
from .shopify_products import ShopifyProductsMixin
from .shopify_webhooks import ShopifyWebhooksMixin

logger = logging.getLogger(__name__)


class ShopifyService(
    ShopifyProductsMixin,
    ShopifyPricingMixin,
    ShopifyOrdersMixin,
    ShopifyWebhooksMixin,
    EcommerceService,
):
    """
    Shopify GraphQL Admin API integration.

    Migrated from REST to GraphQL per Shopify requirement (April 2025).
    All admin calls go to: POST /admin/api/{version}/graphql.json

    Rate Limits: 1,000 cost points per second (throttled query cost)

    Methods are organized into mixins by domain:
    - Products:  fetch_products, fetch_single_product
    - Pricing:   update_price (with verification)
    - Orders:    fetch_product_sales_data (for outcome measurement)
    - Webhooks:  register_webhooks, unregister_webhooks, verify_webhook_signature
    """

    API_VERSION = "2025-10"
    REQUIRED_SCOPES = ["read_products", "write_products", "read_orders"]
    WEBHOOK_TOPICS = [
        "products/create",
        "products/update",
        "products/delete",
        "app/subscriptions_update",
        "app/uninstalled",
    ]
    WEBHOOK_TOPICS_GQL = [
        "PRODUCTS_CREATE",
        "PRODUCTS_UPDATE",
        "PRODUCTS_DELETE",
        "APP_SUBSCRIPTIONS_UPDATE",
        "APP_UNINSTALLED",
    ]

    # Price verification tolerance (rounding: $19.999 -> $20.00)
    PRICE_VERIFICATION_TOLERANCE = Decimal("0.02")

    def __init__(self, retry_config: RetryConfig | None = None):
        config = retry_config or RetryConfig(
            max_retries=3,
            base_delay=1.0,
            max_delay=30.0,
        )
        super().__init__(config)

    @property
    def platform_name(self) -> str:
        return "shopify"

    # ================================================================
    # GraphQL core (used by all mixins)
    # ================================================================

    def _graphql_url(self, shop_domain: str) -> str:
        """Single endpoint for ALL Shopify Admin API calls."""
        return f"https://{shop_domain}/admin/api/{self.API_VERSION}/graphql.json"

    async def _graphql(
        self,
        rc: RetryableClient,
        shop_domain: str,
        access_token: str,
        query: str,
        variables: dict | None = None,
    ) -> dict:
        payload: dict = {"query": query}
        if variables:
            payload["variables"] = variables

        response = await rc.post(
            self._graphql_url(shop_domain),
            headers=self._auth_headers(access_token),
            json=payload,
        )
        body = response.json()
        await shopify_graphql_budget.record_response(shop_domain, body)

        if body.get("errors"):
            msgs = "; ".join(e.get("message", "") for e in body["errors"])
            raise ValueError(f"GraphQL error: {msgs}")

        return body.get("data", {})

    # ================================================================
    # GID helpers (used by all mixins)
    # ================================================================

    @staticmethod
    def _gid(resource: str, numeric_id: str) -> str:
        """Build Shopify Global ID → gid://shopify/Product/123"""
        return f"gid://shopify/{resource}/{numeric_id}"

    @staticmethod
    def _numeric_id(gid: str) -> str:
        """Extract '123' from gid://shopify/Product/123"""
        return gid.rsplit("/", 1)[-1] if gid else gid

    # ================================================================
    # OAuth
    # ================================================================

    def generate_oauth_url(self, store_url: str, state: str, redirect_uri: str) -> str:
        shop_domain = self._get_shop_domain(store_url)
        store_name = shop_domain.replace(".myshopify.com", "")
        params = {
            "client_id": settings.SHOPIFY_CLIENT_ID,
            "scope": ",".join(self.REQUIRED_SCOPES),
            "redirect_uri": redirect_uri,
            "state": state,
        }
        # FIXED (2026-03-20): Use admin.shopify.com/store/{name} format.
        return f"https://admin.shopify.com/store/{store_name}/oauth/authorize?{urlencode(params)}"

    async def exchange_oauth_code(self, store_url: str, code: str, redirect_uri: str) -> OAuthResult:
        shop_domain = self._get_shop_domain(store_url)

        logger.info(
            f"OAuth exchange starting — shop={shop_domain} "
            f"redirect_uri={redirect_uri} "
            f"code_prefix={code[:8] if code else 'None'}..."
        )

        async def _exchange():
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    f"https://{shop_domain}/admin/oauth/access_token",
                    json={
                        "client_id": settings.SHOPIFY_CLIENT_ID,
                        "client_secret": settings.SHOPIFY_CLIENT_SECRET,
                        "code": code,
                    },
                )
                response.raise_for_status()
                return response.json()

        try:
            data = await execute_with_retry(
                _exchange,
                config=self.retry_config,
                operation_name="shopify_oauth",
            )
            logger.info(f"OAuth exchange succeeded for shop={shop_domain}")
            return OAuthResult(
                success=True,
                access_token=data.get("access_token"),
                scope=data.get("scope"),
            )
        except httpx.HTTPStatusError as e:
            logger.error(
                f"OAuth exchange failed for shop={shop_domain}: "
                f"HTTP {e.response.status_code} — {e.response.text}"
            )
            return OAuthResult(success=False, error=f"HTTP {e.response.status_code}: {e.response.text}")
        except httpx.RequestError as e:
            logger.error(f"OAuth exchange request error for shop={shop_domain}: {e}")
            return OAuthResult(success=False, error=str(e))
        except Exception as e:
            logger.error(f"OAuth exchange unexpected error for shop={shop_domain}: {e}")
            return OAuthResult(success=False, error=str(e))

    async def refresh_access_token(self, store_url: str, refresh_token: str) -> OAuthResult:
        """No-op for Shopify: offline access tokens do not expire."""
        return OAuthResult(success=False, error="Shopify tokens don't expire")

    # ================================================================
    # AP-002: Token validation — call before any sync/push operation
    # ================================================================

    async def validate_token_or_raise(
        self,
        store_url: str,
        access_token: str,
        integration_id: str | None = None,
    ) -> None:
        """
        Validate that the stored token is still accepted by Shopify.

        Runs a minimal { shop { id } } GraphQL query — cheapest possible call
        (1 cost point). On success, returns None. On failure, raises a typed
        exception so the caller can update integration.status and surface a
        reconnect CTA to the merchant instead of a generic 500.

        Call this at the start of any operation that requires a valid token:
          - sync_service.py: before starting a product sync
          - price_push_service.py: before pushing a price update
          - Celery health check: already called via health_check(), see below

        Raises:
            CredentialsInvalidError: token rejected by Shopify (HTTP 401).
                Caller must set integration.status = ERROR and
                error_message = CREDENTIALS_INVALID_RECONNECT_REQUIRED.
            RateLimitedError: Shopify returned HTTP 429. Caller should
                reschedule the operation.
            httpx.RequestError: network failure. Caller may retry.

        Example usage in sync_service.py:
            from services.integration.exceptions import CredentialsInvalidError

            try:
                await service.validate_token_or_raise(
                    store_url=integration.store_url,
                    access_token=decrypted_token,
                    integration_id=str(integration.id),
                )
            except CredentialsInvalidError:
                integration.status = IntegrationStatus.ERROR
                integration.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
                db.add(integration)
                await db.commit()
                return  # caller surfaces reconnect CTA via ERROR status
        """
        shop_domain = self._get_shop_domain(store_url)
        query = "{ shop { id } }"

        try:
            async with RetryableClient(
                store_url, "shopify", RetryConfig(max_retries=1), timeout=10.0
            ) as rc:
                await self._graphql(rc, shop_domain, access_token, query)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 401:
                logger.warning(
                    f"validate_token_or_raise: 401 from Shopify for "
                    f"store={store_url} integration_id={integration_id}. "
                    "Token is revoked or expired — merchant must reconnect."
                )
                raise CredentialsInvalidError(
                    store_url=store_url,
                    integration_id=integration_id,
                )
            if e.response.status_code == 429:
                retry_after = int(e.response.headers.get("Retry-After", 60))
                raise RateLimitedError(store_url=store_url, retry_after=retry_after)
            # Other HTTP errors (500, 503, etc.) — let caller handle
            raise
        except ValueError as e:
            # GraphQL-level error on a { shop { id } } query is unusual —
            # log it but don't treat as a credential failure
            logger.warning(
                f"validate_token_or_raise: GraphQL error for store={store_url}: {e}"
            )
            raise

    # ================================================================
    # Verify credentials (used by WooCommerce connect flow + PATCH endpoint)
    # ================================================================

    async def verify_credentials(self, store_url: str, access_token: str) -> bool:
        """
        Boolean credential check for use in connect/update flows.

        For runtime operation guards, prefer validate_token_or_raise() which
        raises a typed exception with context instead of returning bool.
        """
        shop_domain = self._get_shop_domain(store_url)
        query = "{ shop { name } }"
        try:
            async with RetryableClient(store_url, "shopify", self.retry_config, 10.0) as rc:
                await self._graphql(rc, shop_domain, access_token, query)
                return True
        except (httpx.HTTPStatusError, httpx.RequestError, ValueError):
            return False

    # ================================================================
    # Health check (called by Celery check_all_integration_health task)
    # ================================================================

    async def health_check(self, store_url: str, access_token: str) -> ConnectionStatus:
        """
        Lightweight liveness check — called by Celery every 30 minutes.

        Returns ConnectionStatus.UNAUTHORIZED when the token is revoked.
        The Celery task (sync_tasks.py: check_all_integration_health) must
        handle UNAUTHORIZED by setting:
            integration.status = IntegrationStatus.ERROR
            integration.error_message = CredentialsInvalidError.DEFAULT_MESSAGE

        This causes the frontend IntegrationCard.tsx to render a reconnect CTA.
        The OAuth init already allows reconnect from ERROR state — see
        _RECONNECTABLE_STATUSES in oauth.py.
        """
        shop_domain = self._get_shop_domain(store_url)
        query = "{ shop { name } }"
        try:
            async with RetryableClient(
                store_url, "shopify", RetryConfig(max_retries=1), 10.0
            ) as rc:
                await self._graphql(rc, shop_domain, access_token, query)
                return ConnectionStatus.HEALTHY
        except httpx.HTTPStatusError as e:
            status_map = {
                401: ConnectionStatus.UNAUTHORIZED,
                429: ConnectionStatus.RATE_LIMITED,
            }
            return status_map.get(e.response.status_code, ConnectionStatus.UNHEALTHY)
        except (httpx.RequestError, ValueError):
            return ConnectionStatus.UNHEALTHY

    # ================================================================
    # Internal helpers
    # ================================================================

    def _get_shop_domain(self, store_url: str) -> str:
        url = store_url.strip().lower().replace("https://", "").replace("http://", "").rstrip("/")
        if not url.endswith(".myshopify.com") and "." not in url:
            url = f"{url}.myshopify.com"
        return url

    def _auth_headers(self, access_token: str) -> dict:
        return {
            "X-Shopify-Access-Token": access_token,
            "Content-Type": "application/json",
        }

    def _parse_datetime(self, date_str: str | None) -> datetime | None:
        if not date_str:
            return None
        try:
            return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        except ValueError:
            return None
        


        