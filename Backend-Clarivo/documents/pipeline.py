"""
Background ingestion pipeline.

A document has to travel from ``pending_extraction`` to ``classified``,
and until now the browser drove every hop of that journey — which meant
the pipeline only advanced when someone clicked Refresh, and stalled
entirely if they navigated away from the Files tab.

This module moves ownership server-side.  ``ConfirmUploadView`` enqueues
a document and returns immediately; a single daemon worker thread drains
the queue and carries each document the rest of the way.  The frontend
polls the document list purely to *display* progress.

One worker, not a pool: processing serially is what keeps concurrent
uploads from firing simultaneous Gemini calls and tripping the free-tier
rate limit.  Uploads simply queue up behind each other.

The worker is in-memory, so a server restart loses whatever was in
flight.  That is recoverable rather than fatal — ``status`` in DynamoDB
*is* the state machine, so ``resume_stalled_documents`` can pick up any
document that was left mid-pipeline.
"""

import logging
import queue
import threading
import time

from documents.diagnostics import trace_function

logger = logging.getLogger(__name__)

# How long to wait for the extraction Lambda before declaring failure.
EXTRACTION_TIMEOUT_SECONDS = 120
EXTRACTION_POLL_SECONDS = 2

# Statuses that mean extraction is already done — used both to skip the
# wait when resuming, and to decide which stages still need running.
_POST_EXTRACTION_STATUSES = {"extracted", "embedding", "embedded", "classifying"}

# Statuses a document can be resumed from after a restart.  Anything else
# is either finished (``classified``, ``checked``), permanently failed, or
# unreadable (``pending_ocr``).
RESUMABLE_STATUSES = {
    "pending_extraction",
    "extracted",
    "embedding",
    "embedded",
    "classifying",
}

_queue = queue.Queue()

_worker = None
_worker_lock = threading.Lock()

# Documents currently queued or being processed.  Guards against the same
# document being enqueued twice — by a retried upload, or by the resume
# sweep firing while the worker is already on it — which would otherwise
# double-insert its chunks into Weaviate.
_inflight = set()
_inflight_lock = threading.Lock()


def enqueue_document(project_id, doc_id):
    """Queue a document for background processing.

    Returns ``True`` if it was queued, ``False`` if it was already in
    flight and this call was therefore a no-op.
    """
    key = (str(project_id), str(doc_id))

    with _inflight_lock:
        if key in _inflight:
            return False
        _inflight.add(key)

    _ensure_worker_running()
    _queue.put(key)
    logger.info("Document queued project_id=%s doc_id=%s", project_id, doc_id)
    return True


def resume_stalled_documents(project_id, items):
    """Re-queue any document left mid-pipeline by a previous server run.

    *items* is the already-fetched document list, so this costs no extra
    DynamoDB read.  Documents the worker is currently handling are
    filtered out by the in-flight guard inside ``enqueue_document``.
    """
    resumed = 0
    for item in items:
        if item.get("status") not in RESUMABLE_STATUSES:
            continue
        doc_id = item.get("SK", "").replace("DOC#", "")
        if doc_id and enqueue_document(project_id, doc_id):
            resumed += 1

    if resumed:
        logger.info("Resumed %d stalled document(s) for project %s", resumed, project_id)
    return resumed


def _ensure_worker_running():
    """Start the worker thread, if it is not already running."""
    global _worker

    with _worker_lock:
        if _worker is not None and _worker.is_alive():
            return
        _worker = threading.Thread(
            target=_worker_loop,
            name="clarivo-ingestion",
            daemon=True,
        )
        _worker.start()
        logger.info("Ingestion worker thread started")


def _worker_loop():
    """Drain the queue forever, one document at a time."""
    while True:
        key = _queue.get()
        project_id, doc_id = key
        try:
            _process_document(project_id, doc_id)
        except Exception:
            # A failure on one document must never kill the worker and
            # strand every document queued behind it.
            logger.exception(
                "Ingestion failed for document %s (project %s)", doc_id, project_id
            )
        finally:
            with _inflight_lock:
                _inflight.discard(key)
            _queue.task_done()


@trace_function("pipeline.process_document")
def _process_document(project_id, doc_id):
    """Carry one document from wherever it is through to ``classified``.

    Each stage is skipped if a previous run already completed it, so a
    resumed document does not get embedded twice.
    """
    from documents.dynamo import get_document, update_document_status
    from documents.services import classify_and_mark, embed_and_mark

    started = time.monotonic()
    doc = get_document(project_id, doc_id)
    if doc is None:
        logger.error("Document %s (project %s) not found", doc_id, project_id)
        return

    status = doc.get("status")
    logger.info("Ingestion started project_id=%s doc_id=%s status=%s", project_id, doc_id, status)

    # -- Stage 1: wait for the extraction Lambda ----------------------
    if status not in _POST_EXTRACTION_STATUSES:
        doc = _wait_for_extraction(project_id, doc_id)
        if doc is None:
            update_document_status(project_id, doc_id, "failed_extraction")
            return
        status = doc.get("status")

    body = doc.get("body", "")
    if not body:
        # Extraction reported success but produced nothing indexable —
        # a blank scan, or a PDF with no extractable text layer.
        logger.warning("Extraction produced empty text project_id=%s doc_id=%s next_status=failed_extraction", project_id, doc_id)
        update_document_status(project_id, doc_id, "failed_extraction")
        return

    # -- Stage 2: chunk + embed into Weaviate -------------------------
    # Both remaining stages go through documents.services, which claims
    # the document with a conditional status update first.  That is what
    # keeps this worker from colliding with an email sync's
    # process_pending sweep, or with the Files tab endpoints, over a
    # document all three can see.  The in-flight set above only guards
    # this worker against itself.
    if status not in ("embedded", "classifying"):
        try:
            embed_and_mark(project_id, doc_id)
        except Exception:
            logger.exception("Embedding failed project_id=%s doc_id=%s next_status=failed_embedding", project_id, doc_id)
            # embed_and_mark has already reverted the status to
            # 'extracted'; overwrite that with the terminal failure the
            # Files tab knows how to display.
            update_document_status(project_id, doc_id, "failed_embedding")
            return

    # -- Stage 3: classify --------------------------------------------
    # classify_and_mark calls classify_document, which writes doc_type,
    # supplier and the 'classified' status itself.
    try:
        classify_and_mark(project_id, doc_id)
    except Exception:
        logger.exception("Classification failed project_id=%s doc_id=%s next_status=failed_classification", project_id, doc_id)
        update_document_status(project_id, doc_id, "failed_classification")
        return

    logger.info("Ingestion finished project_id=%s doc_id=%s elapsed_seconds=%.2f", project_id, doc_id, time.monotonic() - started)


def _wait_for_extraction(project_id, doc_id):
    """Poll DynamoDB until the extraction Lambda has done its work.

    Django cannot be notified by the Lambda — it is not reachable from
    AWS in local development — so polling the record is the way to
    observe extraction finishing.

    Returns the extracted document, or ``None`` on timeout or on a file
    type the Lambda cannot read.
    """
    from documents.dynamo import get_document

    deadline = time.monotonic() + EXTRACTION_TIMEOUT_SECONDS
    logger.debug("Waiting for extraction project_id=%s doc_id=%s timeout_seconds=%s", project_id, doc_id, EXTRACTION_TIMEOUT_SECONDS)

    while time.monotonic() < deadline:
        doc = get_document(project_id, doc_id)
        status = doc.get("status") if doc else None

        if status == "extracted":
            logger.info("Extraction ready project_id=%s doc_id=%s characters=%s", project_id, doc_id, len(doc.get("body") or ""))
            return doc

        if status == "pending_ocr":
            # The Lambda saw an extension it does not handle.  No amount
            # of waiting will change that.
            logger.warning("Unsupported file type project_id=%s doc_id=%s", project_id, doc_id)
            return None

        time.sleep(EXTRACTION_POLL_SECONDS)

    logger.error(
        "Extraction timed out timeout_seconds=%s doc_id=%s project_id=%s",
        EXTRACTION_TIMEOUT_SECONDS,
        doc_id,
        project_id,
    )
    return None
