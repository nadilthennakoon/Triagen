"""PullSense Server — Infrastructure: Pinecone vector database integration."""

from __future__ import annotations

import math
from hashlib import sha256
from typing import Any
from uuid import UUID

from server.config import Settings, get_settings
from server.infrastructure import get_logger
from server.infrastructure.observability import observe, tracing_active, update

logger = get_logger(__name__)

# Global Pinecone client cache
_pinecone_client: Any = None


def _trace_namespace(namespace: str) -> str:
    try:
        organization_id, repository_id = namespace.split("/", 1)
        return f"{UUID(organization_id)}/{UUID(repository_id)}"
    except ValueError:
        return sha256(namespace.encode()).hexdigest()


def get_pinecone_client(settings: Settings | None = None) -> Any | None:
    """Get or initialize the Pinecone client singleton."""
    global _pinecone_client
    if _pinecone_client is not None:
        return _pinecone_client

    settings = settings or get_settings()
    if not settings.pinecone_api_key:
        logger.debug("pinecone_api_key_not_configured")
        return None

    try:
        from pinecone import Pinecone

        _pinecone_client = Pinecone(api_key=settings.pinecone_api_key)
        logger.info("pinecone_client_initialized")
        return _pinecone_client
    except Exception as e:
        logger.warning("pinecone_init_failed", error=str(e))
        return None


class PineconeVectorStore:
    """Vector storage and similarity search wrapper for Pinecone."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.index_name = self.settings.pinecone_index_name
        self._client = get_pinecone_client(self.settings)

    @property
    def is_available(self) -> bool:
        """Check if Pinecone client is configured and available."""
        return self._client is not None

    def get_index(self, *, raise_on_error: bool = False) -> Any | None:
        """Get the Pinecone Index handle."""
        if self._client is None:
            return None
        try:
            return self._client.Index(self.index_name)
        except Exception as e:
            if raise_on_error:
                raise
            logger.warning("pinecone_get_index_failed", error_type=type(e).__name__)
            return None

    async def upsert_vectors(
        self,
        vectors: list[dict[str, Any]],
        namespace: str,
    ) -> int:
        """Upsert a list of vector records into a given namespace.

        vectors: list of dicts with keys: `id`, `values` (float vector), `metadata` (dict)
        """
        index = self.get_index()
        if not index:
            logger.debug("pinecone_upsert_skipped_no_index")
            return 0

        try:
            index.upsert(vectors=vectors, namespace=namespace)
            logger.info("pinecone_vectors_upserted", count=len(vectors), namespace=namespace)
            return len(vectors)
        except Exception as e:
            logger.error("pinecone_upsert_error", namespace=namespace, error=str(e))
            return 0

    async def query_similar(
        self,
        vector: list[float],
        namespace: str,
        top_k: int = 5,
        filter_metadata: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Query top-K most similar vectors within a namespace."""
        trace_input = None
        if tracing_active():
            trace_input = {
                "namespace": _trace_namespace(namespace),
                "top_k": top_k,
                "query_id": sha256(repr(vector).encode()).hexdigest(),
                "dimensions": len(vector),
                "filtered": bool(filter_metadata),
            }
        with observe("pinecone-similarity-search", "retriever", input=trace_input) as retrieval:
            try:
                index = self.get_index(raise_on_error=True)
                if not index:
                    update(retrieval, output={"status": "unavailable"})
                    return []

                query_kwargs: dict[str, Any] = {
                    "vector": vector,
                    "top_k": top_k,
                    "namespace": namespace,
                    "include_metadata": True,
                }
                if filter_metadata:
                    query_kwargs["filter"] = filter_metadata

                response = index.query(**query_kwargs)
                matches = [
                    {
                        "id": match.id,
                        "score": match.score,
                        "metadata": match.metadata,
                    }
                    for match in getattr(response, "matches", [])
                ]
            except Exception as error:
                error_type = type(error).__name__
                logger.warning("pinecone_query_failed", error_type=error_type)
                update(
                    retrieval, output={"status": "failed"}, level="ERROR", status_message=error_type
                )
                return []

            if retrieval is not None:
                trace_matches = []
                for match in matches[:20]:
                    metadata = match["metadata"]
                    chunk_index = (
                        metadata.get("chunk_index") if isinstance(metadata, dict) else None
                    )
                    similarity = match["score"]
                    trace_matches.append(
                        {
                            "chunk_id": sha256(str(match["id"]).encode()).hexdigest(),
                            "similarity": similarity
                            if isinstance(similarity, (int, float)) and math.isfinite(similarity)
                            else None,
                            "chunk_index": chunk_index if type(chunk_index) is int else None,
                        }
                    )
                update(
                    retrieval,
                    output={
                        "status": "success",
                        "match_count": len(matches),
                        "matches": trace_matches,
                    },
                )
            return matches

    async def delete_namespace(self, namespace: str) -> bool:
        """Delete all vectors in a namespace."""
        index = self.get_index()
        if not index:
            return False

        try:
            index.delete(delete_all=True, namespace=namespace)
            logger.info("pinecone_namespace_deleted", namespace=namespace)
            return True
        except Exception as e:
            logger.warning("pinecone_delete_namespace_failed", namespace=namespace, error=str(e))
            return False
