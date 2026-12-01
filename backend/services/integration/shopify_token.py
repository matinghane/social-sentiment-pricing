"""The one Shopify token read.

Returns a token Shopify just accepted, or marks the integration
reconnect_required and raises. Callers stop. They do not sync.
"""

import logging

from .exceptions import CredentialsInvalidError

logger = logging.getLogger(__name__)

RECONNECT_MESSAGE = "Stored credentials are invalid. Please reconnect."


async def get_shopify_access_token(db, integration, *, shopify=None) -> str:
    """Return a working Shopify access token.

    On a missing, sentinel, undecryptable, or rejected token, set
    integration.status to reconnect_required and raise CredentialsInvalidError.
    sync_status is left alone: idle, error, and syncing stay sync statuses.
    """
    from core.encryption import decrypt_token
    from models.integration import IntegrationStatus

    try:
        access_token = decrypt_token(integration.access_token_encrypted)
    except ValueError as exc:
        logger.error(
            "Shopify token unusable for integration %s: %s",
            getattr(integration, "id", None),
            exc,
        )
        await _mark_reconnect_required(db, integration, IntegrationStatus)
        raise CredentialsInvalidError(
            store_url=getattr(integration, "store_url", ""),
            integration_id=str(getattr(integration, "id", "")),
            detail=RECONNECT_MESSAGE,
        ) from exc

    if shopify is None:
        from .shopify_service import ShopifyService

        service = ShopifyService()
    else:
        service = shopify
    try:
        await service.validate_token_or_raise(
            store_url=integration.store_url,
            access_token=access_token,
            integration_id=str(integration.id),
        )
    except CredentialsInvalidError:
        logger.warning(
            "Shopify rejected the stored token for integration %s",
            integration.id,
        )
        await _mark_reconnect_required(db, integration, IntegrationStatus)
        raise

    return access_token


async def _mark_reconnect_required(db, integration, integration_status) -> None:
    integration.status = integration_status.RECONNECT_REQUIRED
    integration.error_message = RECONNECT_MESSAGE
    db.add(integration)
    await db.commit()
    # commit expires ORM attributes; refresh so the caller can set sync_status.
    await db.refresh(integration)
