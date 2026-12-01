"""Match a Shopify shop domain to the store_url saved on an integration."""


def shop_domain(shop: str) -> str:
    """Bare shop domain, without scheme or path."""
    domain = (shop or "").strip().lower()
    for prefix in ("https://", "http://"):
        if domain.startswith(prefix):
            domain = domain[len(prefix):]
    return domain.split("/")[0].rstrip("/")


def shopify_store_url_forms(shop: str) -> list[str]:
    """URL strings that may be stored for one shop.

    OAuth saves whatever the merchant typed (often with https://). Shopify's
    callback sends the bare myshopify domain. Both have to hit the same row
    so a reinstall overwrites that row's token.
    """
    domain = shop_domain(shop)
    if not domain:
        return []
    return [domain, f"https://{domain}", f"http://{domain}"]


def matching_store_url(stored_store_url: str, shop: str) -> bool:
    """True when both strings are the same shop, ignoring scheme."""
    stored = shop_domain(stored_store_url)
    incoming = shop_domain(shop)
    return bool(stored) and stored == incoming
