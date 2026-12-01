"""
FILE: backend/workers/tasks/sync_tasks.py
FULL REPLACE

Patch history:
  2026-03-28: Cursor-based pagination — fetch_product_cursors() + parallel chord.
              sync_status set to "idle"/"error" (not "completed"/"failed").
              idle is the successful end state. error is the failed end state.
              A partial chunk failure is also "error". There is no separate
              stored value for "completed with errors".
  2026-03-29: [NEW] SyncBaseTask base class with on_failure + after_return hooks.
              Guarantees sync_status always reaches a terminal state even if an
              unhandled exception escapes all inner try/except blocks, or if the
              worker is OOM-killed between task completion and result ack.
              [FIXED] decrypt_token(integration.access_token_encrypted) used
              everywhere instead of integration.access_token (AttributeError).
              [FIXED] Chunk worker allows ACTIVE or ERROR status (not just ACTIVE).
              [FIXED] _orchestrate_sync wrapped in top-level try/except safety net.
  2026-03-29: AP-002 — validate_token_or_raise() called in _orchestrate_sync_inner()
              before dispatching the chunk chord.
  2026-03-29: AP-005 — Two sync completion bugs fixed:

  BUG 303.02 (PRODUCT NOT LINKED): _sync_chunk had no await db.commit() after
    handler.upsert_products(). The async session exited without a commit →
    implicit ROLLBACK. All db.add() calls inside upsert_products were discarded.
    Products got flushed (to get their UUID) but ProductIntegrationLink records
    were never persisted. Fix: await db.commit() after upsert_products().

  BUG 303.01 (SYNC NEVER COMPLETES): trigger_sync (sync.py) now creates an
    IntegrationSyncLog before dispatching. The Celery task closes it via
    _close_open_sync_log() in all terminal paths: _sync_single_pass (success
    and failure), _mark_sync_complete (chord success), _handle_sync_error
    (chord failure), and the orchestrator top-level safety net.
    This gives recover_stuck_syncs a reliable anchor — previously it fell to
    a fragile else branch for integrations with no open log, silently skipping
    integrations that had previously synced successfully.

Three layers of stuck-sync defense:
  Layer 1 — SyncBaseTask.on_failure: fires on any unhandled exception.
  Layer 2 — SyncBaseTask.after_return: fires after any task exit (safety net).
  Layer 3 — recover_stuck_syncs Beat task: scans DB every 5 min for integrations
             stuck in "syncing" past 15 min.

WooCommerce: offset pagination, single-pass only until parallel path is built.
Shopify: cursor-based parallel chord — fetch_product_cursors() first, then dispatch.
"""

import celery as celery_lib
from celery import chord, group
from celery.exceptions import SoftTimeLimitExceeded
from sqlmodel import select
from uuid import UUID

from core.encryption import decrypt_token
from core.logging import get_logger
from services.integration.exceptions import CredentialsInvalidError
from workers.celery_app import celery_app
from workers.tasks.ingestion_tasks import get_task_session_maker, run_async

logger = get_logger(__name__)

CHUNK_SIZE = 100
MAX_RETRIES = 3


# ==============================================================================
# LAYER 1 + 2: SyncBaseTask
# ==============================================================================

class SyncBaseTask(celery_lib.Task):
    """
    Custom Celery base class for sync tasks.

    Guarantees sync_status always reaches "idle" or "error" regardless of
    how the task exits — unhandled exception, worker crash, soft timeout.
    """

    abstract = True

    def _reset_sync_status(self, integration_id: str, error_msg: str) -> None:
        """Reset sync_status to 'error' synchronously. Safe to call from hooks."""
        import asyncio
        from models.integration import Integration

        async def _do_reset():
            session_maker = get_task_session_maker()
            async with session_maker() as db:
                stmt = select(Integration).where(
                    Integration.id == UUID(integration_id)
                )
                result = await db.execute(stmt)
                integration = result.scalars().first()
                if integration and integration.sync_status == "syncing":
                    integration.sync_status = "error"
                    integration.error_message = error_msg[:500]
                    await db.commit()
                    logger.info(
                        "SyncBaseTask: reset sync_status to error",
                        integration_id=integration_id,
                    )

        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(asyncio.run, _do_reset())
                    future.result(timeout=10)
            else:
                loop.run_until_complete(_do_reset())
        except Exception as e:
            logger.error(
                "SyncBaseTask: failed to reset sync_status",
                integration_id=integration_id,
                error=str(e),
            )

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        """Layer 1: fires on any unhandled exception from the task."""
        integration_id = args[0] if args else kwargs.get("integration_id")
        if integration_id:
            logger.error(
                "SyncBaseTask.on_failure",
                integration_id=integration_id,
                exc_type=type(exc).__name__,
                task_id=task_id,
            )
            self._reset_sync_status(
                integration_id,
                f"{type(exc).__name__}: {str(exc)}",
            )

    def after_return(self, status, retval, task_id, args, kwargs, einfo):
        """Layer 2: fires after any task exit. Safety net for non-SUCCESS."""
        if status in ("SUCCESS", "RETRY"):
            return
        integration_id = args[0] if args else kwargs.get("integration_id")
        if integration_id:
            logger.warning(
                "SyncBaseTask.after_return: non-success exit",
                integration_id=integration_id,
                status=status,
                task_id=task_id,
            )
            self._reset_sync_status(
                integration_id,
                f"Task ended with status: {status}",
            )


# ==============================================================================
# SYNC LOG HELPER (AP-005 BUG 303.01)
# ==============================================================================

async def _close_open_sync_log(
    db,
    integration_id: str,
    success: bool,
    created: int = 0,
    updated: int = 0,
    deleted: int = 0,
    error_details: str | None = None,
    apply_counts: bool = True,
) -> None:
    """
    Close the most recent open IntegrationSyncLog for this integration.

    Called from all terminal sync paths so that:
    - recover_stuck_syncs sees a completed log and stops treating this
      integration as stuck (previously it fell to a fragile else branch
      that silently skipped integrations with prior completed syncs).
    - get_sync_progress can show accurate results from the latest sync.

    The log is created by trigger_sync in sync.py. If no open log exists
    (e.g. direct Celery invocation without going through trigger_sync),
    this is a no-op. Caller is responsible for the commit.
    """
    from datetime import UTC, datetime
    from models.integration import IntegrationSyncLog

    try:
        stmt = (
            select(IntegrationSyncLog)
            .where(IntegrationSyncLog.integration_id == UUID(integration_id))
            .where(IntegrationSyncLog.completed_at.is_(None))
            .order_by(IntegrationSyncLog.started_at.desc())
            .limit(1)
        )
        result = await db.execute(stmt)
        sync_log = result.scalars().first()

        if sync_log:
            now = datetime.now(UTC)
            sync_log.success = success
            sync_log.completed_at = now
            # Parallel chunks already added their counts with SQL `column = column + :n`.
            # Overwriting here would replace that sum with whatever this caller passed.
            if apply_counts:
                sync_log.products_created = created
                sync_log.products_updated = updated
                sync_log.products_deleted = deleted
            sync_log.duration_seconds = (now - sync_log.started_at).total_seconds()
            if error_details:
                sync_log.error_details = error_details[:1000]
            db.add(sync_log)
    except Exception as exc:
        # Never let log-closing failures propagate — sync result is already committed.
        logger.warning(
            "_close_open_sync_log failed (non-fatal)",
            integration_id=integration_id,
            error=str(exc),
        )


async def _fetch_open_sync_log(db, integration_id: str):
    """Return the open sync log, or None. Does not create one."""
    from models.integration import IntegrationSyncLog

    stmt = (
        select(IntegrationSyncLog)
        .where(IntegrationSyncLog.integration_id == UUID(integration_id))
        .where(IntegrationSyncLog.completed_at.is_(None))
        .order_by(IntegrationSyncLog.started_at.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    return result.scalars().first()


async def _increment_open_sync_counters(
    db,
    integration_id: str,
    created: int,
    updated: int,
    deleted: int,
) -> None:
    """Add this chunk's counts with one SQL update: column = column + :n.

    Two chunks can run this at the same time. The database applies each
    addition to the current row, so neither increment is dropped.
    """
    from sqlalchemy import update

    from models.integration import IntegrationSyncLog

    open_log_id = (
        select(IntegrationSyncLog.id)
        .where(IntegrationSyncLog.integration_id == UUID(integration_id))
        .where(IntegrationSyncLog.completed_at.is_(None))
        .order_by(IntegrationSyncLog.started_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    stmt = (
        update(IntegrationSyncLog)
        .where(IntegrationSyncLog.id == open_log_id)
        .values(
            products_created=IntegrationSyncLog.products_created + int(created),
            products_updated=IntegrationSyncLog.products_updated + int(updated),
            products_deleted=IntegrationSyncLog.products_deleted + int(deleted),
        )
    )
    await db.execute(stmt)


# ==============================================================================
# ORCHESTRATOR
# ==============================================================================

@celery_app.task(
    name="workers.tasks.sync_tasks.sync_integration_products",
    bind=True,
    base=SyncBaseTask,
    max_retries=MAX_RETRIES,
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    soft_time_limit=270,
    time_limit=300,
)
def sync_integration_products(self, integration_id: str, user_id: str) -> dict:
    """
    Orchestrate a full product sync for one integration.

    Shopify: fetch_product_cursors() → parallel chord of chunk tasks.
    WooCommerce: single-pass via sync_all_products.
    """
    return run_async(_orchestrate_sync(self, integration_id, user_id))


async def _orchestrate_sync(task_self, integration_id: str, user_id: str) -> dict:
    session_maker = get_task_session_maker()

    try:
        return await _orchestrate_sync_inner(
            task_self, integration_id, user_id, session_maker,
        )
    except Exception as exc:
        logger.error(
            "sync orchestrator unhandled error — resetting sync_status",
            integration_id=integration_id,
            error=str(exc),
        )
        try:
            from models.integration import Integration
            async with session_maker() as db:
                stmt = select(Integration).where(Integration.id == UUID(integration_id))
                result = await db.execute(stmt)
                integration = result.scalars().first()
                if integration and integration.sync_status == "syncing":
                    if isinstance(exc, SoftTimeLimitExceeded):
                        message = "Sync timed out before it finished. Please try again."
                    else:
                        message = str(exc).strip() or type(exc).__name__
                    integration.sync_status = "error"
                    integration.error_message = message[:500]
                    await _close_open_sync_log(
                        db, integration_id, success=False,
                        error_details=f"Orchestrator error: {message}",
                    )
                    await db.commit()
        except Exception:
            logger.exception(
                "sync orchestrator: failed to reset sync_status after error",
                integration_id=integration_id,
            )
        raise


async def _orchestrate_sync_inner(
    task_self, integration_id: str, user_id: str, session_maker,
) -> dict:
    from models.integration import Integration, IntegrationStatus

    async with session_maker() as db:
        stmt = select(Integration).where(
            Integration.id == UUID(integration_id),
            Integration.user_id == UUID(user_id),
            Integration.status.in_([IntegrationStatus.ACTIVE, IntegrationStatus.ERROR]),
        )
        result = await db.execute(stmt)
        integration = result.scalars().first()

        if not integration:
            logger.warning(
                "sync_integration_products: no active/error integration found",
                integration_id=integration_id,
                user_id=user_id,
            )
            stmt2 = select(Integration).where(Integration.id == UUID(integration_id))
            result2 = await db.execute(stmt2)
            integration2 = result2.scalars().first()
            if integration2 and integration2.sync_status == "syncing":
                integration2.sync_status = "error"
                integration2.error_message = "Integration not found or not active"
                await _close_open_sync_log(
                    db, integration_id, success=False,
                    error_details="Integration not found or not active",
                )
                await db.commit()
            return {
                "success": False,
                "error": "Integration not found or not active",
                "integration_id": integration_id,
            }

        platform = getattr(integration, "platform", "").lower()

        if platform != "shopify":
            return await _sync_single_pass(db, integration, integration_id, user_id)

        store_url = integration.store_url
        access_token = decrypt_token(integration.access_token_encrypted)

    from services.integration.shopify_service import ShopifyService

    shopify = ShopifyService()

    # AP-002: validate token before dispatching chord
    try:
        await shopify.validate_token_or_raise(
            store_url=store_url,
            access_token=access_token,
            integration_id=integration_id,
        )
    except CredentialsInvalidError:
        logger.warning(
            "sync orchestrator: token invalid — marking ERROR, skipping chord dispatch",
            integration_id=integration_id,
        )
        async with session_maker() as db:
            from models.integration import Integration, IntegrationStatus
            stmt = select(Integration).where(Integration.id == UUID(integration_id))
            result = await db.execute(stmt)
            integration = result.scalars().first()
            if integration:
                integration.status = IntegrationStatus.ERROR
                integration.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
                integration.sync_status = "idle"
                await _close_open_sync_log(
                    db, integration_id, success=False,
                    error_details=CredentialsInvalidError.DEFAULT_MESSAGE,
                )
                await db.commit()
        return {
            "success": False,
            "error": CredentialsInvalidError.DEFAULT_MESSAGE,
            "integration_id": integration_id,
            "requires_reconnect": True,
        }

    cursors = await shopify.fetch_product_cursors(
        store_url=store_url,
        access_token=access_token,
        page_size=CHUNK_SIZE,
    )

    logger.info(
        "sync orchestrator: cursor enumeration complete",
        integration_id=integration_id,
        chunks=len(cursors),
        chunk_size=CHUNK_SIZE,
    )

    if len(cursors) <= 1:
        async with session_maker() as db:
            stmt = select(Integration).where(Integration.id == UUID(integration_id))
            result = await db.execute(stmt)
            integration = result.scalars().first()
            return await _sync_single_pass(db, integration, integration_id, user_id)

    chunk_tasks = group(
        sync_integration_products_chunk.si(
            integration_id=integration_id,
            user_id=user_id,
            cursor=cursor,
            limit=CHUNK_SIZE,
        )
        for cursor in cursors
    )

    callback = sync_integration_products_complete.si(
        integration_id=integration_id,
        user_id=user_id,
        total_chunks=len(cursors),
    )
    error_callback = sync_integration_products_error.s(
        integration_id=integration_id,
        user_id=user_id,
    )

    # Attach the errback on the callback signature before the chord is
    # applied. chord(...)(callback) returns an AsyncResult, and Celery 5.6
    # AsyncResult has no link_error — calling it raises after the chunks
    # are already dispatched, so the errback never runs. A killed chunk
    # then never calls sync_integration_products_error.
    callback.on_error(error_callback)
    chord(chunk_tasks)(callback)

    return {
        "success": True,
        "mode": "parallel",
        "integration_id": integration_id,
        "chunks_dispatched": len(cursors),
    }


# ==============================================================================
# CHUNK WORKER
# ==============================================================================

@celery_app.task(
    name="workers.tasks.sync_tasks.sync_integration_products_chunk",
    bind=True,
    base=SyncBaseTask,
    max_retries=MAX_RETRIES,
    retry_backoff=True,
    retry_backoff_max=120,
    retry_jitter=True,
    soft_time_limit=240,
    time_limit=270,
)
def sync_integration_products_chunk(
    self,
    integration_id: str,
    user_id: str,
    cursor: str | None,
    limit: int,
) -> dict:
    """Fetch and upsert one page of products starting at `cursor`."""
    return run_async(_sync_chunk(self, integration_id, user_id, cursor, limit))


async def _sync_chunk(
    task_self,
    integration_id: str,
    user_id: str,
    cursor: str | None,
    limit: int,
) -> dict:
    from models.integration import Integration, IntegrationStatus
    from services.integration.handlers.product_sync_handler import ProductSyncHandler
    from services.integration.repositories.link_repo import LinkRepository
    from services.integration.repositories.product_repo import ProductRepository
    from services.integration.shopify_service import ShopifyService

    session_maker = get_task_session_maker()

    async with session_maker() as db:
        stmt = select(Integration).where(
            Integration.id == UUID(integration_id),
            Integration.user_id == UUID(user_id),
            Integration.status.in_([IntegrationStatus.ACTIVE, IntegrationStatus.ERROR]),
        )
        result = await db.execute(stmt)
        integration = result.scalars().first()

        if not integration:
            logger.warning(
                "sync_chunk: integration not found or not active/error",
                integration_id=integration_id,
                cursor=cursor,
            )
            return {
                "success": False,
                "cursor": cursor,
                "error": "Integration not found",
            }

        try:
            shopify = ShopifyService()
            sync_result = await shopify.fetch_products(
                store_url=integration.store_url,
                access_token=decrypt_token(integration.access_token_encrypted),
                cursor=cursor,
                limit=limit,
            )

            if not sync_result.success:
                raise RuntimeError(f"fetch_products failed: {sync_result.error}")

            product_repo = ProductRepository(db)
            link_repo = LinkRepository(db)
            handler = ProductSyncHandler(db, product_repo, link_repo)

            created, updated, deleted = await handler.upsert_products(
                integration=integration,
                external_products=sync_result.products,
            )
            await _increment_open_sync_counters(
                db, integration_id, created, updated, deleted,
            )

            # AP-005 BUG 303.02: commit all upserts for this chunk.
            # Without this, the async session exits the `async with` block
            # without a commit → SQLAlchemy implicit ROLLBACK. Every db.add()
            # call inside upsert_products is discarded. Products may get
            # flushed (to get their UUID) but ProductIntegrationLink records
            # are never written to the DB — which is exactly why products
            # appeared in the products table with no linked integration records.
            await db.commit()

        except SoftTimeLimitExceeded:
            logger.warning(
                "sync_chunk soft timeout — retrying",
                integration_id=integration_id,
                cursor=cursor,
            )
            raise task_self.retry(countdown=30)
        except Exception as exc:
            logger.error(
                "sync_chunk failed",
                integration_id=integration_id,
                cursor=cursor,
                error=str(exc),
            )
            raise task_self.retry(exc=exc)

        result_dict = {
            "success": True,
            "integration_id": integration_id,
            "cursor": cursor,
            "created": created,
            "updated": updated,
            "deleted": deleted,
        }
        logger.info("sync_chunk complete", **result_dict)
        return result_dict


# ==============================================================================
# CHORD SUCCESS CALLBACK
# ==============================================================================

@celery_app.task(name="workers.tasks.sync_tasks.sync_integration_products_complete")
def sync_integration_products_complete(
    chunk_results: list,
    integration_id: str,
    user_id: str,
    total_chunks: int,
) -> dict:
    """Aggregate chunk results and mark integration as idle or error."""
    return run_async(
        _mark_sync_complete(chunk_results, integration_id, user_id, total_chunks)
    )


async def _mark_sync_complete(
    chunk_results: list,
    integration_id: str,
    user_id: str,
    total_chunks: int,
) -> dict:
    from datetime import UTC, datetime
    from models.integration import Integration

    safe_results = chunk_results or []
    sentinel_fails = [r for r in safe_results if not r or not r.get("success")]

    session_maker = get_task_session_maker()
    async with session_maker() as db:
        stmt = select(Integration).where(Integration.id == UUID(integration_id))
        result = await db.execute(stmt)
        integration = result.scalars().first()

        # Chunks already added their counts in SQL. Read those columns.
        # Summing the chunk dicts here drops any chunk whose result was lost,
        # and it used to overwrite the log with that partial sum.
        sync_log = await _fetch_open_sync_log(db, integration_id)
        if sync_log is not None:
            total_created = int(sync_log.products_created or 0)
            total_updated = int(sync_log.products_updated or 0)
            total_deleted = int(sync_log.products_deleted or 0)
        else:
            total_created = 0
            total_updated = 0
            total_deleted = 0

        if integration:
            integration.sync_status = "error" if sentinel_fails else "idle"
            integration.products_synced = total_created + total_updated
            if not sentinel_fails:
                integration.last_sync_at = datetime.now(UTC)
                integration.error_message = None

        # AP-005 BUG 303.01: close the open sync log created by trigger_sync.
        error_details = (
            f"{len(sentinel_fails)} of {total_chunks} chunks failed"
            if sentinel_fails else None
        )
        await _close_open_sync_log(
            db, integration_id,
            success=not sentinel_fails,
            error_details=error_details,
            apply_counts=False,
        )
        await db.commit()

    summary = {
        "success": not sentinel_fails,
        "integration_id": integration_id,
        "chunks_total": total_chunks,
        "chunks_failed": len(sentinel_fails),
        "total_created": total_created,
        "total_updated": total_updated,
        "total_deleted": total_deleted,
    }
    logger.info("sync complete (all chunks)", **summary)
    return summary


# ==============================================================================
# CHORD ERROR CALLBACK
# ==============================================================================

@celery_app.task(name="workers.tasks.sync_tasks.sync_integration_products_error")
def sync_integration_products_error(
    request,
    exc,
    traceback,
    integration_id: str,
    user_id: str,
) -> None:
    """
    Fires when a chunk exhausts retries and raises (not sentinel returns).
    The errback is attached with callback.on_error before the chord is sent.
    """
    return run_async(_handle_sync_error(request, exc, traceback, integration_id, user_id))


async def _handle_sync_error(
    request, exc, traceback, integration_id: str, user_id: str,
) -> None:
    import json
    from datetime import UTC, datetime
    from models.integration import Integration

    logger.error(
        "sync chord failed — marking integration as error",
        integration_id=integration_id,
        exc=str(exc),
    )

    session_maker = get_task_session_maker()
    async with session_maker() as db:
        stmt = select(Integration).where(Integration.id == UUID(integration_id))
        result = await db.execute(stmt)
        integration = result.scalars().first()
        if integration:
            integration.sync_status = "error"
            integration.error_message = str(exc)[:500]
            try:
                integration.last_error = json.dumps({
                    "failed_at": datetime.now(UTC).isoformat(),
                    "exc_type": type(exc).__name__,
                    "exc_message": str(exc),
                    "celery_task_id": getattr(request, "id", None),
                })
            except Exception:
                pass

        # AP-005 BUG 303.01: close the open sync log on chord hard failure.
        await _close_open_sync_log(
            db, integration_id,
            success=False,
            error_details=f"Chord error: {type(exc).__name__}: {str(exc)[:400]}",
            apply_counts=False,
        )
        await db.commit()
        logger.info("sync dead-letter recorded", integration_id=integration_id)


# ==============================================================================
# SINGLE-PASS HELPER
# ==============================================================================

async def _sync_single_pass(db, integration, integration_id: str, user_id: str) -> dict:
    """
    Single-pass sync for small Shopify stores or WooCommerce.
    Sets sync_status = "idle" on success, "error" on failure.
    """
    from datetime import UTC, datetime
    from models.integration import Integration
    from services.integration.handlers.product_sync_handler import ProductSyncHandler
    from services.integration.repositories.link_repo import LinkRepository
    from services.integration.repositories.product_repo import ProductRepository

    try:
        product_repo = ProductRepository(db)
        link_repo = LinkRepository(db)
        handler = ProductSyncHandler(db, product_repo, link_repo)

        created, updated, deleted = await handler.sync_all_products(
            integration, sync_type="full"
        )

        integration.sync_status = "idle"
        integration.last_sync_at = datetime.now(UTC)
        integration.products_synced = created + updated
        integration.error_message = None

        # AP-005 BUG 303.01: close the open sync log on success.
        await _close_open_sync_log(
            db, integration_id,
            success=True,
            created=created,
            updated=updated,
            deleted=deleted,
        )
        await db.commit()

        result_dict = {
            "success": True,
            "mode": "single_pass",
            "integration_id": integration_id,
            "created": created,
            "updated": updated,
            "deleted": deleted,
        }
        logger.info("sync_integration_products (single-pass) complete", **result_dict)
        return result_dict

    except Exception as exc:
        logger.error(
            "sync_integration_products (single-pass) failed",
            integration_id=integration_id,
            error=str(exc),
        )
        try:
            stmt = select(Integration).where(Integration.id == UUID(integration_id))
            result = await db.execute(stmt)
            integration_row = result.scalars().first()
            if integration_row:
                integration_row.sync_status = "error"
                integration_row.error_message = str(exc)[:500]
            # AP-005 BUG 303.01: close the open sync log on failure.
            await _close_open_sync_log(
                db, integration_id,
                success=False,
                error_details=f"{type(exc).__name__}: {str(exc)[:400]}",
            )
            await db.commit()
        except Exception:
            pass
        raise




    