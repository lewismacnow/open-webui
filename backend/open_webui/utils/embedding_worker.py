"""Durable knowledge-base embedding worker.

Ingestion is split into two phases:

  1. Upload (fast)  — files are stored and a ``knowledge_file`` link row is
     created immediately with ``status='pending'``. No embedding happens on the
     request path, so the user never has to keep a session open.
  2. Embed (durable) — this worker drains pending links, embeds each file into
     its knowledge-base collection, and flips the link to ``completed`` (or
     ``failed`` + error).

Because the queue *is* the ``knowledge_file.status`` column in the database,
work survives a server restart: on startup the worker simply keeps draining
whatever is still ``pending``. The claim is atomic (UPDATE ... WHERE
status='pending'), so it is safe to run one of these per process even across
replicas.
"""

import asyncio
import logging
import os
import random
import time

from open_webui.constants import ERROR_MESSAGES
from open_webui.internal.db import get_async_db
from open_webui.models.files import Files
from open_webui.models.knowledge import Knowledges
from open_webui.models.users import Users
from open_webui.routers.retrieval import ProcessFileForm, process_file
from open_webui.utils.misc import BackgroundRequest, is_internal_error, is_missing_source_file, is_permanent_rejection

log = logging.getLogger(__name__)

# How long to wait between polls when the queue is empty. Kept short because
# the loop already sleeps only when there is nothing to do.
EMBEDDING_WORKER_IDLE_INTERVAL = float(os.getenv('EMBEDDING_WORKER_IDLE_INTERVAL', '5'))

# A file uploaded toward a KB whose extraction never finished (status stuck at
# pending/processing, never linked) is recovered by re-driving extraction. Only
# files untouched for this many seconds are recovered, so a live upload still
# being processed is never disturbed.
EMBEDDING_RECOVERY_AGE = int(os.getenv('EMBEDDING_RECOVERY_AGE', '600'))
# Minimum gap between automatic recovery sweeps.
EMBEDDING_RECOVERY_INTERVAL = int(os.getenv('EMBEDDING_RECOVERY_INTERVAL', '300'))

# How many times a file may fail embedding before the attempt budget is
# spent. Between attempts the file is re-queued at the END of the pending
# queue, so a transient provider error (rate limit, timeout, provider
# restart) is retried after the rest of the queue has drained instead of
# blocking it. Spending the budget does NOT delete the file: only a
# permanent content rejection does (see PERMANENT_REJECTION_MARKERS).
MAX_EMBED_ATTEMPTS = int(os.getenv('EMBEDDING_MAX_ATTEMPTS', '3'))
# How often to sweep links left in 'failed' (e.g. by a worker crash or a
# failure recorded before the retry policy existed) back into the queue.
FAILED_REQUEUE_INTERVAL = int(os.getenv('EMBEDDING_FAILED_REQUEUE_INTERVAL', '300'))

# A file is only removed from the knowledge base when its CONTENT can never
# be embedded. Everything else - a provider outage, a timeout, a missing
# dependency, a misconfiguration, or a bug in our own code - is not a
# permanent rejection, and must never delete a user's file.
#   - 'duplicate content'          -> ERROR_MESSAGES.DUPLICATE_CONTENT
#   - the empty-content message    -> ERROR_MESSAGES.EMPTY_CONTENT
PERMANENT_REJECTION_MARKERS = (
    'duplicate content',
    ERROR_MESSAGES.EMPTY_CONTENT.lower(),
)


def _is_permanent_rejection(detail: str) -> bool:
    """True when the file's content itself can never be embedded."""
    return is_permanent_rejection(detail, PERMANENT_REJECTION_MARKERS)


def _is_duplicate_content(detail: str) -> bool:
    """True when the same content is already in this knowledge collection."""
    return 'duplicate content' in str(detail).lower()


async def recover_stuck_extractions(app, knowledge_id: str | None = None, ignore_age: bool = False) -> int:
    """Re-drive files orphaned in the extraction phase.

    For each stuck file: re-run extraction from its stored bytes, then create a
    'pending' link so the embedding worker finishes the job. On failure the file
    is marked 'failed' so it surfaces in the UI instead of spinning forever.

    Returns the number of files re-driven. Scope to one KB and/or ignore the age
    threshold for the manual trigger.
    """
    cutoff = None if ignore_age else int(time.time()) - EMBEDDING_RECOVERY_AGE
    stuck = await Files.get_stuck_knowledge_files(cutoff=cutoff, knowledge_id=knowledge_id)
    if not stuck:
        return 0

    log.info(f'Recovering {len(stuck)} stuck extraction(s)')
    request = BackgroundRequest(app)
    recovered = 0

    for file in stuck:
        kb_id = (file.meta or {}).get('data', {}).get('knowledge_id')
        if not kb_id:
            continue
        user = await Users.get_user_by_id(file.user_id)
        if not user:
            await Files.update_file_data_by_id(file.id, {'status': 'failed', 'error': 'Owner user not found'})
            continue

        # Claim: stamping updated_at (now) moves the row past the age cutoff so a
        # concurrent/next sweep won't pick it again while we work on it.
        await Files.update_file_data_by_id(file.id, {'status': 'processing'})
        try:
            async with get_async_db() as db:
                await process_file(request, ProcessFileForm(file_id=file.id), user=user, db=db)
            if not await Knowledges.has_file(kb_id, file.id):
                await Knowledges.add_file_to_knowledge_by_id(
                    knowledge_id=kb_id,
                    file_id=file.id,
                    user_id=user.id,
                    directory_id=(file.meta or {}).get('data', {}).get('directory_id'),
                    status='pending',
                )
            recovered += 1
        except Exception as e:
            log.warning(f'Recovery failed for stuck file {file.id}: {e}')
            detail = getattr(e, 'detail', None) or str(e)
            await Files.update_file_data_by_id(file.id, {'status': 'failed', 'error': str(detail)})

    return recovered


async def _embed_one(app, link) -> None:
    """Embed a single claimed link into its knowledge-base collection."""
    # The ingestion path is request-scoped but runs here outside any HTTP
    # context, so it gets a stand-in request instead of a real one. The
    # stand-in has to cover everything the path touches: request.app.state
    # (the embedding function), request.client (the caller's IP - there is
    # none here), request.state and await request.body().
    request = BackgroundRequest(app)

    user = await Users.get_user_by_id(link.user_id)
    if not user:
        # Permanent failure - the owner is gone, retrying cannot help.
        await Knowledges.set_embedding_status(
            link.knowledge_id,
            link.file_id,
            'failed',
            error='Owner user not found',
        )
        await _remove_failed_file(link)
        return

    file = await Files.get_file_by_id(link.file_id)
    if not file:
        # Permanent failure - the file row is gone.
        await Knowledges.set_embedding_status(
            link.knowledge_id,
            link.file_id,
            'failed',
            error='File not found',
        )
        await _remove_failed_file(link)
        return

    # Ignored files are excluded from knowledge queries: do not embed them
    # (the metadata enrichment marks low-value documents as ignored).
    if (file.meta or {}).get('ignored'):
        await Knowledges.set_embedding_status(
            link.knowledge_id,
            link.file_id,
            'ignored',
        )
        return

    try:
        # Link-first ingestion (GitHub sync, durable upload path): a linked
        # file may not have gone through extraction yet. The KB-copy branch
        # of process_file reuses file-{id} chunks and raises
        # EMPTY_CONTENT when neither chunks nor stored data.content exist -
        # so run the extraction pass first whenever the file is not marked
        # completed, then do the KB copy.
        #
        # A file that already has its extracted text stored needs no new
        # extraction: the KB-copy branch embeds from the stored text when
        # the per-file chunks are gone. That also covers a file whose bytes
        # are no longer in storage - the text we already have is enough.
        has_stored_content = bool((file.data or {}).get('content'))
        async with get_async_db() as db:
            if (file.data or {}).get('status') != 'completed' and not has_stored_content:
                await process_file(
                    request,
                    ProcessFileForm(file_id=link.file_id),
                    user=user,
                    db=db,
                )
            # process_file forwards `db` to its model calls, so it must receive a
            # real session (its default is a FastAPI Depends sentinel).
            await process_file(
                request,
                ProcessFileForm(file_id=link.file_id, collection_name=link.knowledge_id),
                user=user,
                db=db,
            )
        await Knowledges.set_embedding_status(link.knowledge_id, link.file_id, 'completed')
    except Exception as e:
        detail = getattr(e, 'detail', None) or str(e)
        # A duplicate-content conflict is permanent: the same bytes are
        # already in this knowledge collection under another file, so
        # re-adding them can never succeed. Retrying is pointless - the
        # duplicate file is removed instead.
        if _is_duplicate_content(detail):
            log.warning(
                'Embedding skipped for file %s in KB %s: %s - removing the duplicate file',
                link.file_id,
                link.knowledge_id,
                detail,
            )
            await Knowledges.set_embedding_status(link.knowledge_id, link.file_id, 'failed', error=str(detail))
            await _remove_failed_file(link)
            return

        # The file's row exists but its bytes are no longer in storage. This
        # can succeed neither now nor on an immediate retry, so the link is
        # marked failed at once with the reason, instead of burning the
        # attempt budget on three identical failures. The file is kept: it
        # is not its content that was rejected. It comes back through the
        # manual retry once the bytes are restored, or - for a synced file -
        # through the next sync, which re-fetches a file missing from
        # storage.
        if is_missing_source_file(e):
            log.warning(
                'Embedding failed for file %s in KB %s: its stored file is missing from storage - '
                'marking it failed and keeping the file: %s',
                link.file_id,
                link.knowledge_id,
                detail,
            )
            await Knowledges.set_embedding_status(
                link.knowledge_id,
                link.file_id,
                'failed',
                error=str(detail),
            )
            return

        # An internal error is a bug on our side, not a statement about the
        # file. It must never delete the user's file, and it must not burn
        # the attempt budget either: the link is only marked failed, so the
        # periodic sweep picks it up again once the bug is fixed.
        if is_internal_error(e):
            log.exception(
                'Embedding failed for file %s in KB %s: %s - internal error, keeping the file',
                link.file_id,
                link.knowledge_id,
                detail,
            )
            await Knowledges.set_embedding_status(link.knowledge_id, link.file_id, 'failed', error=str(detail))
            return

        outcome = await Knowledges.record_embedding_failure(
            link.knowledge_id,
            link.file_id,
            error=str(detail),
            max_attempts=MAX_EMBED_ATTEMPTS,
        )
        if outcome == 'requeued':
            log.warning(
                'Embedding failed for file %s in KB %s: %s - requeued at the end of the queue '
                'for another attempt (max %d)',
                link.file_id,
                link.knowledge_id,
                detail,
                MAX_EMBED_ATTEMPTS,
            )
            return
        if outcome == 'abandoned':
            # The attempt budget is spent. The file is only removed when its
            # CONTENT can never be embedded; a provider outage, a timeout, a
            # misconfiguration or a transient failure keeps the file (the
            # link is already marked failed).
            if not _is_permanent_rejection(detail):
                log.warning(
                    'Embedding failed for file %s in KB %s after %d attempts: %s - keeping the file '
                    '(not a permanent embedding rejection)',
                    link.file_id,
                    link.knowledge_id,
                    MAX_EMBED_ATTEMPTS,
                    detail,
                )
                return
            log.warning(
                'Embedding failed for file %s in KB %s after %d attempts: %s - removing the file',
                link.file_id,
                link.knowledge_id,
                MAX_EMBED_ATTEMPTS,
                detail,
            )
            await _remove_failed_file(link)
            return
        log.warning(f'Embedding failed for file {link.file_id} in KB {link.knowledge_id}: {e}')


async def _remove_failed_file(link) -> None:
    """Remove a file whose content can never be embedded.

    Deletes the file's vector chunks (per-file collection + the KB
    collection), the knowledge_file link and the file row, so the file
    disappears from the knowledge base instead of being retried forever.
    Only called for a permanent rejection (duplicate or empty content) -
    every other failure keeps the file. Every step is best-effort: a
    failure here must not kill the worker loop.
    """
    file_id = link.file_id
    knowledge_id = link.knowledge_id
    try:
        from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT

        file_collection = f'file-{file_id}'
        try:
            if await ASYNC_VECTOR_DB_CLIENT.has_collection(collection_name=file_collection):
                await ASYNC_VECTOR_DB_CLIENT.delete_collection(collection_name=file_collection)
        except Exception as exc:
            log.debug('Could not delete collection %s: %s', file_collection, exc)
        try:
            await ASYNC_VECTOR_DB_CLIENT.delete(collection_name=knowledge_id, filter={'file_id': file_id})
        except Exception as exc:
            log.debug('Could not delete chunks of %s in %s: %s', file_id, knowledge_id, exc)
    except Exception as exc:
        log.debug('Vector cleanup for %s failed: %s', file_id, exc)

    try:
        await Knowledges.remove_file_from_knowledge_by_id(knowledge_id, file_id)
    except Exception as exc:
        log.warning('Could not remove link for file %s: %s', file_id, exc)
    try:
        await Files.delete_file_by_id(file_id)
    except Exception as exc:
        log.warning('Could not delete file %s: %s', file_id, exc)


async def recover_failed_embeddings(app) -> int:
    """Re-queue links left in 'failed' whose attempt budget is not spent.

    Files that failed before the retry policy existed (legacy rows have
    attempts IS NULL), or that failed while the worker was down, are put
    back into the queue. Files that already exhausted their attempts are
    left alone - the worker removes them on the next failure handling.

    Returns the number of links re-queued.
    """
    try:
        requeued = await Knowledges.requeue_failed_embeddings_with_budget(max_attempts=MAX_EMBED_ATTEMPTS)
    except Exception:
        log.exception('Embedding worker: failed to re-queue failed embeddings')
        return 0
    if requeued:
        log.info('Re-queued %d failed embedding(s) for another attempt', requeued)
    return requeued


async def embedding_worker_loop(app) -> None:
    """Continuously drain pending knowledge-base embeddings."""
    log.info(f'Embedding worker started (idle interval: {EMBEDDING_WORKER_IDLE_INTERVAL}s)')

    # Recover links left 'processing' by a previous run that was killed
    # mid-embed — without this they would never be re-driven.
    try:
        recovered = await Knowledges.requeue_stale_processing_embeddings()
        if recovered:
            log.info(f'Re-queued {recovered} stale processing embedding(s) from a previous run')
    except Exception:
        log.exception('Embedding worker: failed to recover stale processing rows')

    # Recover extraction-phase orphans on startup, then periodically.
    last_recovery = 0.0
    last_failed_requeue = 0.0

    while True:
        try:
            # Periodic recovery sweep when due (also runs immediately on first
            # iteration since last_recovery starts at 0).
            if time.time() - last_recovery >= EMBEDDING_RECOVERY_INTERVAL:
                last_recovery = time.time()
                try:
                    recovered = await recover_stuck_extractions(app)
                    if recovered:
                        log.info(f'Recovered {recovered} stuck extraction(s)')
                except Exception:
                    log.exception('Embedding worker: stuck-extraction recovery failed')

            # Re-queue files whose embedding failed (legacy rows, or a
            # failure recorded while the worker was down) so they get
            # another attempt. Files that already used up their attempt
            # budget are left alone.
            if time.time() - last_failed_requeue >= FAILED_REQUEUE_INTERVAL:
                last_failed_requeue = time.time()
                try:
                    await recover_failed_embeddings(app)
                except Exception:
                    log.exception('Embedding worker: failed-embedding re-queue failed')

            link = await Knowledges.claim_next_pending_embedding()
            if link is None:
                # Nothing to do (or lost a claim race) — back off briefly.
                await asyncio.sleep(EMBEDDING_WORKER_IDLE_INTERVAL + random.uniform(0, 1))
                continue

            await _embed_one(app, link)
            # Immediately loop to grab the next item without sleeping.
        except Exception:
            log.exception('Embedding worker error')
            await asyncio.sleep(EMBEDDING_WORKER_IDLE_INTERVAL)
