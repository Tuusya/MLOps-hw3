import os
from functools import lru_cache
from sentence_transformers import SentenceTransformer

EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "intfloat/multilingual-e5-small")


@lru_cache(maxsize=1)
def _get_model() -> SentenceTransformer:
    return SentenceTransformer(EMBEDDING_MODEL)


def embed_texts(texts: list[str], kind: str = "passage") -> list[list[float]]:
    prefix = "query: " if kind == "query" else "passage: "
    prefixed = [f"{prefix}{t}" for t in texts]
    vectors = _get_model().encode(prefixed, normalize_embeddings=True)
    return [v.tolist() for v in vectors]