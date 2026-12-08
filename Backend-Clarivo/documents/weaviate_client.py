"""
Weaviate Cloud client and collection management.

Provides a thin wrapper around the ``weaviate-client`` v4 library,
configured via Django settings (``WEAVIATE_URL``, ``WEAVIATE_API_KEY``).
The connection is created on demand and re-used within each caller's
context-manager block.
"""

import logging

import weaviate
from django.conf import settings
from weaviate.classes.config import Configure, DataType, Property
from weaviate.classes.data import DataObject
from weaviate.classes.init import Auth

from documents.diagnostics import trace_error, trace_event, trace_function, trace_stage

# Collection name — single source of truth so every module agrees.
COLLECTION_NAME = "DocumentChunk"


@trace_function("weaviate.connect")
def get_weaviate_client() -> weaviate.WeaviateClient:
    """Return a *connected* ``WeaviateClient`` for Weaviate Cloud.

    The caller **must** close the client when finished, either by
    calling ``client.close()`` or (preferred) by using the client as a
    context manager::

        client = get_weaviate_client()
        try:
            ...
        finally:
            client.close()

    Returns
    -------
    weaviate.WeaviateClient
        An already-connected client instance.
    """
    trace_event("weaviate.connect", "CONFIG", endpoint=settings.WEAVIATE_URL, api_key_configured=bool(settings.WEAVIATE_API_KEY))
    client = weaviate.connect_to_weaviate_cloud(
        cluster_url=settings.WEAVIATE_URL,
        auth_credentials=Auth.api_key(settings.WEAVIATE_API_KEY),
    )
    return client


@trace_function("weaviate.ensure_collection")
def ensure_collection_exists(client: weaviate.WeaviateClient) -> None:
    """Create the ``DocumentChunk`` collection if it does not yet exist.

    The collection is configured for **self-provided vectors**
    (``Configure.Vectorizer.none()``) because we compute embeddings
    ourselves with fastembed.

    Properties
    ----------
    project_id : TEXT
        The Django project PK (stored as text).
    doc_id : TEXT
        The UUID of the parent document in DynamoDB.
    chunk_text : TEXT
        The text content of this chunk.
    chunk_index : INT
        Zero-based position of this chunk within its parent document.
    """
    with trace_stage("weaviate.collection_exists", collection=COLLECTION_NAME):
        exists = client.collections.exists(COLLECTION_NAME)
    trace_event("weaviate.collection_exists", "RESULT", exists=exists)
    if exists:
        return

    trace_event("weaviate.collection_create", "START", collection=COLLECTION_NAME)
    client.collections.create(
        name=COLLECTION_NAME,
        properties=[
            Property(name="project_id", data_type=DataType.TEXT),
            Property(name="doc_id", data_type=DataType.TEXT),
            Property(name="chunk_text", data_type=DataType.TEXT),
            Property(name="chunk_index", data_type=DataType.INT),
        ],
    )
    trace_event("weaviate.collection_create", "OK", level=logging.INFO, collection=COLLECTION_NAME)


@trace_function("embedding.embed_document")
def embed_document(project_id: str, doc_id: str, body_text: str) -> int:
    """Chunk, embed, and index a document into Weaviate.

    1. Splits *body_text* into overlapping chunks via ``chunk_text``.
    2. Computes a 384-dim embedding for each chunk via ``embed_text``.
    3. Batch-inserts all chunks into the ``DocumentChunk`` collection
       with their self-provided vectors.

    Parameters
    ----------
    project_id : str
        The Django project PK (as a string).
    doc_id : str
        The UUID of the document in DynamoDB.
    body_text : str
        The full extracted text of the document.

    Returns
    -------
    int
        The number of chunks successfully inserted.
    """
    with trace_stage("embedding.import_model"):
        from documents.embeddings import chunk_text, embed_text

    chunks = chunk_text(body_text)

    data_objects = []
    for idx, chunk in enumerate(chunks):
        vector = embed_text(chunk)
        data_objects.append(
            DataObject(
                properties={
                    "project_id": str(project_id),
                    "doc_id": doc_id,
                    "chunk_text": chunk,
                    "chunk_index": idx,
                },
                vector=vector,
            )
        )

    client = get_weaviate_client()
    try:
        ensure_collection_exists(client)
        with trace_stage("weaviate.collection_get", collection=COLLECTION_NAME):
            collection = client.collections.get(COLLECTION_NAME)
        with trace_stage("weaviate.insert_many", objects=len(data_objects)):
            result = collection.data.insert_many(data_objects)
            # Observe partial batch failures too; preserve the existing return
            # and status behaviour even when Weaviate reports per-object errors.
            try:
                errors = getattr(result, "errors", {}) or {}
                trace_event(
                    "weaviate.insert_many", "RESULT",
                    level=logging.ERROR if errors else logging.DEBUG,
                    has_errors=getattr(result, "has_errors", None),
                    error_count=len(errors),
                    uuid_count=len(getattr(result, "uuids", {}) or {}),
                )
                # Keep even a large rejected batch from flooding the terminal.
                for position, (index, error) in enumerate(errors.items()):
                    if position >= 5:
                        break
                    trace_event("weaviate.insert_many", "OBJECT_ERROR", level=logging.ERROR, chunk_index=index, message=getattr(error, "message", "No message supplied"))
            except Exception as error:
                trace_error("weaviate.batch_diagnostics_only", error)
    finally:
        with trace_stage("weaviate.close"):
            client.close()

    return len(data_objects)



def delete_project_chunks(project_id: str) -> int:
    """Delete every indexed chunk belonging to a project.

    Weaviate caps how many objects a single ``delete_many`` will
    remove (``QUERY_MAXIMUM_RESULTS`` server-side), so this loops
    until nothing matches the filter any more rather than assuming one
    call clears a large project.

    Parameters
    ----------
    project_id : str
        The Django project PK (as a string).

    Returns
    -------
    int
        The number of chunks deleted.  Zero if the collection does not
        exist yet, which is the normal state for a project whose
        documents never reached the embedding stage.
    """
    from weaviate.classes.query import Filter

    client = get_weaviate_client()
    try:
        if not client.collections.exists(COLLECTION_NAME):
            return 0

        collection = client.collections.get(COLLECTION_NAME)
        where = Filter.by_property("project_id").equal(str(project_id))

        deleted = 0
        # Bounded so a delete that stops making progress cannot spin
        # forever against the cluster.
        for _ in range(100):
            result = collection.data.delete_many(where=where)
            deleted += result.successful
            if result.matches == 0 or result.successful == 0:
                break

        return deleted
    finally:
        client.close()
