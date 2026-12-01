# backend/services/integration/repositories/__init__.py
"""
Import directly where needed:
    from services.integration.repositories.product_repo import ProductRepository
    from services.integration.repositories.link_repo import LinkRepository

ProductSyncHandler imports these names from the package. They are loaded on
demand so importing a submodule does not pull the other repository in.
"""


def __getattr__(name: str):
    if name == "ProductRepository":
        from .product_repo import ProductRepository

        return ProductRepository
    if name == "LinkRepository":
        from .link_repo import LinkRepository

        return LinkRepository
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["LinkRepository", "ProductRepository"]
