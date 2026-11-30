"""
Neon Postgres + pgvector vector store.

Replaces Qdrant local mode for Lambda / multi-instance deployments.
Vectors are 512-d L2-normalized CLIP embeddings; cosine distance via <=>.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg2
from psycopg2.extras import Json, RealDictCursor
from pgvector.psycopg2 import register_vector

from app.config import settings

VECTOR_SIZE = 512

_pool_lock = threading.Lock()
_connection = None


def _require_database_url() -> str:
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is required for Neon pgvector")
    return settings.database_url


@contextmanager
def get_connection() -> Iterator[Any]:
    """
    Yield a registered psycopg2 connection.

    Neon serverless can drop idle connections; reconnect on failure.
    """
    global _connection
    with _pool_lock:
        try:
            if _connection is None or _connection.closed:
                _connection = psycopg2.connect(_require_database_url())
                _connection.autocommit = True
                register_vector(_connection)
            else:
                # Probe connection
                with _connection.cursor() as cur:
                    cur.execute("SELECT 1")
        except Exception:
            try:
                if _connection and not _connection.closed:
                    _connection.close()
            except Exception:
                pass
            _connection = psycopg2.connect(_require_database_url())
            _connection.autocommit = True
            register_vector(_connection)

        conn = _connection

    try:
        yield conn
    except psycopg2.OperationalError:
        with _pool_lock:
            try:
                if _connection and not _connection.closed:
                    _connection.close()
            except Exception:
                pass
            _connection = None
        raise


def ensure_collection(collection_name: str | None = None):
    """
    Ensure the product_embeddings table and extension exist.

    collection_name is accepted for API compatibility with the old Qdrant layer.
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS product_embeddings (
                    product_id TEXT PRIMARY KEY,
                    embedding vector(%s) NOT NULL,
                    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                    image_url TEXT,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """,
                (VECTOR_SIZE,),
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS product_embeddings_embedding_hnsw_idx
                ON product_embeddings
                USING hnsw (embedding vector_cosine_ops)
                """
            )
    print("pgvector table ready: product_embeddings")


def upsert_embedding(
    product_id: str,
    embedding: list[float],
    metadata: dict,
    collection_name: str | None = None,
    image_url: str | None = None,
):
    """Insert or update a product embedding."""
    if len(embedding) != VECTOR_SIZE:
        raise ValueError(f"Expected {VECTOR_SIZE}-d embedding, got {len(embedding)}")

    meta = dict(metadata or {})
    meta.setdefault("product_id", product_id)
    stored_url = image_url or meta.get("image_url")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO product_embeddings (product_id, embedding, metadata, image_url, updated_at)
                VALUES (%s, %s, %s, %s, NOW())
                ON CONFLICT (product_id) DO UPDATE SET
                    embedding = EXCLUDED.embedding,
                    metadata = EXCLUDED.metadata,
                    image_url = COALESCE(EXCLUDED.image_url, product_embeddings.image_url),
                    updated_at = NOW()
                """,
                (str(product_id), embedding, Json(meta), stored_url),
            )


def upsert_embeddings_batch(items: list[dict]):
    """Insert or update a batch of product embeddings in a single round-trip."""
    if not items:
        return
    from psycopg2.extras import execute_values

    # Deduplicate within the batch by product_id (PostgreSQL ON CONFLICT cannot touch same row twice in one statement)
    deduped = {}
    for item in items:
        pid = str(item["product_id"])
        emb = item["embedding"]
        if len(emb) != VECTOR_SIZE:
            raise ValueError(f"Expected {VECTOR_SIZE}-d embedding, got {len(emb)}")
        meta = dict(item.get("metadata") or {})
        meta.setdefault("product_id", pid)
        stored_url = item.get("image_url") or meta.get("image_url")

        # Prefer main image if duplicate product_id appears in the same batch
        if pid in deduped and not meta.get("is_main", False):
            continue
        deduped[pid] = (pid, emb, Json(meta), stored_url)

    records = list(deduped.values())

    with get_connection() as conn:
        with conn.cursor() as cur:
            try:
                execute_values(
                    cur,
                    """
                    INSERT INTO product_embeddings (product_id, embedding, metadata, image_url, updated_at)
                    VALUES %s
                    ON CONFLICT (product_id) DO UPDATE SET
                        embedding = EXCLUDED.embedding,
                        metadata = EXCLUDED.metadata,
                        image_url = COALESCE(EXCLUDED.image_url, product_embeddings.image_url),
                        updated_at = NOW()
                    """,
                    records,
                    template="(%s, %s::vector, %s, %s, NOW())",
                )
            except Exception:
                conn.rollback()
                for rec in records:
                    cur.execute(
                        """
                        INSERT INTO product_embeddings (product_id, embedding, metadata, image_url, updated_at)
                        VALUES (%s, %s::vector, %s, %s, NOW())
                        ON CONFLICT (product_id) DO UPDATE SET
                            embedding = EXCLUDED.embedding,
                            metadata = EXCLUDED.metadata,
                            image_url = COALESCE(EXCLUDED.image_url, product_embeddings.image_url),
                            updated_at = NOW()
                        """,
                        rec,
                    )


def get_database_stats() -> dict:
    """Return live database embedding count, vector dimension, latest updated timestamp."""
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT 
                        COUNT(*) AS total_vectors,
                        MAX(updated_at) AS latest_updated_at,
                        MIN(updated_at) AS oldest_updated_at
                    FROM product_embeddings
                    """
                )
                row = cur.fetchone() or {}
                total = int(row.get("total_vectors") or 0)
                latest = row.get("latest_updated_at")
                oldest = row.get("oldest_updated_at")
                return {
                    "total_vectors": total,
                    "dimension": VECTOR_SIZE,
                    "latest_updated_at": latest.isoformat() if latest else None,
                    "oldest_updated_at": oldest.isoformat() if oldest else None,
                    "status": "connected",
                }
    except Exception as e:
        return {
            "total_vectors": 0,
            "dimension": VECTOR_SIZE,
            "latest_updated_at": None,
            "oldest_updated_at": None,
            "status": "error",
            "error": str(e),
        }


def search_similar(embedding: list[float], top_k: int = 10, product_ids: list[str] | None = None) -> list[dict]:
    """
    Cosine similarity search.

    pgvector <=> returns cosine distance; score = 1 - distance.
    """
    if len(embedding) != VECTOR_SIZE:
        raise ValueError(f"Expected {VECTOR_SIZE}-d embedding, got {len(embedding)}")

    threshold = settings.similarity_threshold
    if product_ids == []:
        return []

    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT
                    product_id,
                    metadata,
                    1 - (embedding <=> %s::vector) AS score
                FROM product_embeddings
                WHERE 1 - (embedding <=> %s::vector) >= %s
                  AND (%s::text[] IS NULL OR product_id = ANY(%s::text[]))
                ORDER BY embedding <=> %s::vector
                LIMIT %s
                """,
                (embedding, embedding, threshold, product_ids, product_ids, embedding, top_k),
            )
            rows = cur.fetchall()

    results = []
    for row in rows:
        metadata = row["metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        results.append(
            {
                "product_id": str(row["product_id"]),
                "score": float(row["score"]),
                "metadata": metadata or {},
            }
        )
    return results


def delete_embedding(product_id: str):
    """Remove a product embedding."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM product_embeddings WHERE product_id = %s",
                (str(product_id),),
            )


def get_collection_count(collection_name: str | None = None) -> int:
    """Return number of stored embeddings."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM product_embeddings")
            return int(cur.fetchone()[0])


def list_embeddings_for_reindex(limit: int = 10000) -> list[dict]:
    """Rows with image_url for reindex fan-out."""
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT product_id, image_url, metadata
                FROM product_embeddings
                WHERE image_url IS NOT NULL AND image_url <> ''
                ORDER BY updated_at DESC
                LIMIT %s
                """,
                (limit,),
            )
            rows = cur.fetchall()

    out = []
    for row in rows:
        metadata = row["metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        out.append(
            {
                "product_id": str(row["product_id"]),
                "image_url": row["image_url"],
                "metadata": metadata or {},
            }
        )
    return out


# --- Compatibility stubs (shadow reindex used file-local Qdrant) ---

SHADOW_COLLECTION = "product_embeddings_shadow"


def create_shadow_collection():
    """No-op for pgvector; reindex updates rows in place via SQS."""
    print("pgvector reindex uses in-place upserts (no shadow table)")


def swap_shadow_to_live():
    """No-op for pgvector."""
    print("pgvector reindex swap skipped (in-place)")


def drop_shadow_collection():
    """No-op for pgvector."""
    pass
