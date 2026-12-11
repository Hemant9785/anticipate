"""Small Ollama embedding adapter, independent of the memory/vector database."""
import math

import httpx
from harness.debug import recorder as debug


def cosine(a, b):
    """Cosine similarity; zero vectors have no similarity."""
    if len(a) != len(b):
        raise ValueError("Embedding dimensions differ")
    denominator = math.sqrt(sum(x * x for x in a) * sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / denominator if denominator else 0.0


def make_embed_fn(get_settings):
    def embed(texts, kind):
        if kind not in {"query", "document"}:
            raise ValueError("Embedding kind must be query or document")
        if not texts:
            return []
        settings = get_settings()
        with debug.embedding(settings.get("embedding_model", "nomic-embed-text"), texts, kind):
            response = httpx.post(
                settings["endpoint"].rstrip("/") + "/api/embed",
                json={"model": settings.get("embedding_model", "nomic-embed-text"),
                      "input": ["search_" + kind + ": " + text for text in texts]},
                timeout=60,
            )
            response.raise_for_status()
            vectors = response.json()["embeddings"]
            if len(vectors) != len(texts) or any(not v for v in vectors):
                raise ValueError("Ollama returned incomplete embeddings")
            return vectors

    return embed
