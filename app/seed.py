import hashlib
import json
import os
from pathlib import Path

from app.db import get_conn
from app.domain_api import seed_namespace
from app.embeddings import embed_texts

KNOWLEDGE_PATH = Path(os.environ.get("KNOWLEDGE_PATH", "data/knowledge.jsonl"))


def split_text(text: str, chunk_size: int = 600, overlap: int = 100) -> list[tuple[int, int, str]]:
    if len(text) <= chunk_size:
        return [(0, len(text), text)]
    chunks = []
    start = 0
    step = max(1, chunk_size - overlap)
    while start < len(text):
        end = min(len(text), start + chunk_size)
        chunks.append((start, end, text[start:end]))
        if end == len(text):
            break
        start += step
    return chunks


def index_knowledge(knowledge_path: Path = KNOWLEDGE_PATH, chunk_size: int = 600, overlap: int = 100) -> dict:
    raw_lines = [line for line in knowledge_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    docs = [json.loads(line) for line in raw_lines]

    payload_for_hash = json.dumps(
        {"docs": docs, "chunk_size": chunk_size, "overlap": overlap},
        sort_keys=True,
        ensure_ascii=False,
    )
    index_version = "idx-" + hashlib.sha256(payload_for_hash.encode("utf-8")).hexdigest()[:12]

    rows_to_embed = []
    for doc in docs:
        pieces = split_text(doc["text"], chunk_size=chunk_size, overlap=overlap)
        for idx, (start_char, end_char, body) in enumerate(pieces):
            chunk_id = f"{doc['document_id']}:v{doc['version']}:{idx}"
            searchable = doc["status"] == "current"
            rows_to_embed.append(
                {
                    "chunk_id": chunk_id,
                    "index_version": index_version,
                    "document_id": doc["document_id"],
                    "version": doc["version"],
                    "title": doc["title"],
                    "body": body,
                    "start_char": start_char,
                    "end_char": end_char,
                    "scope": doc["scope"],
                    "tenant_id": doc["tenant_id"],
                    "source_kind": doc["source_kind"],
                    "status": doc["status"],
                    "searchable": searchable,
                }
            )

    texts = [f"{r['title']}. {r['body']}" for r in rows_to_embed]
    vectors = embed_texts(texts, kind="passage")

    with get_conn() as conn:
        with conn.cursor() as cur:
            # 1. Сохраняем исходные документы
            for doc in docs:
                cur.execute(
                    """
                    INSERT INTO documents
                        (document_id, version, title, body, scope, tenant_id, status, source_kind)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (document_id, version) DO UPDATE SET
                        title = EXCLUDED.title,
                        body = EXCLUDED.body,
                        scope = EXCLUDED.scope,
                        tenant_id = EXCLUDED.tenant_id,
                        status = EXCLUDED.status,
                        source_kind = EXCLUDED.source_kind
                    """,
                    (
                        doc["document_id"], doc["version"], doc["title"], doc["text"],
                        doc["scope"], doc["tenant_id"], doc["status"], doc["source_kind"],
                    ),
                )

            for r, vec in zip(rows_to_embed, vectors):
                cur.execute(
                    """
                    INSERT INTO chunks
                        (chunk_id, index_version, document_id, version, title, body,
                         start_char, end_char, scope, tenant_id, source_kind,
                         status, searchable, embedding)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (chunk_id, index_version) DO UPDATE SET
                        body = EXCLUDED.body,
                        status = EXCLUDED.status,
                        searchable = EXCLUDED.searchable,
                        embedding = EXCLUDED.embedding
                    """,
                    (
                        r["chunk_id"], r["index_version"], r["document_id"], r["version"],
                        r["title"], r["body"], r["start_char"], r["end_char"],
                        r["scope"], r["tenant_id"], r["source_kind"],
                        r["status"], r["searchable"], vec,
                    ),
                )

            cur.execute(
                """
                INSERT INTO meta (key, value) VALUES ('active_index_version', %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """,
                (index_version,),
            )

    searchable_count = sum(1 for r in rows_to_embed if r["searchable"])
    return {
        "index_version": index_version,
        "documents": len(docs),
        "chunks_total": len(rows_to_embed),
        "chunks_searchable": searchable_count,
    }


def main():
    dom_res = seed_namespace(namespace="default", reset=False)
    rag_res = index_knowledge()
    print("Domain seed:", json.dumps(dom_res, ensure_ascii=False))
    print("Knowledge index:", json.dumps(rag_res, ensure_ascii=False))


if __name__ == "__main__":
    main()