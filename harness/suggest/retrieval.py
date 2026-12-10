"""Cached catalog embeddings, ranked without user-text heuristics."""
import json
import math
from pathlib import Path
from threading import RLock

from .catalog import catalog_hash, retrieval_text
from .embed import cosine


def valid_vectors(vectors, count):
    return (isinstance(vectors, list) and len(vectors) == count
            and all(isinstance(v, list) and v and all(type(x) in {int, float}
                and math.isfinite(x) for x in v) and any(v) for v in vectors)
            and len({len(v) for v in vectors}) <= 1)


class CapabilityIndex:
    def __init__(self, embed_fn, catalog, cache_path, model_name):
        self.embed_fn, self.catalog = embed_fn, sorted(catalog, key=lambda c: c["id"])
        self.cache_path = Path(cache_path) if cache_path else None
        self.model_name = model_name
        self.key = {"catalog_hash": catalog_hash(catalog), "model_name": model_name}
        self.vectors = None
        self._lock = RLock()

    def build_index(self):
        with self._lock:
            if self.vectors is not None:
                return
            try:
                cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if cache.get("key") == self.key and valid_vectors(cache.get("vectors"), len(self.catalog)):
                    self.vectors = cache["vectors"]
                    return
            except (OSError, ValueError, AttributeError, TypeError):
                pass
            vectors = self.embed_fn([retrieval_text(c) for c in self.catalog], "document")
            if not valid_vectors(vectors, len(self.catalog)):
                raise ValueError("Invalid catalog embeddings")
            self.vectors = vectors
            if self.cache_path:
                try:
                    self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                    self.cache_path.write_text(json.dumps({"key": self.key, "vectors": vectors}), encoding="utf-8")
                except OSError:
                    pass

    def top(self, query_text, k, tools_used=()):
        self.build_index()
        vectors = self.embed_fn([query_text], "query")
        if not valid_vectors(vectors, 1):
            raise ValueError("Invalid query embedding")
        ranked = sorted(zip(self.catalog, self.vectors), key=lambda pair: cosine(vectors[0], pair[1]), reverse=True)
        selected = [c for c, _ in ranked[:k]]
        return selected + [c for c in self.catalog if c not in selected and
                           (c.get("always_include", False) or set(c["tools"]).intersection(tools_used))]
