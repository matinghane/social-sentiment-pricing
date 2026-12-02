"""Enrich pricing rule detail responses with competitor and product names."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from models.competitor import Competitor
from models.pricing_rule import PricingRule
from models.product import Product
from schemas.pricing import PricingRuleResponse, RuleLinkedProduct


async def enrich_rule_response(
    rule: PricingRule,
    db: AsyncSession,
    user_id: UUID,
) -> PricingRuleResponse:
    """Attach competitor name and linked product names for rule detail."""
    response = PricingRuleResponse.model_validate(rule)

    if rule.competitor_id:
        competitor = await db.get(Competitor, rule.competitor_id)
        if competitor and competitor.user_id == user_id:
            response.competitor_name = competitor.name

    product_ids: list[UUID] = []
    seen: set[UUID] = set()
    if rule.product_id and rule.product_id not in seen:
        product_ids.append(rule.product_id)
        seen.add(rule.product_id)
    if rule.applies_to_products:
        for raw_id in rule.applies_to_products:
            try:
                pid = UUID(str(raw_id))
            except (TypeError, ValueError):
                continue
            if pid not in seen:
                product_ids.append(pid)
                seen.add(pid)

    linked: list[RuleLinkedProduct] = []
    for pid in product_ids:
        product = await db.get(Product, pid)
        if product and product.user_id == user_id:
            linked.append(RuleLinkedProduct(id=product.id, name=product.name))
    response.products = linked
    return response
