"""Offline checks for the declarative catalog and accepted skill messages."""
import copy
import json

import pytest

from harness.agent.registry import REGISTRY
from harness.suggest.catalog import (CatalogError, assemble_message, capability_card, catalog_hash,
                                     combo_key, lint_catalog, load_catalog, retrieval_text)


@pytest.fixture
def item():
    return {"id": "test_capability", "name": "Test capability", "status": "available", "tools": ["fake_read"],
            "short_desc": "Help organize useful information for personal goals.",
            "ideas": ["Review existing information", "Prepare clear next steps", "Organize useful findings"],
            "prompt_if_selected": "Read existing information before writing. Ask for missing details and keep private data local."}


def write_catalog(path, items):
    for index, item in enumerate(items):
        (path / (str(index) + ".json")).write_text(json.dumps(item), encoding="utf-8")


def test_real_catalog_lints_with_real_registry():
    catalog = load_catalog()
    assert lint_catalog(catalog, REGISTRY) == []
    assert [c["id"] for c in catalog] == sorted([
        "calendar_manager", "notes_keeper", "web_researcher", "reminders_alarms", "messages_assistant",
        "scheduled_tasks", "email_trigger", "message_trigger", "photo_organizer", "collage_maker", "health_analyzer"])
    assert sum(c["status"] == "available" for c in catalog) == 5
    assert [c["id"] for c in catalog if c.get("always_include")] == ["scheduled_tasks"]
    for capability in catalog:
        assert set(capability) == {"id", "name", "status", "tools", "short_desc", "ideas", "prompt_if_selected", "always_include"}


def test_lint_accepts_fake_registry_and_optional_flag(item):
    assert lint_catalog([item], {"fake_read": {}}) == []
    assert any("unknown tool" in e for e in lint_catalog([item], {}))
    item.update(status="planned", tools=[], always_include=True)
    assert lint_catalog([item], {}) == []


@pytest.mark.parametrize("field,value,error", [
    ("id", "", "id must"), ("name", None, "name must"), ("status", "other", "status must"),
    ("tools", "fake_read", "tools must"), ("tools", [None], "tools must"),
    ("tools", ["missing"], "unknown tool"), ("tools", [], "available capability"),
    ("short_desc", "x" * 39, "short_desc must"), ("short_desc", "x" * 321, "short_desc must"),
    ("ideas", ["long enough idea"] * 2, "3-5"), ("ideas", ["long enough idea"] * 6, "3-5"),
    ("ideas", None, "3-5"), ("ideas", [None] * 3, "10-140"),
    ("ideas", ["x" * 9] * 3, "10-140"), ("ideas", ["x" * 141] * 3, "10-140"),
    ("prompt_if_selected", "x" * 59, "prompt_if_selected must"),
    ("prompt_if_selected", "x" * 901, "prompt_if_selected must"),
    ("always_include", 1, "always_include must"),
])
def test_lint_rejects_invalid_fields(item, field, value, error):
    item[field] = value
    assert any(error in e for e in lint_catalog([item], {"fake_read": {}}))


def test_lint_handles_invalid_objects_duplicates_and_planned_tools(item):
    assert lint_catalog(None) == ["catalog must be a list"]
    assert "capability must be an object" in lint_catalog([None])[0]
    assert any("duplicate" in e for e in lint_catalog([item, item], {"fake_read": {}}))
    item["status"] = "planned"
    assert any("planned capability" in e for e in lint_catalog([item], {"fake_read": {}}))


@pytest.mark.parametrize("field,minimum,maximum", [("short_desc", 40, 320), ("prompt_if_selected", 60, 900)])
def test_lint_length_boundaries(item, field, minimum, maximum):
    for length in (minimum, maximum):
        item[field] = "x" * length
        assert lint_catalog([item], {"fake_read": {}}) == []
    for count in (3, 5):
        for length in (10, 140):
            item["ideas"] = ["x" * length] * count
            assert lint_catalog([item], {"fake_read": {}}) == []


def test_load_sorts_by_id_and_preserves_utf8(tmp_path, item):
    item.update(id="zeta", tools=["notes_get"], name="Notes café")
    other = dict(item, id="alpha")
    write_catalog(tmp_path, [item, other])
    assert load_catalog(tmp_path) == [other, item]


def test_load_rejects_missing_empty_malformed_and_invalid_catalog(tmp_path, item):
    with pytest.raises(CatalogError, match="no capability JSON"):
        load_catalog(tmp_path / "missing")
    with pytest.raises(CatalogError, match="no capability JSON"):
        load_catalog(tmp_path)
    file = tmp_path / "0.json"
    file.write_text("{", encoding="utf-8")
    with pytest.raises(CatalogError, match="0.json"):
        load_catalog(tmp_path)
    file.write_bytes(b"\xff")
    with pytest.raises(CatalogError):
        load_catalog(tmp_path)
    write_catalog(tmp_path, [None])
    with pytest.raises(CatalogError, match="object"):
        load_catalog(tmp_path)
    item["tools"] = ["notes_get"]
    write_catalog(tmp_path, [item, item])
    with pytest.raises(CatalogError, match="duplicate"):
        load_catalog(tmp_path)


def test_hash_is_order_independent_and_tracks_content(item):
    other = dict(item, id="other")
    catalog = [item, other]
    original = copy.deepcopy(catalog)
    assert catalog_hash(catalog) == catalog_hash([dict(reversed(list(other.items()))), item])
    assert len(catalog_hash(catalog)) == 64
    other["prompt_if_selected"] += " Changed."
    assert catalog_hash(catalog) != catalog_hash(original)
    assert item == original[0]


def test_retrieval_text_and_card_contain_only_public_capability_fields(item):
    assert retrieval_text(item) == "\n".join([item["name"], item["short_desc"], *item["ideas"]])
    assert capability_card(item) == ("- test_capability [available now]: " + item["short_desc"]
                                     + " Ideas: " + "; ".join(item["ideas"]))
    item.update(status="planned", short_desc="First line\nsecond line")
    assert "[planned: hand off]" in capability_card(item)
    assert "\n" not in capability_card(item)
    assert item["prompt_if_selected"] not in retrieval_text(item)


def test_combo_key_is_sorted_unique():
    assert combo_key(["z", "a", "z"]) == "a+z"
    assert combo_key([]) == ""


def test_assembly_is_exact_deterministic_and_does_not_mutate(item):
    other = dict(item, id="another", name="Another skill")
    catalog = [item, other]
    original = copy.deepcopy(catalog)
    result = assemble_message(catalog, [item["id"], other["id"], item["id"]], "Keep café notes.")
    assert result == {
        "message": "[Skill: Another skill]\n" + other["prompt_if_selected"]
                   + "\n\n[Skill: Test capability]\n" + item["prompt_if_selected"] + "\n\nTask: Keep café notes.",
        "executable": True,
        "capabilities": [{field: c[field] for field in ("id", "name", "status")} for c in [other, item]]}
    assert catalog == original
    other.update(status="planned", tools=[])
    assert assemble_message(catalog, [other["id"], item["id"]], "Plan it.")["executable"] is False
    assert assemble_message(catalog, [other["id"]], "Plan it.")["executable"] is False
    with pytest.raises(CatalogError, match="unknown capability id missing"):
        assemble_message(catalog, ["missing"], "Do it.")
