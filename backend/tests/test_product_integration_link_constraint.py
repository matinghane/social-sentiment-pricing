"""
Regression: ProductIntegrationLink uniqueness is variant-scoped.

UniqueConstraint must be (integration_id, external_product_id, external_variant_id)
so multi-variant products get one link row each. external_variant_id stays Optional.

Avoids importing the full models package (heavy) — asserts the source contract.
"""

from pathlib import Path

import pytest

_MODEL = Path(__file__).resolve().parents[1] / "models" / "integration.py"


@pytest.fixture(scope="module")
def model_source() -> str:
    return _MODEL.read_text()


def test_unique_constraint_is_store_product_variant(model_source: str):
    assert 'name="uq_link_integration_product_variant"' in model_source
    # Column order in UniqueConstraint(...) matters for the intended upsert key.
    start = model_source.index("UniqueConstraint(")
    end = model_source.index(")", start)
    block = model_source[start:end]
    assert '"integration_id"' in block
    assert '"external_product_id"' in block
    assert '"external_variant_id"' in block
    assert block.index('"integration_id"') < block.index('"external_product_id"')
    assert block.index('"external_product_id"') < block.index('"external_variant_id"')


def test_external_variant_id_remains_optional(model_source: str):
    assert "external_variant_id: str | None" in model_source
    assert "external_variant_id: str | None = Field(default=None" in model_source
