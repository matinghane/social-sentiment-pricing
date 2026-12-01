"""
Auto-Approval Service - Handles automatic approval processing.

Processes pending recommendations that meet auto-approval criteria.

FIX (2026-01-28) Bug #2: Use SettingsService.get_or_create() instead of
direct SELECT to ensure default settings exist for new users. Previously,
new users without a PricingSettings row would never get auto-approvals.
New rows are created with auto_approve_enabled=False. The merchant opts in.
"""

import logging
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import func, select

from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_settings import PricingSettings
from models.product import Product

logger = logging.getLogger(__name__)


def _as_decimal(value: object) -> Decimal | None:
    """Return a Decimal, or None when the value is missing or unusable.

    Floats are accepted only so older callers that already hold a float can
    be compared. The comparison itself uses Decimal. Prices are not computed
    with float arithmetic.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value)
        except InvalidOperation:
            return None
    return None


def recommendation_is_eligible(
    rec_data: dict,
    max_increase: object,
    max_decrease: object,
    min_confidence: object,
    require_above_price: object | None,
) -> bool:
    """True when one recommendation is inside the merchant's auto-approve rules.

    Enough data means change percent, confidence, and current price are all
    present. There is no separate data-completeness column. A change above
    max_increase, or a decrease beyond max_decrease, is outside the range and
    stays in review. A change equal to the max is inside.
    """
    change_percent = _as_decimal(rec_data.get("change_percent"))
    confidence_score = _as_decimal(rec_data.get("confidence_score"))
    current_price = _as_decimal(rec_data.get("current_price"))
    max_increase_d = _as_decimal(max_increase)
    max_decrease_d = _as_decimal(max_decrease)
    min_confidence_d = _as_decimal(min_confidence)
    require_above = _as_decimal(require_above_price) if require_above_price is not None else None

    if (
        change_percent is None
        or confidence_score is None
        or current_price is None
        or max_increase_d is None
        or max_decrease_d is None
        or min_confidence_d is None
    ):
        logger.info("Auto-approval skipped: change, confidence, or current price is missing")
        return False

    if confidence_score < min_confidence_d:
        logger.debug(
            "Requires approval: confidence %s < threshold %s",
            confidence_score,
            min_confidence_d,
        )
        return False

    if change_percent > 0 and change_percent > max_increase_d:
        logger.debug(
            "Requires approval: increase %s%% > threshold %s%%",
            change_percent,
            max_increase_d,
        )
        return False

    if change_percent < 0 and abs(change_percent) > max_decrease_d:
        logger.debug(
            "Requires approval: decrease %s%% > threshold %s%%",
            abs(change_percent),
            max_decrease_d,
        )
        return False

    if require_above is not None and current_price > require_above:
        logger.debug(
            "Requires approval: price %s > threshold %s",
            current_price,
            require_above,
        )
        return False

    return True


class AutoApprovalService:
    """Handles auto-approval eligibility and batch processing."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def process_pending(self, user_id: UUID) -> list[PriceRecommendation]:
        """
        Process all pending recommendations eligible for auto-approval.

        Re-evaluates eligibility based on current settings.
        Uses atomic auto_approve_and_apply() so failures don't leave
        recommendations stuck in intermediate states.
        """
        from services.pricing.approval_service import ApprovalService
        from services.pricing.settings_service import SettingsService

        # =====================================================================
        # BUGFIX (2026-01-28): Use get_or_create() to ensure settings exist
        # =====================================================================
        # Previously used self._get_settings() which returned None for new users,
        # causing auto-approval to silently skip all recommendations.
        # Now uses SettingsService.get_or_create(). New rows default
        # auto_approve_enabled to False until the merchant opts in.
        # =====================================================================
        settings_service = SettingsService(self.db)
        settings = await settings_service.get_or_create(user_id)

        if not settings.auto_approve_enabled:
            logger.info(f"Auto-approve explicitly disabled for user {user_id}")
            return []

        # Keep Decimal. Do not coerce prices or percents through float.
        max_increase = settings.auto_approve_max_increase
        max_decrease = settings.auto_approve_max_decrease
        min_confidence = settings.auto_approve_min_confidence
        require_above_price = settings.require_approval_above_price

        # Check blackout hours
        if self._in_blackout_period(settings):
            logger.info(f"In blackout period for user {user_id}")
            return []

        # Get ALL pending recommendations
        stmt = (
            select(PriceRecommendation)
            .where(PriceRecommendation.user_id == user_id)
            .where(PriceRecommendation.status == RecommendationStatus.PENDING)
            .where(PriceRecommendation.valid_until > datetime.now(UTC))
        )
        result = await self.db.execute(stmt)
        pending = list(result.scalars().all())

        logger.info(f"Found {len(pending)} pending recommendations for user {user_id}")

        if not pending:
            return []

        # Extract recommendation data upfront to avoid greenlet issues.
        # Values stay Decimal. Missing numbers are skipped later, not coerced.
        recommendations_data = [
            {
                "id": rec.id,
                "product_id": rec.product_id,
                "change_percent": rec.change_percent,
                "confidence_score": rec.confidence_score,
                "current_price": rec.current_price,
                "recommended_price": rec.recommended_price,
            }
            for rec in pending
        ]

        applied: list[PriceRecommendation] = []
        approval_service = ApprovalService(self.db)

        for rec_data in recommendations_data:
            rec_id = rec_data["id"]

            # Check daily limit
            if not await self._check_daily_limit(user_id, settings):
                logger.info(f"Hit daily limit for user {user_id}")
                break

            # Check eligibility
            if not self._is_eligible(rec_data, max_increase, max_decrease, min_confidence, require_above_price):
                logger.debug(
                    "Recommendation %s not eligible: change=%s, confidence=%s",
                    rec_id,
                    rec_data["change_percent"],
                    rec_data["confidence_score"],
                )
                continue

            if rec_data.get("recommended_price") is None:
                logger.info("Skipping %s: recommended price is missing", rec_id)
                continue

            # Locked means auto_pricing_enabled is not True. No lock column exists.
            product = await self.db.get(Product, rec_data["product_id"])
            if product is None or product.auto_pricing_enabled is not True:
                logger.info("Skipping %s: product is locked or missing", rec_id)
                continue

            try:
                # Use atomic auto_approve_and_apply
                result_rec = await approval_service.auto_approve_and_apply(rec_id, user_id)
                applied.append(result_rec)
                logger.info(f"Auto-applied recommendation {rec_id}")
            except Exception as e:
                # Recommendation stays PENDING, can be retried later
                logger.warning(f"Failed to auto-apply recommendation {rec_id}: {e}")
                continue

        logger.info(f"Auto-applied {len(applied)} of {len(pending)} recommendations for user {user_id}")
        return applied

    def _is_eligible(
        self,
        rec_data: dict,
        max_increase: Decimal | float,
        max_decrease: Decimal | float,
        min_confidence: Decimal | float,
        require_above_price: Decimal | float | None,
    ) -> bool:
        """
        Check if a recommendation is eligible for auto-approval.

        Uses plain Python values to avoid ORM lazy loading issues.
        """
        return recommendation_is_eligible(
            rec_data,
            max_increase,
            max_decrease,
            min_confidence,
            require_above_price,
        )

    async def _check_daily_limit(self, user_id: UUID, settings: PricingSettings) -> bool:
        """Check if user has reached daily auto-change limit."""
        today_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

        stmt = (
            select(func.count(PriceRecommendation.id))
            .where(PriceRecommendation.user_id == user_id)
            .where(PriceRecommendation.status == RecommendationStatus.APPLIED)
            .where(PriceRecommendation.applied_at >= today_start)
        )
        result = await self.db.execute(stmt)
        count = result.scalar() or 0

        limit = settings.max_auto_changes_per_day
        within_limit = count < limit

        if not within_limit:
            logger.debug(f"User {user_id} at daily limit: {count}/{limit}")

        return within_limit

    def _in_blackout_period(self, settings: PricingSettings) -> bool:
        """Check if current time is in blackout period."""
        if settings.blackout_hours_start is None or settings.blackout_hours_end is None:
            return False

        current_hour = datetime.now(UTC).hour
        start = settings.blackout_hours_start
        end = settings.blackout_hours_end

        # Handle overnight blackouts (e.g., 22:00 - 06:00)
        if start > end:
            return current_hour >= start or current_hour < end
        else:
            return start <= current_hour < end
