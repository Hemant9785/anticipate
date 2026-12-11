"""Batch 1 regressions. All extraction responses are offline fakes."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from core.config import AgentModelConfig, StorageConfig
from core.models import PROFILE_LIST_FIELDS, MemoryUpdateRequest, UpdateType, UserProfile
from core.prompts import Prompts
from harness.agent.pipeline import AgentPipeline
from memory.memory_update_agent import MemoryUpdateAgent
from memory.profile_store import ProfileStore


@pytest.fixture
def store(tmp_path):
    return ProfileStore("reader", StorageConfig(data_dir=tmp_path))


def change(op, value=None, confidence="confirmed", source="User statement"):
    result = {"op": op, "confidence": confidence, "source": source}
    if op != "clear":
        result["value"] = value
    return result


@pytest.mark.parametrize("field", PROFILE_LIST_FIELDS)
@pytest.mark.parametrize("first,duplicate,distinct", [
    ("  Daily   violin practice.  ", "DAILY violin PRACTICE!", "Monthly violin practice"),
    ("Coastal bird photography", "COASTAL bird PHOTOGRAPHY.", "Mountain bird photography"),
    ("Concise technical replies", "CONCISE technical replies", "Detailed technical replies"),
    ("Caf\u00e9 visits", "Cafe\u0301 VISITS!", "Cafe reviews"),
])
def test_structural_duplicates_keep_first_canonical_and_qualifiers(store, field, first, duplicate, distinct):
    store.update({field: [first, duplicate, distinct]})
    items = getattr(store.get(), field)
    assert len(items) == 2
    assert items[0] == " ".join(first.split()).rstrip(".")
    assert items[1] == distinct
    reloaded = ProfileStore(store.user_id, store.storage_config)
    reloaded.update({field: [duplicate]})
    assert getattr(reloaded.get(), field) == items


def test_synonyms_and_internal_punctuation_are_not_guessed_by_code(store):
    values = ["short replies", "concise answers", "C++", "C#", "C", "tea tea tasting", "tea tasting"]
    store.update({"interests": values})
    assert store.get_interests() == values
    # The extractor can consolidate semantic equivalents explicitly.
    store.update({"interests": change("replace", ["concise answers"] + values[2:])})
    assert store.get_interests() == ["concise answers"] + values[2:]


@pytest.mark.parametrize("first,second", [
    ("teach English to Spanish speakers", "teach Spanish to English speakers"),
    ("dogs chase cats", "cats chase dogs"),
    ("coach students to teach teachers", "coach teachers to teach students"),
])
@pytest.mark.parametrize("field", PROFILE_LIST_FIELDS)
def test_word_order_stays_distinct_on_update_load_and_remove(store, field, first, second):
    store.update({field: [first, second]})
    assert getattr(store.get(), field) == [first, second]
    # Exercise raw legacy loading too: it must not collapse reordered entries.
    store.file_path.write_text(json.dumps({field: [first, second]}), encoding="utf-8")
    loaded = ProfileStore(store.user_id, store.storage_config)
    assert getattr(loaded.get(), field) == [first, second]
    loaded.update({field: change("remove", [first])})
    assert getattr(loaded.get(), field) == [second]


def test_old_duplicates_are_canonicalized_without_rewriting_on_load(store):
    old = {"user_id": "reader", "goals": ["Finish thesis.", "FINISH thesis", "Start a bakery"]}
    store.file_path.write_text(json.dumps(old), encoding="utf-8")
    loaded = ProfileStore(store.user_id, store.storage_config)
    assert loaded.get_goals() == ["Finish thesis", "Start a bakery"]
    assert json.loads(store.file_path.read_text(encoding="utf-8")) == old


def test_operations_retract_replace_and_clear_without_affecting_other_fields(store):
    store.update({"location": "Porto", "goals": ["Publish a novel", "Learn pottery"], "interests": ["Astronomy"]})
    store.update({"goals": change("remove", ["PUBLISH a novel!"])})
    assert store.get_goals() == ["Learn pottery"]
    store.update({"location": change("remove", "Oslo"), "goals": change("remove", ["Study botany"])})
    assert store.get().location == "Porto" and store.get_goals() == ["Learn pottery"]
    store.update({"goals": change("replace", ["Learn ceramics"]), "location": change("replace", "Oslo")})
    store.update({"goals": change("clear"), "location": change("clear")})
    profile = ProfileStore(store.user_id, store.storage_config).get()
    assert profile.goals == [] and profile.location == ""
    assert profile.interests == ["Astronomy"]
    assert "goals" not in profile.profile_evidence and "location" not in profile.profile_evidence


def test_legacy_append_single_strings_empty_and_replace_empty_values(store):
    store.update({"role": "Archivist", "interests": "Bookbinding", "goals": ["Catalog manuscripts"]})
    store.update({"role": None, "interests": [], "goals": "", "location": ""})
    assert store.get().role == "Archivist"
    assert store.get_interests() == ["Bookbinding"]
    assert store.get_goals() == ["Catalog manuscripts"]
    store.update({"role": {"op": "replace", "value": ""}, "goals": {"op": "replace", "value": []}})
    assert store.get().role == "" and store.get_goals() == []
    assert store.get_interests() == ["Bookbinding"]


def test_operation_lists_apply_in_order_and_skip_invalid_siblings(store):
    store.update({"interests": ["Microscopy"], "goals": ["Learn cello"], "location": "Lyon"})
    store.update({"interests": [change("append", "Stargazing"), change("remove", "Microscopy"),
                                {"op": "erase"}, change("append", "Woodworking")],
                  "goals": [change("clear"), change("append", "Run a marathon")],
                  "location": [change("replace", "Turin"), change("remove", "Lyon")]})
    loaded = ProfileStore(store.user_id, store.storage_config).get()
    assert loaded.interests == ["Stargazing", "Woodworking"]
    assert loaded.goals == ["Run a marathon"] and loaded.location == "Turin"
    before = copy.deepcopy(loaded.to_dict())
    store.update({"interests": [{"op": "replace", "value": [None]}, {"op": "erase"}]})
    assert store.get().to_dict() == before


@pytest.mark.parametrize("initial", ["legacy", "confirmed"])
def test_inferred_scalar_cannot_overwrite_or_clear_confirmed_location(store, initial):
    store.update({"location": "Nairobi" if initial == "legacy" else change("replace", "Nairobi", source="I live in Nairobi")})
    for op, value in [("replace", "Helsinki"), ("remove", "Nairobi"), ("clear", None)]:
        store.update({"location": change(op, value, "inferred", "Show me Helsinki museums")})
        assert store.get().location == "Nairobi"
    store.update({"location": change("replace", "Helsinki", source="I moved to Helsinki")})
    assert store.get().location == "Helsinki"
    assert store.get().profile_evidence["location"][0]["source"] == "I moved to Helsinki"


def test_uncertainty_and_evidence_survive_reload_confirmation_and_removal(store):
    store.update({"traits": change("append", ["Prefers structured study"], "inferred", "Outlines help me study")})
    loaded = ProfileStore(store.user_id, store.storage_config)
    assert "inferred" in loaded.format_for_prompt()
    assert loaded.format_for_prompt().count("Prefers structured study") == 1
    assert "Outlines help me study" not in loaded.format_for_prompt()
    loaded.update({"traits": change("append", ["Prefers structured study"], source="I prefer structured study")})
    assert "(inferred)" not in loaded.format_for_prompt()
    loaded.update({"traits": change("append", ["Prefers structured study"], "inferred", "Another hint")})
    assert loaded.get().profile_evidence["traits"][0]["confidence"] == "confirmed"
    loaded.update({"traits": change("remove", ["Prefers structured study"])})
    assert loaded.get().traits == [] and "traits" not in loaded.get().profile_evidence


def test_inferred_consolidation_can_replace_inferred_entries_but_preserves_confirmed(store):
    store.update({"traits": ["Patient"]})
    store.update({"traits": change("append", ["Methodical", "Works systematically"], "inferred", "I follow a checklist")})
    store.update({"traits": change("replace", ["Patient", "Methodical"], "inferred", "I follow a checklist")})
    assert store.get().traits == ["Patient", "Methodical"]
    assert [r["value"] for r in store.get().profile_evidence["traits"]] == ["Methodical"]
    # Neither removing nor relabelling a confirmed entry is allowed by inference.
    store.update({"traits": change("replace", ["Methodical"], "inferred", "I follow a checklist")})
    assert store.get().traits == ["Patient", "Methodical"]
    store.update({"location": change("replace", "Tallinn", "inferred", "Local opening hours suit me")})
    assert store.get().profile_evidence["location"][0]["confidence"] == "inferred"
    store.update({"location": change("replace", "Riga", "inferred", "Updated uncertain evidence")})
    assert store.get().location == "Riga"


@pytest.mark.parametrize("bad", [
    {"interests": [{"topic": "Horticulture"}]}, {"goals": [7]},
    {"traits": True}, {"communication_style": {"text": "brief"}}, {"age": 31},
    {"location": ["Lisbon"]}, {"unknown": "anything"}, {"goals": {"op": "erase"}},
    {"interests": {"op": "append", "value": [None]}},
    {"goals": {"op": "clear", "value": ["wrong"]}},
    {"role": {"op": "append", "value": "Editor"}},
    {"goals": {"op": "replace", "value": [""], "confidence": "confirmed", "source": "said so"}},
    {"location": {"op": "replace", "value": "Dublin", "confidence": 0.2, "source": "said so"}},
    {"location": {"op": "replace", "value": "Dublin", "confidence": "confirmed", "source": ""}},
    {"location": {"op": "replace", "value": "Dublin", "source": "missing confidence"}},
    {"profile_evidence": [None, None, None]},
    {"legacy_invalid_fields": {"goals": ["not user data"]}},
    {"updated_at": "not a profile field"},
])
def test_invalid_fields_are_skipped_while_valid_fields_apply(store, bad):
    store.update({"role": "Librarian", "interests": ["Swimming"], "goals": ["Learn weaving"]})
    before = copy.deepcopy(store.get().to_dict())
    disk = store.file_path.read_bytes()
    store.update(bad)
    assert store.get().to_dict() == before
    assert store.file_path.read_bytes() == disk
    store.update({"research_history": ["Museum archives"], **bad})
    persisted = json.loads(store.file_path.read_text(encoding="utf-8"))
    assert persisted.pop("research_history") == ["Museum archives"]
    persisted.pop("updated_at")
    before.pop("research_history")
    before.pop("updated_at")
    assert persisted == before


@pytest.mark.parametrize("op", [None, "append", "replace", "remove"])
def test_bad_list_entries_do_not_discard_valid_siblings(store, op):
    store.update({"goals": ["Learn weaving"], "location": "Quito"})
    values = [None, "Train for a race", 7, {"text": "bad"}, "", "  ", "!!!"]
    store.update({"goals": values if op is None else change(op, values), "traits": True})
    expected = ["Learn weaving"] if op == "remove" else (["Train for a race"] if op == "replace" else ["Learn weaving", "Train for a race"])
    reloaded = ProfileStore(store.user_id, store.storage_config).get()
    assert reloaded.goals == expected
    assert reloaded.location == "Quito" and reloaded.traits == []


@pytest.mark.parametrize("bad", [[], "not an object", None, 42])
def test_invalid_envelope_rejected_without_creating_profile(store, bad):
    with pytest.raises(ValueError):
        store.update(bad)
    assert not store.file_path.exists()


def test_legacy_malformed_fields_load_and_survive_in_preserved_data(store):
    old = {"user_id": "reader", "interests": ["Beekeeping", {"topic": "Sailing"}, None, 9],
           "goals": None, "traits": {"old": "shape"}, "communication_style": "Brief", "location": {"city": "Lima"}}
    store.file_path.write_text(json.dumps(old), encoding="utf-8")
    loaded = ProfileStore(store.user_id, store.storage_config)
    assert loaded.get_interests() == ["Beekeeping"]
    assert "Beekeeping" in loaded.format_for_prompt() and "Brief" in loaded.format_for_prompt()
    assert loaded.file_path.read_text(encoding="utf-8") == json.dumps(old)
    loaded.update({"goals": ["Build a greenhouse"]})
    persisted = json.loads(loaded.file_path.read_text(encoding="utf-8"))
    for name in ("interests", "goals", "traits", "communication_style", "location"):
        assert persisted["legacy_invalid_fields"][name] == old[name]
    reloaded = ProfileStore(store.user_id, store.storage_config)
    assert reloaded.get_interests() == ["Beekeeping"] and reloaded.get_goals() == ["Build a greenhouse"]
    assert reloaded.get().legacy_invalid_fields == persisted["legacy_invalid_fields"]


def test_save_rejects_bad_entries_and_preserves_existing_profile(store):
    store.update({"goals": ["Learn weaving"]})
    before = store.file_path.read_bytes()
    with pytest.raises(ValueError):
        store.save(UserProfile("reader", interests=[{"bad": "entry"}]))
    assert store.file_path.read_bytes() == before
    assert store.get_goals() == ["Learn weaving"]


class ExtractionMemory:
    current_topic = "General"

    def __init__(self, store):
        self.store = store
        self.writes = []
        self.facts = []

    def get_user_profile(self):
        return self.store.get()

    def get_topic_running_summary(self, topic):
        return "Earlier discussion of telescope equipment."

    def submit_update(self, request):
        self.writes.append(request)
        self.store.update(request.data)

    def add_facts(self, facts, source_topic):
        self.facts.extend(facts)


@pytest.mark.parametrize("query,answer,updates", [
    ("What is the incubation period for duck eggs?", "You should start a hatchery", {}),
    ("Give me the tide forecast for Bergen", "You live in Bergen", {}),
    ("I practice cello every week", "Keep practicing", {"interests": change("append", ["Weekly cello practice"], source="I practice cello every week")}),
    ("I no longer want to run a marathon", "Understood", {"goals": change("remove", ["Run a marathon"], source="I no longer want to run a marathon")}),
])
def test_incremental_prompt_has_cross_topic_profile_and_only_changes_are_applied(store, query, answer, updates):
    store.update({"location": "Valencia", "goals": ["Run a marathon"], "interests": ["Weekly cello practice"]})
    memory = ExtractionMemory(store)
    prompts = []

    class Fake:
        def chat_json(self, messages):
            prompts.append(messages[-1]["content"])
            return {"profile_updates": updates, "extracted_facts": [], "updated_summary": "Updated."}

    pipe = AgentPipeline.__new__(AgentPipeline)
    pipe.llm, pipe.memory = Fake(), memory
    before = copy.deepcopy(store.get().to_dict())
    result = pipe._write_memory(query, answer, {"facts": []}, [], {"new_topic": "Different topic"})
    assert result["extraction"]["profile_updates"] == updates
    prompt = prompts[0]
    context = json.loads(prompt.split("Current profile (inferred values marked):\n")[1].split("\n\nHistorical summary:")[0])
    assert context["location"] == "Valencia" and context["interests"] == ["Weekly cello practice"]
    assert "only actual changes" in prompt and "omit semantic duplicates" in prompt
    assert "A question or request is not evidence about the user" in prompt
    assert "inferred never overrides confirmed" in prompt
    assert "confidence" in prompt and "supporting user quote" in prompt
    assert store.get().location == "Valencia"
    if not updates:
        assert not memory.writes and store.get().to_dict() == before
    elif "goals" in updates:
        assert store.get_goals() == []
    else:
        assert store.get_interests() == ["Weekly cello practice"]


def test_full_extraction_contract_and_original_callers_remain_usable(store):
    from server.handlers.chat_handler import ChatHandler

    class Fake:
        def chat_json(self, messages, **kwargs):
            prompt = messages[-1]["content"]
            if "Current profile (inferred values marked):" in prompt:
                assert '"location": "Seoul"' in prompt
                assert "A question or request is not evidence about the user" in prompt
                updates = {"role": change("replace", "Translator", source="I work as a translator")}
                return {"profile_updates": updates} if "Latest interaction:" in prompt else updates
            return {"topic_summary": "Language work"}

    store.update({"location": "Seoul"})
    memory = ExtractionMemory(store)
    memory.user_id = store.user_id
    memory.get_current_messages_formatted = lambda: "User: I work as a translator"
    memory.current_messages = [SimpleNamespace(role="user", content="I work as a translator")]
    memory.append_interaction_to_topic = lambda **kwargs: None
    handler = ChatHandler.__new__(ChatHandler)
    handler.memory, handler.deps = memory, SimpleNamespace(_llm=Fake())
    asyncio.run(handler._incremental_extract_and_save("I work as a translator", "Noted"))
    assert store.get().role == "Translator" and memory.writes
    # Full extraction has a direct field-map result; incremental wraps it.
    result = asyncio.run(handler._extract_conversation_info())
    assert result["profile_updates"]["role"]["value"] == "Translator"
    assert '"op"' in Prompts.PROFILE_EXTRACTION.format(current_profile="{}", conversation="User: Explain glaciers")


@pytest.mark.parametrize("caller", ["harness", "server", "server_full"])
def test_extraction_callers_only_show_user_fields_with_inline_uncertainty(store, caller):
    from server.handlers.chat_handler import ChatHandler

    store.update({"role": "Chemist", "location": change("replace", "Utrecht", "inferred", "Private supporting quote"),
                  "traits": change("append", ["Methodical"], "inferred", "Private checklist quote")})
    store.get().legacy_invalid_fields = {"goals": {"bad": "private legacy data"}}
    memory = ExtractionMemory(store)
    memory.user_id = store.user_id
    memory.get_current_messages_formatted = lambda: "User: I work in a lab"
    memory.current_messages = []
    memory.append_interaction_to_topic = lambda **kwargs: None
    prompts = []

    class Fake:
        def chat_json(self, messages, **kwargs):
            prompts.append(messages[-1]["content"])
            return {}

    if caller == "harness":
        pipe = AgentPipeline.__new__(AgentPipeline)
        pipe.llm, pipe.memory = Fake(), memory
        pipe._write_memory("I work in a lab", "Noted", {"facts": []}, [], {})
    else:
        handler = ChatHandler.__new__(ChatHandler)
        handler.memory, handler.deps = memory, SimpleNamespace(_llm=Fake())
        if caller == "server_full":
            asyncio.run(handler._extract_conversation_info())
        else:
            asyncio.run(handler._incremental_extract_and_save("I work in a lab", "Noted"))
    prompt = next(p for p in prompts if "Current profile (inferred values marked):" in p)
    context = json.JSONDecoder().raw_decode(prompt.split("Current profile (inferred values marked):\n")[1])[0]
    assert set(context) == {"role", "age", "location", *PROFILE_LIST_FIELDS}
    assert context["role"] == "Chemist" and context["location"] == "Utrecht (inferred)"
    assert context["traits"] == ["Methodical (inferred)"]
    assert "Private" not in prompt and "private legacy data" not in prompt


@pytest.mark.parametrize("field", ["role", "age", "location", *PROFILE_LIST_FIELDS])
def test_prompt_prints_each_inferred_value_once_without_quoted_evidence(store, field):
    value = "Range 30 to 40" if field == "age" else "Profile value"
    is_list = field in PROFILE_LIST_FIELDS
    store.update({field: change("append" if is_list else "replace", [value] if is_list else value,
                                "inferred", "Quote that should stay in storage")})
    profile = ProfileStore(store.user_id, store.storage_config).get()
    text = profile.to_prompt_text()
    assert text.count(value) == 1 and text.count("(inferred)") == 1
    assert "Quote that should stay in storage" not in text
    assert profile.profile_evidence[field][0]["source"] == "Quote that should stay in storage"


@pytest.mark.parametrize("caller", ["harness", "server"])
@pytest.mark.parametrize("mode", ["mixed", "envelope", "raises", "rejected"])
def test_bad_or_rejected_profile_does_not_discard_extracted_facts(store, caller, mode):
    from server.handlers.chat_handler import ChatHandler

    store.update({"goals": ["Learn weaving"]})
    memory = ExtractionMemory(store)
    memory.user_id = store.user_id
    interactions = []
    memory.append_interaction_to_topic = lambda **kwargs: interactions.append(kwargs)
    facts = [{"entity": "Sister", "entity_type": "person", "attributes": {"occupation": "Pilot"}, "relationship": "sister"}]
    updates = {"profile_evidence": [None, None, None], "goals": [None, "Maintain an orchard"], "age": {"op": "invalid"}}
    if mode == "envelope":
        updates = ["not a field map"]
    if mode == "raises":
        def reject(request):
            raise ValueError("Profile update rejected")
        memory.submit_update = reject
    elif mode == "rejected":
        memory.submit_update = lambda request: SimpleNamespace(success=False)
    extracted = {"profile_updates": updates, "extracted_facts": facts, "updated_summary": "Family aviation work"}

    class Fake:
        def chat_json(self, messages, **kwargs):
            return extracted

    if caller == "harness":
        pipe = AgentPipeline.__new__(AgentPipeline)
        pipe.llm, pipe.memory = Fake(), memory
        result = pipe._write_memory("My sister is a pilot", "Noted", {"facts": []}, [], {})
        assert result["extraction"] == extracted
        if mode in {"envelope", "raises"}:
            assert any(error.startswith("profile:") for error in result["errors"])
    else:
        handler = ChatHandler.__new__(ChatHandler)
        handler.memory, handler.deps = memory, SimpleNamespace(_llm=Fake())
        asyncio.run(handler._incremental_extract_and_save("My sister is a pilot", "Noted"))
        assert interactions[-1]["running_summary"] == "Family aviation work"
    expected = [{**fact, "metadata": {"data_class": "private", "source": "user_conversation"}} for fact in facts] if caller == "harness" else facts
    assert memory.facts == expected
    reloaded = ProfileStore(store.user_id, store.storage_config).get()
    assert reloaded.goals == (["Learn weaving", "Maintain an orchard"] if mode == "mixed" else ["Learn weaving"])
    assert reloaded.profile_evidence == {} and reloaded.age == ""


def test_update_agent_skips_bad_entries_and_supports_operations(store):
    agent = MemoryUpdateAgent(None, None, store, None, AgentModelConfig(model="fake"))
    def apply(data):
        return agent.process(MemoryUpdateRequest(update_type=UpdateType.UPDATE_PROFILE, source="test", user_id="reader", data=data))
    assert apply({"interests": ["Robotics"]}).success
    assert apply({"interests": [{"bad": "entry"}, "Astronomy"], "unknown": [None]}).success
    assert store.get_interests() == ["Robotics", "Astronomy"]
    assert not apply(["invalid envelope"]).success
    assert apply({"interests": change("clear")}).success
    assert store.get_interests() == []
