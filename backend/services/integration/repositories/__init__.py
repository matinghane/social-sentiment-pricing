# backend/services/integration/repositories/__init__.py
"""
Import directly where needed:
    from services.integration.repositories.product_repo import ProductRepository
    from services.integration.repositories.link_repo import LinkRepository

ProductSyncHandler imports these names from the package. They have to be
exported here or that import fails and a chunk never writes its links.
"""

from .link_repo import LinkRepository
from .product_repo import ProductRepository

__all__ = ["LinkRepository", "ProductRepository"]
