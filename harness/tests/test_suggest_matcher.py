"""Offline catalog and matcher contracts: no Ollama, network, or real models."""
import copy
import hashlib
import json
import math
import re

import pytest

from harness.agent.registry import REGISTRY
from harness.clock import phone_clock
from harness.suggest.catalog import CatalogError, capability_for_tool, catalog_hash, lint_catalog, load_catalog
from harness.suggest.embed import cosine, make_embed_fn
from harness.suggest.matcher import DEFAULTS, CapabilityMatcher, VectorIndex


class BagOfWords:
    def __init__(self):
        self.calls = []

    def __call__(self, texts, kind):
        self.calls.append((list(texts), kind))
        vectors = []
        for text in texts:
            vector = [0.0] * 256
            for token in re.findall(r"\w+", text.lower()):
                slot = int.from_bytes(hashlib.sha256(token.encode()).digest()[:2], "big") % len(vector)
                vector[slot] += 1.0
            vectors.append(vector)
        return vectors


class Scores:
    """Unit vectors with exact, controllable cosine to the fixed query [1, 0]."""
    def __init__(self, **scores):
        self.scores = scores
        self.calls = []

    def __call__(self, texts, kind):
        self.calls.append((list(texts), kind))
        if kind == "query":
            return [[1.0, 0.0] for _ in texts]
        return [[self.scores[text.split()[0]], math.sqrt(1 - self.scores[text.split()[0]] ** 2)] for text in texts]


def capabilities(*ids):
    items = {item["id"]: copy.deepcopy(item) for item in load_catalog()}
    result = []
    for capability_id in ids:
        item = items[capability_id]
        item["examples"] = [capability_id + " example " + str(i) for i in range(5)]
        item["cues"] = []
        result.append(item)
    return result


def keys(result):
    return [suggestion["key"] for suggestion in result["suggestions"]]


def test_catalog_loads_and_maps_registry_tools():
    catalog = load_catalog()
    assert {item["id"] for item in catalog} == {
        "notes", "calendar", "messages", "alarm", "reminders", "collage",
        "photo_organizer", "health_analyzer", "cron", "email_trigger", "message_trigger", "web_search",
    }
    assert len(catalog) == 12
    for item in catalog:
        assert 5 <= len(item["examples"]) <= 10
    for tool in REGISTRY:
        expected = "reminders" if tool.startswith("reminder_") else "web_search" if tool == "web_search" else tool.split("_")[0]
        assert capability_for_tool(tool, catalog) == expected
    assert capability_for_tool("calendar_get_events") == "calendar"
    assert capability_for_tool("calendarish_get") is None
    assert capability_for_tool("notes_get", []) is None
    assert {item["id"] for item in catalog if item["role"] == "connector"} == {"cron", "email_trigger", "message_trigger"}


@pytest.mark.parametrize("field,value", [
    ("id", "BAD-ID"), ("name", ""), ("kind", "other"), ("role", "other"),
    ("examples", ["Too few."]), ("cues", ["Uppercase"]), ("read_type", 1),
    ("cooldown_messages", True), ("tool_prefixes", []),
    ("title_template", "{unknown}"), ("reason_template", "{name.attr}"),
])
def test_catalog_validation_names_the_file(tmp_path, field, value):
    item = capabilities("calendar")[0]
    item[field] = value
    (tmp_path / "planted.json").write_text(json.dumps(item), encoding="utf-8")
    with pytest.raises(CatalogError, match="planted.json"):
        load_catalog(tmp_path)


def test_catalog_bad_json_duplicate_and_missing_directory(tmp_path):
    file = tmp_path / "broken.json"
    file.write_text("{broken", encoding="utf-8")
    with pytest.raises(CatalogError, match="broken.json"):
        load_catalog(tmp_path)
    item = capabilities("calendar")[0]
    file.write_text(json.dumps(item), encoding="utf-8")
    (tmp_path / "duplicate.json").write_text(json.dumps(item), encoding="utf-8")
    with pytest.raises(CatalogError, match="duplicate.json.*duplicate"):
        load_catalog(tmp_path)
    with pytest.raises(CatalogError, match="no capability JSON"):
        load_catalog(tmp_path / "missing")


def test_hash_changes_when_file_changes(tmp_path):
    item = capabilities("calendar")[0]
    file = tmp_path / "calendar.json"
    file.write_text(json.dumps(item), encoding="utf-8")
    before = catalog_hash(load_catalog(tmp_path))
    item["description"] += " Changed content."
    file.write_text(json.dumps(item), encoding="utf-8")
    assert catalog_hash(load_catalog(tmp_path)) != before
    catalog = load_catalog()
    assert catalog_hash(catalog) == catalog_hash(list(reversed(catalog)))


def test_longest_tool_prefix_wins():
    catalog = capabilities("calendar", "notes")
    catalog[1]["tool_prefixes"] = ["calendar_special_"]
    assert capability_for_tool("calendar_special_get", catalog) == "notes"


def test_lint_reports_planted_collision_within_kind():
    catalog = capabilities("calendar", "notes", "cron")
    catalog[0]["examples"] = ["Calendar appointments meeting event today " + str(i) for i in range(5)]
    catalog[1]["examples"] = ["Notes shopping grocery list ideas " + str(i) for i in range(5)]
    catalog[2]["examples"] = list(catalog[0]["examples"])
    embed = BagOfWords()
    assert lint_catalog(catalog, embed) == []  # Identical text of a different kind is allowed.
    catalog[1]["examples"][0] = catalog[0]["examples"][0]
    problems = lint_catalog(catalog, embed)
    assert any("calendar" in problem and "notes" in problem and "collides" in problem for problem in problems)
    assert {kind for _, kind in embed.calls} == {"document", "query"}


def test_nearest_examples_top_k_and_threshold():
    assert DEFAULTS["nearest_examples"] == 15
    assert len(VectorIndex([str(i) for i in range(20)], [[1.0, 0.0]] * 20).nearest([1.0, 0.0], 15)) == 15
    catalog = capabilities("calendar", "notes", "messages", "alarm", "reminders")
    matcher = CapabilityMatcher(Scores(calendar=.9, notes=.8, messages=.7, alarm=.6, reminders=.4), catalog,
                                config={"nearest_examples": 100, "top_k": 3})
    result = matcher.match("Could any of these help")
    assert [hit["id"] for hit in result["ranked"]] == ["calendar", "notes", "messages"]
    assert keys(result) == ["calendar"]  # ranked lists every match; only the best is ever suggested
    assert result["top_primary"] == "calendar"
    matcher.config["min_sim"] = .95
    result = matcher.match("Could any of these help")
    assert result["ranked"] == [] and result["suggestions"] == []
    assert result["top_primary"] is None and not result["is_read"]


def test_margin_abstains_on_ambiguous_alternatives_and_is_configurable():
    matcher = CapabilityMatcher(Scores(calendar=.8, notes=.79), capabilities("calendar", "notes"))
    result = matcher.match("Could any of these help")
    assert len(result["ranked"]) == 2
    assert result["suggestions"] == []
    matcher.config["margin"] = .005
    assert keys(matcher.match("Could any of these help")) == ["calendar"]


def test_cue_bonus_is_bounded_and_uses_phrase_boundaries():
    catalog = capabilities("calendar")
    catalog[0]["cues"] = ["calendar", "my schedule", "today"]
    matcher = CapabilityMatcher(Scores(calendar=.48), catalog)
    assert matcher.match("calendars")['ranked'] == []
    result = matcher.match("calendar and my schedule today")
    assert result["ranked"][0]["score"] == pytest.approx(.58)
    assert result["ranked"][0]["cue_hits"] == ["calendar", "my schedule", "today"]
    assert keys(result) == ["calendar"]


@pytest.mark.parametrize("message", [
    "add this event to my calendar", "Please add this event to my calendar",
    "Can you add this event to my calendar?", "Could you please create a calendar event?",
    "Delete the calendar event", "I need you to cancel the calendar event",
])
def test_direct_use_suppresses_calendar(message):
    matcher = CapabilityMatcher(Scores(calendar=.95), capabilities("calendar"))
    result = matcher.match(message)
    assert result["direct_use"] == ["calendar"]
    assert result["suggestions"] == []
    assert result["top_primary"] == "calendar" and not result["is_read"]


def test_direct_use_uses_explicit_cues_even_below_threshold():
    matcher = CapabilityMatcher(Scores(calendar=.1), capabilities("calendar"))
    assert matcher.match("add this event to my calendar")["direct_use"] == ["calendar"]


class Gates:
    def __init__(self, usage=None, blocked=()):
        self.usage = usage or {}
        self.blocked = set(blocked)
        self.checked = []

    def familiarity(self, capability_id):
        return self.usage.get(capability_id, 0.0)

    def allowed(self, key):
        self.checked.append(key)
        return key not in self.blocked


def test_familiarity_discount_and_show_threshold():
    matcher = CapabilityMatcher(Scores(calendar=.8), capabilities("calendar"))
    assert keys(matcher.match("Something comes next", gates=Gates({"calendar": .2}))) == ["calendar"]
    result = matcher.match("Something comes next", gates=Gates({"calendar": .2}))
    assert result["suggestions"][0]["confidence"] == pytest.approx(.64)
    assert result["ranked"][0]["score"] == pytest.approx(.8)
    for familiarity in (.5, 1.0, 2.0):
        result = matcher.match("Something comes next", gates=Gates({"calendar": familiarity}))
        assert result["suggestions"] == [] and result["is_read"]


@pytest.mark.parametrize("reason", ["mute", "cooldown"])
def test_allowed_filters_muted_or_cooling_down_keys(reason):
    gates = Gates(blocked=["calendar"])
    matcher = CapabilityMatcher(Scores(calendar=.8), capabilities("calendar"))
    assert matcher.match("Something comes next", gates=gates)["suggestions"] == []
    assert gates.checked == ["calendar"]


def test_partial_gates_are_optional():
    matcher = CapabilityMatcher(Scores(calendar=.8), capabilities("calendar"))
    assert keys(matcher.match("Something comes next", gates=object())) == ["calendar"]
    class FamiliarityOnly:
        def familiarity(self, capability_id):
            return 1.0
    assert matcher.match("Something comes next", gates=FamiliarityOnly())["suggestions"] == []
    class AllowedOnly:
        def allowed(self, key):
            return False
    assert matcher.match("Something comes next", gates=AllowedOnly())["suggestions"] == []


def test_calendar_cron_recipe_with_real_catalog_and_bag_of_words(monkeypatch):
    embed = BagOfWords()
    matcher = CapabilityMatcher(embed)
    monkeypatch.setattr(phone_clock, "iso", lambda: "2030-01-02T03:04:05+05:30")
    result = matcher.match("check my schedule every day")
    assert keys(result) == ["calendar+cron"]
    assert result["is_read"] and result["top_primary"] == "calendar"
    suggestion = result["suggestions"][0]
    assert set(suggestion) == {"id", "key", "capabilities", "title", "reason", "confidence", "source", "turn_id", "created_at"}
    assert suggestion["capabilities"] == ["calendar", "cron"]
    assert suggestion["source"] == "match"
    assert suggestion["created_at"] == "2030-01-02T03:04:05+05:30"
    assert len(suggestion["id"]) == len(suggestion["turn_id"]) == 32
    assert "Calendar" in suggestion["title"] and "Cron" in suggestion["reason"]
    gates = Gates(blocked=["calendar+cron"])
    assert matcher.match("check my schedule every day", gates=gates)["suggestions"] == []
    assert gates.checked == ["calendar+cron"]


def test_cron_alone_never_emitted_and_direct_use_cannot_reappear_in_recipe():
    matcher = CapabilityMatcher(Scores(cron=.9), capabilities("cron"))
    result = matcher.match("Run a check every day")
    assert result["ranked"] and result["suggestions"] == []
    assert result["top_primary"] is None and not result["is_read"]
    matcher = CapabilityMatcher(Scores(cron=.9, calendar=.95), capabilities("cron", "calendar"))
    result = matcher.match("add this event to my calendar every day")
    assert result["direct_use"] == ["calendar"] and result["suggestions"] == []


@pytest.mark.parametrize("connector,matched,generic", [
    ("email_trigger", "Watch for an email from Priya", "Watch incoming email"),
    ("message_trigger", "Watch for a message about delivery", "Watch incoming messages"),
])
def test_standalone_triggers_require_sender_or_topic(connector, matched, generic):
    matcher = CapabilityMatcher(Scores(**{connector: .9}), capabilities(connector))
    assert keys(matcher.match(matched)) == [connector]
    assert matcher.match(generic)["suggestions"] == []


@pytest.mark.parametrize("message,expected", [
    ("What is on my calendar?", True), ("Check my schedule every day", True),
    ("What did Priya send about my appointments?", True),
    ("Schedule a meeting", False), ("Save these appointments", False),
])
def test_is_read(message, expected):
    matcher = CapabilityMatcher(Scores(calendar=.9), capabilities("calendar"))
    assert matcher.match(message)["is_read"] is expected


def test_non_read_capability_cannot_be_a_read():
    matcher = CapabilityMatcher(Scores(collage=.9), capabilities("collage"))
    assert not matcher.match("A collage of these photos would look nice")["is_read"]


def test_disk_cache_reuses_index_and_invalidates_on_catalog_change(tmp_path):
    cache = tmp_path / "nested" / "embeddings.json"
    catalog = capabilities("calendar")
    first_embed = BagOfWords()
    first = CapabilityMatcher(first_embed, catalog, cache)
    first.build_index()
    first.build_index()
    assert len(first_embed.calls) == 1 and first_embed.calls[0][1] == "document"
    second_embed = BagOfWords()
    second = CapabilityMatcher(second_embed, catalog, cache)
    second.build_index()
    assert second_embed.calls == []
    vector = second.embed_query("calendar example 1")
    second.match("calendar example 1", vector=vector, now="2030-01-01T00:00:00+00:00")
    assert [kind for _, kind in second_embed.calls] == ["query"]
    catalog[0]["examples"][0] = "A newly edited example"
    second.build_index()
    assert [kind for _, kind in second_embed.calls] == ["query", "document"]
    assert json.loads(cache.read_text())["catalog_hash"] == catalog_hash(catalog)
    cache.write_text("{corrupt", encoding="utf-8")
    third_embed = BagOfWords()
    CapabilityMatcher(third_embed, catalog, cache).build_index()
    assert len(third_embed.calls) == 1


def test_invalid_cached_vectors_rebuild_and_failed_embeddings_raise(tmp_path):
    catalog = capabilities("calendar")
    cache = tmp_path / "index.json"
    cache.write_text(json.dumps({"version": 1, "catalog_hash": catalog_hash(catalog), "vectors": [[0]]}), encoding="utf-8")
    embed = BagOfWords()
    CapabilityMatcher(embed, catalog, cache).build_index()
    assert len(embed.calls) == 1
    with pytest.raises(ValueError, match="Invalid document"):
        CapabilityMatcher(lambda texts, kind: [], catalog).build_index()


def test_disk_cache_survives_catalog_reordering(tmp_path):
    catalog = capabilities("notes", "calendar")
    cache = tmp_path / "index.json"
    first = CapabilityMatcher(Scores(calendar=.9, notes=.2), catalog, cache)
    first.build_index()
    embed = Scores(calendar=.9, notes=.2)
    second = CapabilityMatcher(embed, list(reversed(catalog)), cache)
    assert keys(second.match("Something comes next")) == ["calendar"]
    assert [kind for _, kind in embed.calls] == ["query"]


def test_empty_catalog():
    embed = BagOfWords()
    result = CapabilityMatcher(embed, []).match("Hello")
    assert result["ranked"] == [] and result["suggestions"] == []


def test_cosine():
    assert cosine([1, 0], [1, 0]) == pytest.approx(1)
    assert cosine([1, 0], [0, 1]) == pytest.approx(0)
    assert cosine([0, 0], [1, 0]) == 0
    with pytest.raises(ValueError, match="dimensions"):
        cosine([1], [1, 0])


def test_ollama_adapter_prefixes_and_live_settings_without_network(monkeypatch):
    calls = []
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {"embeddings": [[1.0, 0.0], [0.0, 1.0]]}
    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return Response()
    monkeypatch.setattr("harness.suggest.embed.httpx.post", fake_post)
    settings = {"endpoint": "http://offline.invalid/"}
    embed = make_embed_fn(lambda: settings)
    assert embed(["one", "two"], "query") == [[1, 0], [0, 1]]
    assert calls[-1][0] == "http://offline.invalid/api/embed"
    assert calls[-1][1]["json"] == {"model": "nomic-embed-text", "input": ["search_query: one", "search_query: two"]}
    settings.update(endpoint="http://changed.invalid", embedding_model="test-model")
    embed(["one", "two"], "document")
    assert calls[-1][1]["json"] == {"model": "test-model", "input": ["search_document: one", "search_document: two"]}
    assert embed([], "query") == []
    with pytest.raises(ValueError, match="kind"):
        embed(["one"], "invalid")
    with pytest.raises(ValueError, match="incomplete"):
        embed(["one"], "query")
    def failed_post(*args, **kwargs):
        raise RuntimeError("offline failure")
    monkeypatch.setattr("harness.suggest.embed.httpx.post", failed_post)
    with pytest.raises(RuntimeError, match="offline failure"):
        embed(["one"], "query")


def test_explicit_schedule_wording_is_not_dropped_for_a_weak_semantic_score():
    """A cron cue is evidence on its own, even when the sentence looks nothing like a cron example."""
    matcher = CapabilityMatcher(Scores(calendar=.9, cron=.1), capabilities("calendar", "cron"))
    result = matcher.match("Show my calendar every morning")
    assert [s["key"] for s in result["suggestions"]] == ["calendar+cron"]
    assert [s["key"] for s in matcher.match("My calendar please")["suggestions"]] == ["calendar"]


def test_a_question_about_the_users_own_data_is_direct_use_not_a_suggestion():
    matcher = CapabilityMatcher(Scores(calendar=.9), capabilities("calendar"))
    asked = matcher.match("What is on my calendar today?")
    assert asked["direct_use"] == ["calendar"] and asked["suggestions"] == []
    # a plain statement is not an invocation: it may still be suggested
    assert [s["key"] for s in matcher.match("I have lots of appointments lately")["suggestions"]] == ["calendar"]
    # but the question still counts as a read for repeat detection
    assert asked["is_read"] is True


def test_web_search_is_only_an_automation_partner_never_a_standalone_chip():
    """The user already has web search; it is only worth mentioning paired with cron."""
    matcher = CapabilityMatcher(Scores(web_search=.9, cron=.1), capabilities("web_search", "cron"))
    assert matcher.match("Tesla stock keeps moving a lot")["suggestions"] == []
    paired = matcher.match("I check the Tesla stock price every morning")["suggestions"]
    assert [s["key"] for s in paired] == ["cron+web_search"]
    assert paired[0]["title"] == "Automate your daily lookup" and "Web search" in paired[0]["reason"]


def test_pair_wording_falls_back_to_the_connector_templates():
    from harness.suggest.catalog import combo_texts
    cron = capabilities("cron")[0]
    calendar = dict(capabilities("calendar")[0])
    assert combo_texts(calendar, cron)[0] == "Calendar on a schedule"
    calendar["pair_title_template"] = "Custom {primary}"
    assert combo_texts(calendar, cron)[0] == "Custom Calendar"


def test_a_lower_ranked_capability_never_replaces_a_top_match_that_cannot_appear_alone():
    matcher = CapabilityMatcher(Scores(web_search=.9, calendar=.6), capabilities("web_search", "calendar"))
    assert matcher.match("Tesla stock keeps moving a lot")["suggestions"] == []
