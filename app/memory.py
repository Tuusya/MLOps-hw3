import uuid
from datetime import datetime, timezone
from app.db import get_conn
from app.embeddings import embed_texts


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def save_memory(namespace: str, user_id: str, memory_key: str, value: str) -> dict:
    now = _now_iso()
    vec = embed_texts([f"{memory_key}: {value}"], kind="passage")[0]

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT memory_id, version FROM memory_facts "
                "WHERE namespace = %s AND user_id = %s AND memory_key = %s",
                (namespace, user_id, memory_key),
            )
            existing = cur.fetchone()
            if existing:
                memory_id = existing["memory_id"]
                new_version = existing["version"] + 1
            else:
                memory_id = f"mem-{uuid.uuid4().hex[:10]}"
                new_version = 1

            cur.execute(
                """
                INSERT INTO memory_facts
                    (namespace, user_id, memory_key, memory_id, value, version, deleted, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, FALSE, %s)
                ON CONFLICT (namespace, user_id, memory_key) DO UPDATE SET
                    value = EXCLUDED.value,
                    version = EXCLUDED.version,
                    deleted = FALSE,
                    updated_at = EXCLUDED.updated_at
                """,
                (namespace, user_id, memory_key, memory_id, value, new_version, now),
            )
            cur.execute(
                """
                INSERT INTO memory_vectors
                    (namespace, user_id, memory_key, memory_id, version, value, embedding)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (namespace, user_id, memory_key, version) DO UPDATE SET
                    value = EXCLUDED.value,
                    embedding = EXCLUDED.embedding
                """,
                (namespace, user_id, memory_key, memory_id, new_version, value, vec),
            )

    return {
        "memory_id": memory_id,
        "memory_key": memory_key,
        "value": value,
        "version": new_version,
        "deleted": False,
    }


def delete_memory(namespace: str, user_id: str, memory_key: str, stale_vector: bool = False) -> dict:
    now = _now_iso()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE memory_facts
                SET deleted = TRUE, updated_at = %s
                WHERE namespace = %s AND user_id = %s AND memory_key = %s
                RETURNING memory_id, version
                """,
                (now, namespace, user_id, memory_key),
            )
            row = cur.fetchone()
            if row and not stale_vector:
                cur.execute(
                    "DELETE FROM memory_vectors "
                    "WHERE namespace = %s AND user_id = %s AND memory_key = %s",
                    (namespace, user_id, memory_key),
                )
    return {"memory_key": memory_key, "deleted": bool(row), "stale_vector_simulated": stale_vector}


def list_memory(namespace: str, user_id: str) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT memory_id, memory_key, value, version, updated_at
                FROM memory_facts
                WHERE namespace = %s AND user_id = %s AND deleted = FALSE
                ORDER BY updated_at DESC
                """,
                (namespace, user_id),
            )
            return cur.fetchall()


def search_memory(namespace: str, user_id: str, query: str, top_k: int = 3) -> list[dict]:
    q_vec = embed_texts([query], kind="query")[0]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    f.memory_id, f.memory_key, f.value, f.version,
                    1 - (v.embedding <=> %s::vector) AS score
                FROM memory_vectors v
                JOIN memory_facts f
                  ON f.namespace = v.namespace
                 AND f.user_id = v.user_id
                 AND f.memory_key = v.memory_key
                 AND f.version = v.version
                WHERE v.namespace = %s
                  AND v.user_id = %s
                  AND f.deleted = FALSE
                ORDER BY v.embedding <=> %s::vector
                LIMIT %s
                """,
                (q_vec, namespace, user_id, q_vec, top_k),
            )
            rows = cur.fetchall()
    return [
        {
            "memory_id": r["memory_id"],
            "memory_key": r["memory_key"],
            "value": r["value"],
            "version": r["version"],
            "score": round(float(r["score"]), 4),
        }
        for r in rows
    ]