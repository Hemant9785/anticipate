"""Chroma rejects "ids" inside include=[...]; the fake collections in other tests accept it and hid this once."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_no_ids_inside_chroma_include():
    bad = []
    for base in ("harness", "memory"):
        for path in (ROOT / base).rglob("*.py"):
            if "tests" in path.parts:
                continue
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"include\s*=\s*\[[^\]]*['\"]ids['\"]", line):
                    bad.append(f"{path.relative_to(ROOT)}:{n}")
    assert not bad, "Chroma include must not contain 'ids': " + ", ".join(bad)


def test_real_chroma_get_without_ids_in_include(tmp_path):
    import chromadb
    from chromadb.utils.embedding_functions import EmbeddingFunction

    class Dummy(EmbeddingFunction):
        def __init__(self): pass
        def __call__(self, input): return [[0.1, 0.2, 0.3] for _ in input]

    c = chromadb.PersistentClient(path=str(tmp_path)).get_or_create_collection("contract", embedding_function=Dummy())
    c.add(ids=["a"], documents=["x"], metadatas=[{"k": "v"}])
    assert c.get(where={"k": "v"}, include=["documents", "metadatas"])["ids"] == ["a"]
