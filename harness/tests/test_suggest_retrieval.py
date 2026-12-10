import pytest

from harness.suggest.retrieval import CapabilityIndex
from harness.tests.suggest_fakes import CATALOG, Embeddings


def test_cache_key_model_catalog_and_always_include(tmp_path):
    cache = tmp_path / "index.json"
    embed = Embeddings()
    first = CapabilityIndex(embed, CATALOG, cache, "one")
    assert [c["id"] for c in first.top("anything", 1)] == ["a", "b"]
    loaded = CapabilityIndex(embed, list(reversed(CATALOG)), cache, "one")
    loaded.build_index()
    assert sum(kind == "document" for _, kind in embed.calls) == 1
    CapabilityIndex(embed, CATALOG, cache, "two").build_index()
    changed = [{**c, "name": c["name"] + "!"} for c in CATALOG]
    CapabilityIndex(embed, changed, cache, "two").build_index()
    assert sum(kind == "document" for _, kind in embed.calls) == 3


@pytest.mark.parametrize("vector", [[], [0, 0], [float("nan"), 1], ["bad", 1]])
def test_bad_vectors_rejected(tmp_path, vector):
    index = CapabilityIndex(lambda texts, kind: [vector for _ in texts], CATALOG, None, "fake")
    with pytest.raises(ValueError):
        index.top("anything", 1)


def test_corrupt_cache_rebuilt(tmp_path):
    cache = tmp_path / "index.json"
    cache.write_text("broken", encoding="utf-8")
    assert CapabilityIndex(Embeddings(), CATALOG, cache, "fake").top("anything", 2) == CATALOG
