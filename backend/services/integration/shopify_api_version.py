"""Single pin for the Shopify Admin API version (AP-009).

shopify.app.toml [webhooks].api_version must equal SHOPIFY_ADMIN_API_VERSION.
The GraphQL client, webhook registration, billing, pricing, products, and
product push all use this constant. Do not copy the version string elsewhere.
"""

import logging

logger = logging.getLogger(__name__)

SHOPIFY_ADMIN_API_VERSION = "2026-10"
SHOPIFY_API_VERSION_HEADER = "X-Shopify-API-Version"

# One Slack/email alert per shop + served version. Every response is still logged.
_alerted_mismatches: set[tuple[str, str]] = set()


def response_api_version(headers) -> str | None:
    """Return X-Shopify-API-Version, or None when the header is absent."""
    if headers is None:
        return None
    try:
        pairs = list(headers.items())
    except TypeError:
        logger.error(
            "Shopify response headers are not a mapping; cannot read %s",
            SHOPIFY_API_VERSION_HEADER,
        )
        return None
    for key, value in pairs:
        if not isinstance(key, str) or key.lower() != SHOPIFY_API_VERSION_HEADER.lower():
            continue
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


async def note_shopify_api_version(headers, *, shop: str) -> str | None:
    """Log the response version. Alert when Shopify served a different one.

    A missing header is logged as an error and does not alert: the brief asks
    for an alert when the header differs from the pin. Alert delivery failure
    is logged and swallowed so a Slack/email outage does not fail the Admin
    API call; the mismatch is already in the error log.
    """
    returned = response_api_version(headers)
    if returned is None:
        logger.error(
            "Shopify Admin API response missing %s (shop=%s, pinned=%s)",
            SHOPIFY_API_VERSION_HEADER,
            shop,
            SHOPIFY_ADMIN_API_VERSION,
        )
        return None

    logger.info(
        "Shopify Admin API %s=%s (shop=%s, pinned=%s)",
        SHOPIFY_API_VERSION_HEADER,
        returned,
        shop,
        SHOPIFY_ADMIN_API_VERSION,
    )
    if returned != SHOPIFY_ADMIN_API_VERSION:
        logger.error(
            "Shopify Admin API version mismatch: pinned %s but %s=%s (shop=%s)",
            SHOPIFY_ADMIN_API_VERSION,
            SHOPIFY_API_VERSION_HEADER,
            returned,
            shop,
        )
        await _alert_version_mismatch(shop, returned)
    return returned


async def _alert_version_mismatch(shop: str, returned: str) -> None:
    key = (shop, returned)
    if key in _alerted_mismatches:
        return
    try:
        from core.alerting import alert_error
    except Exception:
        logger.exception("Shopify API version mismatch alert could not be imported (shop=%s)", shop)
        return

    _alerted_mismatches.add(key)
    try:
        await alert_error(
            "Shopify Admin API version mismatch",
            (
                f"Pinned {SHOPIFY_ADMIN_API_VERSION} but Shopify responded with "
                f"{SHOPIFY_API_VERSION_HEADER}={returned} for {shop}."
            ),
            fields={
                "shop": shop,
                "pinned": SHOPIFY_ADMIN_API_VERSION,
                "responded": returned,
                "header": SHOPIFY_API_VERSION_HEADER,
            },
        )
    except Exception:
        _alerted_mismatches.discard(key)
        logger.exception(
            "Shopify API version mismatch alert failed (shop=%s, %s=%s)",
            shop,
            SHOPIFY_API_VERSION_HEADER,
            returned,
        )
