"""Batch 3: real JSON/Chroma storage, offline embeddings and context budgets."""
import asyncio
import json
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.config import Config, StorageConfig
from core.models import Conversation, Message, UserFact, UserProfile
from harness.agent.pipeline import AgentPipeline
from memory import json_storage
from memory.context import render_context, retrieve_context
from memory.fact_store import FactStore
from memory.memory_system import MemorySystem
from memory.profile_store import ProfileStore
from memory.vector_store import VectorStore


def _write_pair(root, number):
    cfg = StorageConfig(data_dir=Path(root))
    ProfileStore("reader", cfg).update({"interests": [f"Archive {number}"]})
    FactStore("reader", cfg).add_fact(UserFact(f"Instrument {number}", "other", {"pitch": str(number)}))


def test_separate_instances_and_processes_do_not_lose_updates(tmp_path):
    cfg = StorageConfig(data_dir=tmp_path)
    stale_profile, stale_facts = ProfileStore("reader", cfg), FactStore("reader", cfg)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda n: _write_pair(str(tmp_path), n), range(18)))
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(3) as pool:
        pool.starmap(_write_pair, [(str(tmp_path), n) for n in range(18, 24)])
    stale_profile.update({"goals": ["Translate a novel"]})
    stale_facts.add_fact(UserFact("Greenhouse", "place", {"crop": "orchids"}))
    assert set(stale_profile.get_interests()) == {f"Archive {n}" for n in range(24)}
    assert len(stale_facts.get_all_facts()) == 25
    assert stale_profile.get_goals() == ["Translate a novel"]
    stale_facts.remove_fact("Greenhouse")
    assert FactStore("reader", cfg).get_fact("Greenhouse") is None
    assert len(stale_facts.get_all_facts()) == 24


def test_concurrent_attributes_of_one_entity_survive_and_replace_is_atomic(tmp_path, monkeypatch):
    cfg = StorageConfig(data_dir=tmp_path)
    store = FactStore("reader", cfg)
    store.add_fact(UserFact("Community observatory", "place", {"location": "Hill Road"}))
    def add(number):
        FactStore("reader", cfg).add_fact(UserFact("Community observatory", "place", {f"instrument {number}": f"Shelf {number}"}))
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(add, range(18)))
    assert len(store.get_fact("Community observatory").attributes) == 19
    before = store.file_path.read_bytes()
    replace = json_storage.os.replace
    checked = []
    def inspect_then_replace(source, destination):
        assert Path(destination).read_bytes() == before
        pending = json.loads(Path(source).read_text(encoding="utf-8"))
        assert pending["facts"]["community observatory"]["attributes"]["access"] == "ramp"
        checked.append(True)
        return replace(source, destination)
    monkeypatch.setattr(json_storage.os, "replace", inspect_then_replace)
    store.add_fact(UserFact("Community observatory", "place", {"access": "ramp"}))
    assert checked == [True]


@pytest.mark.parametrize("kind", ["profile", "facts"])
@pytest.mark.parametrize("failure", ["serialize", "replace", "fsync"])
def test_failed_write_keeps_old_utf8_json_and_cleans_temp(tmp_path, monkeypatch, kind, failure):
    cfg = StorageConfig(data_dir=tmp_path)
    if kind == "profile":
        store = ProfileStore("reader", cfg)
        store.update({"interests": ["Caf\u00e9 architecture", "\u5efa\u7b51"]})
        mutate = lambda: store.update({"goals": ["Learn weaving"]})
    else:
        store = FactStore("reader", cfg)
        store.add_fact(UserFact("\u00c9cole", "organization", {"course": "\u97f3\u697d"}))
        mutate = lambda: store.add_fact(UserFact("Library", "place", {"hours": "evenings"}))
    before = store.file_path.read_bytes()
    def fail(*args, **kwargs):
        raise OSError("simulated interruption")
    with monkeypatch.context() as patch:
        target, attribute = (json_storage.json, "dump") if failure == "serialize" else (json_storage.os, failure)
        patch.setattr(target, attribute, fail)
        with pytest.raises(OSError, match="interruption"):
            mutate()
    assert store.file_path.read_bytes() == before
    json.loads(before.decode("utf-8"))
    assert not list(store.file_path.parent.glob("*.tmp"))
    # The next transaction reloads the committed snapshot, not the failed cache.
    if kind == "profile":
        assert store.get_goals() == []
        assert store.get_interests() == ["Caf\u00e9 architecture", "\u5efa\u7b51"]
    else:
        assert store.get_fact("Library") is None
        assert store.get_fact("\u00c9cole").attributes == {"course": "\u97f3\u697d"}


@pytest.mark.parametrize("store_type", [ProfileStore, FactStore])
def test_unreadable_file_is_never_overwritten(tmp_path, store_type):
    store = store_type("reader", StorageConfig(data_dir=tmp_path))
    store.file_path.write_bytes(b'{"partial":')
    with pytest.raises(ValueError, match="unreadable"):
        store.clear()
    assert store.file_path.read_bytes() == b'{"partial":'


@pytest.mark.skipif(json_storage.os.name != "nt", reason="Windows sharing violations")
def test_transient_windows_file_handle_does_not_lose_committed_data(tmp_path, monkeypatch):
    store = ProfileStore("reader", StorageConfig(data_dir=tmp_path))
    store.update({"interests": ["Birdwatching"]})
    replace = json_storage.os.replace
    calls = []
    def temporarily_busy(source, destination):
        calls.append(True)
        if len(calls) == 1:
            error = PermissionError("temporary sharing conflict")
            error.winerror = 32
            raise error
        return replace(source, destination)
    monkeypatch.setattr(json_storage.os, "replace", temporarily_busy)
    store.update({"goals": ["Record migrations"]})
    assert len(calls) == 2
    assert store.get_interests() == ["Birdwatching"] and store.get_goals() == ["Record migrations"]


@pytest.mark.parametrize("first,second,kind", [
    ("Mina", "Mina Patel", "person"),
    ("Cedar Lab", "Cedar Lab Annex", "organization"),
    ("Winter recital", "Winter recital rehearsal", "event"),
    ("teach adults", "adults teach", "event"),
    ("Sam (choir)", "Sam (rowing)", "person"),
])
def test_partial_or_reordered_names_do_not_merge_or_overwrite_dates(tmp_path, first, second, kind):
    memory = MemorySystem.__new__(MemorySystem)
    memory._fact_store = FactStore("reader", StorageConfig(data_dir=tmp_path))
    memory.add_facts([{"entity": first, "entity_type": kind, "relationship": "colleague", "attributes": {"date": "2027-02-03"}},
                      {"entity": second, "entity_type": kind, "relationship": "colleague", "attributes": {"date": "2027-04-09"}}])
    assert len(memory.get_all_facts()) == 2
    assert memory.fact_store.get_fact(first).attributes["date"] == "2027-02-03"
    assert memory.fact_store.get_fact(second).attributes["date"] == "2027-04-09"
    text = memory.format_facts_for_prompt()
    assert first in text and second in text
    assert "2027-02-03" in text and "2027-04-09" in text
    # Exact identity still supports corrections through the original API.
    memory.add_facts([{"entity": first.upper(), "entity_type": kind, "attributes": {"date": "2027-02-05"}}])
    assert len(memory.get_all_facts()) == 2
    assert memory.fact_store.get_fact(first).attributes["date"] == "2027-02-05"


def test_shared_relationship_is_not_person_identity_and_legacy_files_load(tmp_path):
    cfg = StorageConfig(data_dir=tmp_path)
    path = cfg.get_facts_path("reader")
    path.parent.mkdir(parents=True, exist_ok=True)
    old = {"facts": {f.entity.lower(): f.to_dict() for f in [
        UserFact("friend", "person", {"instrument": "cello"}, "friend"),
        UserFact("Elena", "person", {"instrument": "oboe"}, "friend"),
        UserFact("Elena Rossi", "person", {"instrument": "viola"}, "friend"),
    ]}}
    path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    store = FactStore("reader", cfg)
    text = store.format_for_prompt()
    assert all(value in text for value in ["cello", "oboe", "viola"])
    assert text.count("  - ") == 3
    assert path.read_text(encoding="utf-8") == json.dumps(old, ensure_ascii=False)
    store.add_fact(UserFact("Atelier", "organization", {"medium": "clay"}))
    assert len(FactStore("reader", cfg).get_all_facts()) == 4


def context_memory(facts=(), profile=None, hits=(), conversations=()):
    return SimpleNamespace(get_all_facts=lambda: list(facts),
        get_user_profile=lambda: profile or UserProfile("reader"),
        search_active_knowledge=lambda *a: list(hits),
        search_conversations=lambda *a: list(conversations))


def ranked_vector(relevant=()):
    # Opaque vectors stand in for a multilingual embedding model, not lexical ranking.
    mapping = {text: [1., 0.] for text in relevant}
    inputs = []
    def embed(input):
        inputs.append(list(input))
        return [mapping.get(text, [0., 1.]) for text in input]
    vector = VectorStore.__new__(VectorStore)
    vector._knowledge = SimpleNamespace(_embedding_function=embed)
    vector._preferences = vector._conversations = SimpleNamespace(get=lambda **k: {"ids": [], "documents": [], "metadatas": []})
    return vector, inputs


@pytest.mark.parametrize("entity,attribute,question", [
    ("Orchid greenhouse", {"humidity": "65%", "exception": "40% during dormancy"}, "What humidity does the greenhouse need?"),
    ("Lantern quartet", {"rehearsal": "Tuesday", "venue": "Studio C"}, "When and where do we rehearse?"),
    ("Morrow telescope", {"aperture": "130 mm", "mount": "equatorial"}, "Describe my telescope setup"),
])
def test_small_context_is_complete_once_without_embedding_or_llm(entity, attribute, question):
    fact = UserFact(entity, "other", attribute)
    other = UserFact("Unrelated archive", "organization", {"hours": "Sunday"})
    profile = UserProfile("reader", interests=["Needs accessible venues"])
    metadata = {"full_content": "Complete research record " + "details " * 90,
                "app": "notes", "source_id": "n1", "data_class": "private"}
    hit = {"id": "doc1", "content": "Short summary", "metadata": metadata}
    twin = {**hit, "id": "doc2", "metadata": {**metadata, "source_id": "n2"}}
    conv = Conversation("Workshop", summary="Prior discussion " + "constraints " * 50)
    memory = context_memory([fact, fact, other], profile, [hit, hit, twin], [conv, conv])
    vector, inputs = ranked_vector()
    memory._vector_store = vector
    llm = SimpleNamespace(chat_json=lambda *a, **k: pytest.fail("Retrieval called an LLM"))
    result = AgentPipeline(llm, None, lambda: {}, memory=memory)._retrieve(question)
    assert result[0]["facts"] == [fact.to_dict(), other.to_dict()]
    text = render_context(result)
    assert "Needs accessible venues" in text and "Unrelated archive" in text
    assert all(str(value) in text for value in attribute.values())
    assert text.count("Prior discussion") == 1
    knowledge = [item for item in result if item.get("id", "").startswith("knowledge:")]
    assert len(knowledge) == 2 and knowledge[0]["content"] == metadata["full_content"]
    assert knowledge[0]["metadata"]["data_class"] == "private"
    assert {k["metadata"]["source_id"] for k in knowledge} == {"n1", "n2"}
    assert inputs == []
    assert len(memory.get_all_facts()) == 3


@pytest.mark.parametrize("question,entity", [("\u6e29\u5ba4\u306e\u6e7f\u5ea6\u306f\uff1f", "Humidity record"),
    ("\u00bfCu\u00e1ndo ensayamos?", "Quartet schedule"), ("Describe the optics", "\u671b\u9060\u93e1")])
def test_over_budget_uses_embeddings_and_keeps_whole_records(question, entity):
    facts = [UserFact(f"Archive {n}", "event", {"description": "Complete details " * 15}) for n in range(18)]
    chosen = UserFact(entity, "other", {"detail": "All qualifiers must survive. " * 8})
    facts.append(chosen)
    vector, inputs = ranked_vector([question, json.dumps(chosen.to_dict(), ensure_ascii=False)])
    memory = context_memory(facts)
    memory._vector_store = vector
    result = retrieve_context(memory, question, budget=800)
    assert result[0]["facts"] == [chosen.to_dict()]
    assert len(render_context(result)) <= 800 and "More memory exists" in render_context(result)
    assert len(inputs) == 1
    first_input = inputs[0]
    retrieve_context(memory, question, budget=800)
    assert len(inputs[1]) == 1 and len(first_input) > 18  # unchanged records are cached


@pytest.mark.parametrize("failure", ["raise", "empty", "nan", "dimensions"])
def test_embedding_failure_has_deterministic_bounded_fallback(failure):
    facts = [UserFact(f"Exhibit {n}", "event", {"details": "Complete botanical detail " * 10}) for n in range(20)]
    def embed(input):
        if failure == "raise": raise RuntimeError("offline")
        if failure == "empty": return []
        if failure == "nan": return [[float("nan")]] * len(input)
        return [[1., 0.]] + [[1.]] * (len(input) - 1)
    vector = VectorStore.__new__(VectorStore)
    vector._knowledge = SimpleNamespace(_embedding_function=embed)
    vector._preferences = vector._conversations = SimpleNamespace(get=lambda **k: {"ids": [], "documents": [], "metadatas": []})
    memory = context_memory(facts)
    memory._vector_store = vector
    result = retrieve_context(memory, "Exhibition inventory", budget=850)
    memory.get_all_facts = lambda: list(reversed(facts))
    assert result == retrieve_context(memory, "Exhibition inventory", budget=850)
    assert 0 < len(result[0]["facts"]) < len(facts)
    assert len(render_context(result)) <= 850
    assert "More memory exists" in render_context(result)
    assert all(f in [item.to_dict() for item in facts] for f in result[0]["facts"])
    assert retrieve_context(memory, "Inventory", budget=10) == []


def test_oversized_record_is_omitted_whole_and_other_records_still_fit():
    memory = context_memory([UserFact("Huge", "other", {"details": "x" * 15000}), UserFact("Small", "other")])
    text = render_context(retrieve_context(memory, "Details", budget=700))
    assert "Huge" not in text and "Small" in text and "More memory exists" in text
    assert len(text) <= 700


def test_profile_is_bounded_without_mutating_storage():
    profile = UserProfile("reader", interests=[f"Archive theme {n}" for n in range(200)])
    result = retrieve_context(context_memory(profile=profile), "Compute 8 times 9")
    assert len(next(item["profile"] for item in result if "profile" in item)) <= 4000
    assert "More memory exists" in render_context(result)
    assert len(profile.to_prompt_dict()["interests"]) == 200
    profile.goals = ["Compose a full-length chamber opera " * 20 for _ in range(12)]
    assert len(profile.to_prompt_text(max_chars=800)) <= 800
    assert len(profile.goals) == 12


@pytest.mark.parametrize("path,expected", [("sufficient", 4), ("empty_plan", 5), ("tool_plan", 8)])
def test_assistant_profile_slot_and_unchanged_llm_calls(tmp_path, monkeypatch, path, expected):
    from harness.agent import hooks
    from harness.apps.store import PhoneStore
    monkeypatch.setattr(hooks, "on_turn_start", lambda *a: [])
    monkeypatch.setattr(hooks, "on_turn_end", lambda **k: None)
    tail = "The accessible entrance closes at 19:45."
    content = "Comparison details. " * 180 + tail
    memory = context_memory(profile=UserProfile("reader", interests=["Uses a wheelchair"]),
                            hits=[{"id": "access", "content": content}])
    memory.get_topic_running_summary = lambda *a: ""
    memory.append_interaction_to_topic = lambda *a, **k: None
    class LLM:
        def __init__(self): self.calls = 0
        def chat_json(self, messages, **kwargs):
            self.calls += 1
            if messages[0]["role"] == "system" and "planning assistant" in messages[0]["content"]:
                return {"memory_sufficient": path == "sufficient", "must_execute": path != "sufficient"}
            if "Decide the single next step" in messages[0]["content"]:
                return {"next":{"app":"notes","action":"read","request":"Read the notes"}} if path=="tool_plan" and json.loads(messages[-1]["content"])["done_so_far"]=="None." else {"done":True}
            if "Plan calls for this app" in messages[0]["content"]:
                return {"calls":[{"tool":"notes_get","args":{}}],"question":""}
            return {}
        def chat(self, messages, **kwargs):
            self.calls += 1
            self.messages = messages
            return "Answer"
    llm = LLM()
    pipe = AgentPipeline(llm, PhoneStore(tmp_path / "phone.db"), lambda: {}, memory=memory)
    pipe.tools["notes_get"] = lambda: {"ok": True, "items": []}
    result = asyncio.run(pipe.run("Compare the venues and their access restrictions"))
    prompt = llm.messages[-1]["content"]
    assert tail in prompt and prompt.count("Uses a wheelchair") == 1
    assert prompt.index("Uses a wheelchair") < prompt.index("Relevant memories")
    assert "Relevant profile entries are included" not in prompt
    assert llm.calls == expected
    assert sum(stage["llm_calls"] for stage in result["trace"]) == expected


def test_original_memory_client_never_calls_llm_for_context():
    memory = MemorySystem.__new__(MemorySystem)
    memory._llm_client = SimpleNamespace(chat_json=lambda *a, **k: pytest.fail("Unexpected LLM call"))
    memory.get_all_facts = lambda: [UserFact("Community oven", "place", {"fuel": "electric"})]
    memory.get_user_profile = lambda: UserProfile("reader")
    memory.search_active_knowledge = lambda *a: []
    memory.search_conversations = lambda *a: []
    memory.temporal_context_for_query = lambda q: None
    assert "electric" in memory.format_context_for_query("What fuel does the oven use?")


def test_tool_planner_receives_whole_memory_beyond_old_character_cutoff():
    from harness.agent.stages import ToolPlanner
    from harness.clock import phone_clock
    received = []
    def chat_json(messages, **kwargs):
        received.append(json.loads(messages[-1]["content"]))
        return {"done": True}
    tail = "The laboratory entrance is locked after 20:10."
    memories = [{"content": "Complete setup details. " * 180 + tail}]
    ToolPlanner(SimpleNamespace(chat_json=chat_json)).run("Plan a lab visit", memories, phone_clock.iso())
    assert tail in received[0]["memory"]


def realistic_context_store(tmp_path):
    """A reproducible mixed-domain store used for the before/after measurement."""
    cfg = StorageConfig(data_dir=tmp_path)
    facts, profiles = FactStore("reader", cfg), ProfileStore("reader", cfg)
    domains = ["Orchestra", "Greenhouse", "Observatory", "Museum", "Language school", "Cycling club"]
    for domain in domains:
        for n in range(30):
            facts.add_fact(UserFact(f"{domain} project {n}", "event", {
                "date": f"2027-03-{n % 28 + 1:02d}", "venue": f"Building {n % 7}, room {n + 1}",
                "contact": f"Coordinator {n}", "requirements": f"Bring the project {n} checklist and confirm equipment availability before attending.",
            }))
    from core.models import PROFILE_LIST_FIELDS
    profiles.update({name: [f"{domain} {name} detail {n}" for domain in domains for n in range(4)]
                     for name in PROFILE_LIST_FIELDS})
    hits = [{"id": f"report-{n}", "content": f"Orchestra facilities report {n}", "metadata": {
        "full_content": f"Facilities report {n}: " + "The rehearsal hall has step-free access and adjustable music stands. " * 24,
        "source_url": f"https://example.test/facilities/{n}", "tier": "durable"}}
        for n in range(12)]
    conversations = [Conversation(f"Orchestra planning {n}", summary="Discussed rehearsal schedules and equipment. " * 12,
                                  key_info=["Evening bookings need coordinator approval"]) for n in range(4)]
    memory = context_memory(facts.get_all_facts(), profiles.get(), hits, conversations)
    memory.format_facts_for_prompt = facts.format_for_prompt
    return memory


def test_realistic_store_ranks_without_changing_storage(tmp_path):
    memory = realistic_context_store(tmp_path)
    question = "Compare Orchestra project 7 and project 12, including access needs"
    facts = memory.get_all_facts()
    selected = [f for f in facts if f.entity in {"Orchestra project 7", "Orchestra project 12"}]
    relevant = [question] + [json.dumps(f.to_dict(), ensure_ascii=False) for f in selected]
    relevant += [memory.search_active_knowledge(None)[0]["metadata"]["full_content"]]
    vector, inputs = ranked_vector(relevant)
    memory._vector_store = vector
    before = [f.to_dict() for f in facts]
    result = retrieve_context(memory, question)
    text = render_context(result)
    assert all(f.to_dict() in result[0]["facts"] for f in selected)
    assert "2027-03-08" in text and "2027-03-13" in text and "step-free access" in text
    assert len(text) <= 12000 and "More memory exists" in text
    assert len(inputs) == 1
    assert [f.to_dict() for f in memory.get_all_facts()] == before


class FakeEmbedding:
    def __init__(self):
        self.fail = False
        self.inputs = []

    def __call__(self, input):
        if self.fail:
            raise RuntimeError("fake embedding failure")
        self.inputs.extend(input)
        # Two domains sufficient for deterministic, offline retrieval tests.
        return [[float("violin" in text.casefold()) + .1, float("orchid" in text.casefold()) + .1, .1] for text in input]

    def name(self):
        return "batch3-fake"


@pytest.fixture
def conversation_memory(tmp_path):
    # Real public Chroma operations with a fake embedding, never Ollama.
    from chromadb.utils.embedding_functions import EmbeddingFunction
    class Embedding(FakeEmbedding, EmbeddingFunction):
        pass
    embed = Embedding()
    memory = MemorySystem("reader", Config(storage=StorageConfig(data_dir=tmp_path)), embedding_function=embed)
    return memory, embed


def test_incremental_saves_refresh_one_vector_and_old_files_reload(conversation_memory):
    memory, embed = conversation_memory
    memory.vector_store.add_conversation("legacy-uuid", "Old summary", {"topic": "Music"})
    memory.vector_store.add_conversation("other-uuid", "orchid care", {"topic": "Plants"})
    for summary in ["violin lessons", "violin recital on Thursday"]:
        memory.append_interaction_to_topic("Music", Message("user", summary), Message("assistant", "Noted"), summary,
                                           key_info=["Venue: Hall B"])
    docs = memory.vector_store._conversations.get(where={"topic": "Music"}, include=["documents", "metadatas"])
    assert len(docs["ids"]) == 1 and docs["ids"][0] != "legacy-uuid"
    assert "Thursday" in docs["documents"][0] and "Hall B" in docs["documents"][0]
    assert memory.vector_store._conversations.get(ids=["other-uuid"])["ids"] == ["other-uuid"]
    found = memory.search_conversations("violin recital", 1)[0]
    assert found.topic == "Music" and len(found.messages) == 4
    reloaded = MemorySystem("reader", memory.config, embedding_function=embed)
    assert reloaded.get_conversation("Music").summary == "violin recital on Thursday"
    assert len(reloaded.get_conversation("Music").messages) == 4
    # Both original non-incremental entry points use the same identity.
    reloaded._update_conversation("Music", [Message("user", "New music detail")], {"summary": "violin ensemble"})
    reloaded.merge_into_topic("Music", [Message("user", "New music plan")], {"summary": "violin duet"})
    assert reloaded.vector_store._conversations.count() == 2


def test_embedding_failure_keeps_old_vectors_and_saved_transcript(conversation_memory):
    memory, embed = conversation_memory
    memory.append_interaction_to_topic("Plants", Message("user", "orchid care"), Message("assistant", "Noted"), "orchid care")
    before = memory.vector_store._conversations.get(include=["documents"])
    embed.fail = True
    with pytest.raises(RuntimeError, match="embedding failure"):
        memory.append_interaction_to_topic("Plants", Message("user", "orchid flowering"), Message("assistant", "Noted"), "orchid flowering")
    assert memory.vector_store._conversations.get(include=["documents"]) == before
    stored = json.loads(memory._conversations_path.read_text(encoding="utf-8"))
    assert len(stored["conversations"]["Plants"]["messages"]) == 4
    embed.fail = False
    memory.append_interaction_to_topic("Plants", Message("user", "orchid watering"), Message("assistant", "Noted"), "orchid watering")
    assert memory.vector_store._conversations.count() == 1


def test_empty_incremental_summary_indexes_messages_not_topic_placeholder(conversation_memory):
    memory, embed = conversation_memory
    memory.append_interaction_to_topic("Equipment", Message("user", "violin bow needs new hair"), Message("assistant", "Noted"), "")
    docs = memory.vector_store._conversations.get(include=["documents"])
    assert "violin bow needs new hair" in docs["documents"][0]
    assert memory.get_conversation("Equipment").summary == ""


def test_small_real_stores_pass_through_complete_even_with_embedding_failure(conversation_memory):
    memory, embed = conversation_memory
    for n in range(15):
        ident = f"record-{n}"
        memory.vector_store.add_knowledge(ident, f"Complete record {n}", {"tier": "durable"})
        memory._knowledge_index.insert({"id": ident, "content_hash": ident, "topic": "Archives"})
    memory._conversations = {f"Topic {n}": Conversation(f"Topic {n}", summary=f"Whole summary {n}") for n in range(6)}
    memory._profile_store.update({"interests": ["Architecture", "Music"]})
    memory.vector_store.add_conversation("legacy-only", "Legacy transcript summary", {"topic": "Legacy topic"})
    memory.vector_store.add_conversation("topic-copy", "Whole summary 0", {"topic": "Topic 0"})
    inputs = list(embed.inputs)
    embed.fail = True
    result = memory.retrieve_context("Any language or domain")
    assert len([item for item in result if item.get("id", "").startswith("knowledge:")]) == 15
    assert len([item for item in result if item.get("id", "").startswith("conversation:")]) == 7
    assert "Architecture" in render_context(result) and "Music" in render_context(result)
    assert embed.inputs == inputs
    # Larger real stores still return a bounded view when the same embedder fails.
    memory.add_facts([{"entity": f"Archive {n}", "attributes": {"details": "Full record " * 40}} for n in range(40)])
    before = [f.to_dict() for f in memory.get_all_facts()]
    result = memory.retrieve_context("Which archive?")
    assert len(json.dumps(result, ensure_ascii=False)) <= 12000
    assert "More memory exists" in render_context(result)
    assert [f.to_dict() for f in memory.get_all_facts()] == before


def test_explicit_shared_identity_is_deduplicated_across_collections():
    conv = Conversation("Choir", summary="Rehearsals need a quiet room")
    hit = {"id": "legacy-copy", "content": conv.summary,
           "metadata": {"app": "conversations", "source_id": "Choir", "data_class": "private"}}
    result = retrieve_context(context_memory(hits=[hit, hit], conversations=[conv, conv]), "Choir plans")
    assert render_context(result).count(conv.summary) == 1
    assert result[0]["metadata"]["data_class"] == "private"
    # A topic tag alone is not a source identity: distinct research must survive.
    hit["metadata"] = {"topic": "Choir"}
    assert len(retrieve_context(context_memory(hits=[hit], conversations=[conv]), "Choir plans")) == 2
