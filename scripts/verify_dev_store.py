#!/usr/bin/env python3
"""Run the trial's dev-store checks against a real Shopify store.

Needs SHOPIFY_SHOP_DOMAIN, SHOPIFY_ACCESS_TOKEN, and INTEGRATION_ID.
DATABASE_URL, ENCRYPTION_KEY, and JWT_SECRET_KEY come from the environment
or from backend/.env. The script does not print secrets.

Exit 0 when every check passes, 1 when a check fails, 2 when credentials
are missing.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"

CHECKS = (
    "DB product count matches Shopify",
    "Second sync creates no duplicates",
    "Every product is linked",
)


def evaluate_sync(
    shopify_ids: list[str],
    links_after_first: list[dict],
    links_after_second: list[dict],
) -> list[dict]:
    """The three trial checks. links are dicts with external_product_id and sync_enabled."""
    shopify = [str(item) for item in shopify_ids]
    shopify_set = set(shopify)
    first = _active_ids(links_after_first)
    second = _active_ids(links_after_second)

    count_ok = len(first) == len(set(first)) == len(shopify_set) and set(first) == shopify_set
    no_dupes = len(second) == len(set(second)) == len(shopify_set) and set(second) == shopify_set
    missing = [item for item in shopify_set if item not in set(second)]
    linked_ok = not missing and set(second) == shopify_set

    return [
        {
            "check": CHECKS[0],
            "result": "PASS" if count_ok else "FAIL",
            "detail": f"shopify={len(shopify_set)} db={len(first)} unique={len(set(first))}",
        },
        {
            "check": CHECKS[1],
            "result": "PASS" if no_dupes else "FAIL",
            "detail": f"after_second={len(second)} unique={len(set(second))} shopify={len(shopify_set)}",
        },
        {
            "check": CHECKS[2],
            "result": "PASS" if linked_ok else "FAIL",
            "detail": "all linked" if linked_ok else f"missing={len(missing)}",
        },
    ]


def format_table(rows: list[dict]) -> str:
    check_width = max(len("Check"), *(len(row["check"]) for row in rows))
    lines = [
        f"{'Check':<{check_width}}  Result   Detail",
        f"{'-' * check_width}  ------   ------",
    ]
    for row in rows:
        lines.append(f"{row['check']:<{check_width}}  {row['result']:<7}  {row['detail']}")
    failed = [row for row in rows if row["result"] != "PASS"]
    if failed and any(row["result"] == "BLOCKED" for row in rows):
        lines.append("OVERALL  BLOCKED")
    elif failed:
        lines.append("OVERALL  FAIL")
    else:
        lines.append("OVERALL  PASS")
    return "\n".join(lines)


def _active_ids(links: list[dict]) -> list[str]:
    ids = []
    for link in links:
        if link.get("sync_enabled", True) is False:
            continue
        external_id = link.get("external_product_id")
        if external_id:
            ids.append(str(external_id))
    return ids


def _load_backend_env() -> None:
    env_path = BACKEND / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _missing_shopify_env() -> list[str]:
    required = ("SHOPIFY_SHOP_DOMAIN", "SHOPIFY_ACCESS_TOKEN", "INTEGRATION_ID")
    return [name for name in required if not os.environ.get(name)]


def _blocked(missing: list[str]) -> list[dict]:
    detail = "set " + ", ".join(missing)
    return [{"check": name, "result": "BLOCKED", "detail": detail} for name in CHECKS]


def _snapshot(rows) -> list[dict]:
    return [
        {
            "external_product_id": row.external_product_id,
            "sync_enabled": row.sync_enabled,
        }
        for row in rows
    ]


async def _shopify_ids(shop: str, token: str) -> list[str]:
    from services.integration.shopify_service import ShopifyService

    service = ShopifyService()
    found: list[str] = []
    cursor = None
    for _page in range(500):
        result = await service.fetch_products(shop, token, cursor=cursor, limit=100)
        if not result.success:
            raise RuntimeError(result.error or "Shopify product fetch failed")
        found.extend(product.id for product in (result.products or []))
        if not result.has_more:
            return found
        cursor = result.next_cursor
        if not cursor:
            raise RuntimeError("Shopify reported another page but did not return a cursor")
    raise RuntimeError("Shopify product listing exceeded 500 pages")


async def _run() -> int:
    _load_backend_env()
    missing = _missing_shopify_env()
    if missing:
        print(format_table(_blocked(missing)))
        print("Add the Shopify dev-store variables and run this again. Nothing was changed.")
        return 2

    sys.path.insert(0, str(BACKEND))
    os.chdir(BACKEND)

    from uuid import UUID

    from sqlmodel import select

    from db.session import async_session
    from models.integration import Integration, ProductIntegrationLink
    from services.integration.handlers import product_sync_handler as handler_mod
    from services.integration.handlers.product_sync_handler import ProductSyncHandler
    from services.integration.repositories.link_repo import LinkRepository
    from services.integration.repositories.product_repo import ProductRepository

    shop = os.environ["SHOPIFY_SHOP_DOMAIN"]
    token = os.environ["SHOPIFY_ACCESS_TOKEN"]
    integration_id = UUID(os.environ["INTEGRATION_ID"])

    # The stored token stays in the database. This run uses the env token.
    handler_mod.decrypt_token = lambda _value: token

    shopify_ids = await _shopify_ids(shop, token)

    async with async_session() as db:
        integration = (
            await db.execute(select(Integration).where(Integration.id == integration_id))
        ).scalars().first()
        if integration is None:
            rows = [
                {
                    "check": name,
                    "result": "FAIL",
                    "detail": "INTEGRATION_ID was not found",
                }
                for name in CHECKS
            ]
            print(format_table(rows))
            return 1

        handler = ProductSyncHandler(db, ProductRepository(db), LinkRepository(db))
        await handler.sync_all_products(integration, "full")
        first = (
            await db.execute(
                select(ProductIntegrationLink).where(
                    ProductIntegrationLink.integration_id == integration_id
                )
            )
        ).scalars().all()
        await handler.sync_all_products(integration, "full")
        second = (
            await db.execute(
                select(ProductIntegrationLink).where(
                    ProductIntegrationLink.integration_id == integration_id
                )
            )
        ).scalars().all()

    rows = evaluate_sync(shopify_ids, _snapshot(first), _snapshot(second))
    print(format_table(rows))
    return 0 if all(row["result"] == "PASS" for row in rows) else 1


def _redact(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}"
    token = os.environ.get("SHOPIFY_ACCESS_TOKEN")
    if token and token in text:
        text = f"{type(exc).__name__}: request failed"
    return text


async def _self_check() -> int:
    """Same three checks with a mocked Shopify GraphQL payload. No credentials."""
    sys.path.insert(0, str(BACKEND))
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch
    from uuid import UUID

    from models.integration import EcommercePlatform
    from services.integration.handlers import product_sync_handler as handler_mod
    from services.integration.handlers.product_sync_handler import ProductSyncHandler
    from services.integration.shopify_service import ShopifyService

    class MemoryProductRepo:
        def __init__(self):
            self.products = {}
            self.by_sku = {}

        async def find_by_sku(self, user_id, sku):
            return self.by_sku.get((user_id, sku))

        async def find_by_id(self, product_id):
            return self.products.get(product_id)

        async def create(self, **kwargs):
            from uuid import uuid4

            product_id = uuid4()
            product = SimpleNamespace(id=product_id, **kwargs)
            self.products[product_id] = product
            self.by_sku[(kwargs["user_id"], kwargs["sku"])] = product
            return product

        async def update(self, product, **kwargs):
            for key, value in kwargs.items():
                if value is not None:
                    setattr(product, key, value)
            return product

    class MemoryLinkRepo:
        def __init__(self):
            self.links = []

        async def find_any_by_external_product(self, integration_id, external_product_id):
            for link in self.links:
                if (
                    link.integration_id == integration_id
                    and link.external_product_id == external_product_id
                ):
                    return link
            return None

        async def find_by_external_id(self, integration_id, external_product_id, **_kwargs):
            for link in self.links:
                if (
                    link.integration_id == integration_id
                    and link.external_product_id == external_product_id
                    and link.sync_enabled
                ):
                    return link
            return None

        async def create(self, **kwargs):
            kwargs.setdefault("sync_enabled", True)
            link = SimpleNamespace(**kwargs)
            self.links.append(link)
            return link

        async def update_prices(self, link, **kwargs):
            for key, value in kwargs.items():
                setattr(link, key, value)
            return link

        async def count_active(self, integration_id):
            return sum(
                1
                for link in self.links
                if link.integration_id == integration_id and link.sync_enabled
            )

        async def disable_missing(self, integration_id, seen_external_ids):
            disabled = 0
            seen_products = set()
            for item in seen_external_ids:
                if isinstance(item, tuple):
                    seen_products.add(str(item[0]))
                else:
                    seen_products.add(str(item))
            for link in self.links:
                if link.integration_id != integration_id or not link.sync_enabled:
                    continue
                if str(link.external_product_id) not in seen_products:
                    link.sync_enabled = False
                    disabled += 1
            return disabled

    def node(number: str, title: str, sku: str) -> dict:
        return {
            "id": f"gid://shopify/Product/{number}",
            "title": title,
            "tags": [],
            "images": {"edges": []},
            "variants": {
                "edges": [
                    {
                        "node": {
                            "id": f"gid://shopify/ProductVariant/{number}",
                            "title": "Default",
                            "price": "12.00",
                            "sku": sku,
                            "inventoryQuantity": 1,
                        }
                    }
                ]
            },
        }

    payload = {
        "products": {
            "edges": [
                {"node": node("101", "Hat", "HAT"), "cursor": "c1"},
                {"node": node("102", "Coat", "COAT"), "cursor": "c2"},
            ],
            "pageInfo": {"hasNextPage": False},
        }
    }
    service = ShopifyService()
    products = MemoryProductRepo()
    links = MemoryLinkRepo()
    integration = SimpleNamespace(
        id=UUID("11111111-1111-1111-1111-111111111111"),
        user_id=UUID("22222222-2222-2222-2222-222222222222"),
        platform=EcommercePlatform.SHOPIFY,
        store_url="demo.myshopify.com",
        access_token_encrypted=b"encrypted",
        sync_cursor=None,
    )
    db = AsyncMock()
    db.add = MagicMock()
    handler = ProductSyncHandler(db, products, links)
    handler_mod.decrypt_token = lambda _value: "token"

    with (
        patch.object(service, "_graphql", new=AsyncMock(return_value=payload)),
        patch.object(ProductSyncHandler, "get_service", return_value=service),
    ):
        listed = await service.fetch_products("demo.myshopify.com", "token", limit=50)
        await handler.sync_all_products(integration, "full")
        after_first = [
            {"external_product_id": link.external_product_id, "sync_enabled": link.sync_enabled}
            for link in links.links
        ]
        await handler.sync_all_products(integration, "full")
        after_second = [
            {"external_product_id": link.external_product_id, "sync_enabled": link.sync_enabled}
            for link in links.links
        ]

    rows = evaluate_sync([product.id for product in listed.products], after_first, after_second)
    print(format_table(rows))
    return 0 if all(row["result"] == "PASS" for row in rows) else 1


def main() -> None:
    import asyncio

    try:
        if "--self-check" in sys.argv:
            code = asyncio.run(_self_check())
        else:
            code = asyncio.run(_run())
    except Exception as exc:
        rows = [
            {"check": name, "result": "FAIL", "detail": type(exc).__name__}
            for name in CHECKS
        ]
        print(format_table(rows))
        print(_redact(exc))
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
