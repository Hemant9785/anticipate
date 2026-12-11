"""Batch 2: offline lifecycle regressions with real SQLite and fake model/vector I/O."""
import copy
from harness.tests.planning_helpers import app_input
import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from core.config import AgentModelConfig, StorageConfig
from core.models import MemoryUpdateRequest, UpdateAction, UpdateType
from harness.agent.idle import IdlePipeline, PrefetchExecutor
from harness.agent.observations import snapshots
from harness.agent.pipeline import AgentPipeline
from harness.agent.registry import REGISTRY
from harness.apps.store import PhoneStore
from harness.clock import phone_clock
from memory.knowledge_index import KnowledgeIndex
from memory.lifecycle import combine_metadata, retire_volatile, source_refs
from memory.memory_update_agent import MemoryUpdateAgent
from memory.vector_store import VectorStore
from harness.tests.test_suggest_service import server  # isolated server fixture


class Collection:
    def __init__(self, vector):
        self.vector = vector

    def get(self, where=None, include=None, ids=None):
        if self.vector.fail_read:
            raise RuntimeError("read unavailable")
        selected = [key for key, doc in self.vector.docs.items()
                    if (ids is None or key in ids) and
                    (not where or all(doc["metadata"].get(k) == v for k, v in where.items()))]
        return {"ids": selected, "documents": [self.vector.docs[k]["content"] for k in selected],
                "metadatas": [copy.deepcopy(self.vector.docs[k]["metadata"]) for k in selected]}


class Vector:
    def __init__(self):
        self.docs = {}
        self._knowledge = Collection(self)
        self.fail_read = self.fail_update = self.fail_delete = False
        self.similar = []

    def add_knowledge(self, doc_id, content, metadata):
        self.docs[doc_id] = {"id": doc_id, "content": content, "metadata": copy.deepcopy(metadata)}

    def update(self, doc_id, content, metadata, collection):
        if self.fail_update:
            return False
        self.add_knowledge(doc_id, content, metadata)
        return True

    def delete(self, doc_id, collection):
        if self.fail_delete:
            return False
        self.docs.pop(doc_id, None)
        return True

    def search_knowledge(self, query, n_results=1):
        return self.similar

    def get_knowledge_by_id(self, doc_id):
        if self.fail_read:
            raise RuntimeError("read unavailable")
        return copy.deepcopy(self.docs.get(doc_id))


class LLM:
    strategy = "skip"

    def chat_json(self, *args, **kwargs):
        return {"strategy": self.strategy, "profile_updates": {}, "extracted_facts": []}

    def chat(self, *args, **kwargs):
        return "Complementary information about a ceramics workshop."


@pytest.fixture
def memory(tmp_path):
    vector = Vector()
    index = KnowledgeIndex("tester", StorageConfig(data_dir=tmp_path))
    llm = LLM()
    agent = MemoryUpdateAgent(vector, index, None, llm, AgentModelConfig(model="fake"))
    return SimpleNamespace(vector_store=vector, knowledge_index=index, submit_update=agent.process,
                           agent=agent, llm=llm)


def add(memory, text, metadata=None):
    return memory.submit_update(MemoryUpdateRequest(UpdateType.ADD_KNOWLEDGE, "test", "tester",
        {"content": text, "summary": text, "topic": "Crafts", "metadata": metadata or {}}))


def volatile(app="calendar", source_id="workshop", hours=1, **extra):
    return {"tier": "volatile", "app": app, "source_id": source_id,
            "idempotency_key": app + ":" + source_id,
            "expires_at": (phone_clock.now() + timedelta(hours=hours)).isoformat(), **extra}


def write(memory, facts, results):
    pipe = AgentPipeline.__new__(AgentPipeline)
    pipe.memory, pipe.llm = memory, LLM()
    return pipe._write_memory("Check the current information", "Here it is", {"facts": facts}, results, {})


@pytest.mark.parametrize("tool,app,item,text", [
    ("messages_get", "messages", "m17", "The choir rehearsal moved to Friday"),
    ("calendar_get_events", "calendar", "c24", "The pottery class starts at 11"),
    ("notes_get", "notes", "n8", "The workshop access code changed"),
    ("alarm_get", "alarms", "a9", "The watering alarm is enabled"),
    ("reminder_get", "reminders", "r6", "The library renewal is pending"),
    ("web_search", "web", "https://example.test/release", "The compiler release is available"),
])
def test_freshness_uses_executed_tool_even_when_model_claims_durable(memory, tool, app, item, text):
    results = [{"tool": tool, "step": "s1", "ok": True, "item": {"id": item}, "args": {}}]
    output = write(memory, [{"text": text, "tier": "durable", "app": "invented", "source_step": "s1", "id": item}], results)
    assert output["saved"] == ["volatile"] and not output["errors"]
    meta = next(iter(memory.vector_store.docs.values()))["metadata"]
    assert meta["tier"] == "volatile" and meta["app"] == app and meta["source_id"] == item
    assert meta["data_class"] == ("public" if app == "web" else "private")
    assert meta["expires_at"] > phone_clock.iso()
    # Without successful execution, the model cannot invent a durable or volatile fact.
    before = copy.deepcopy(memory.vector_store.docs)
    assert not write(memory, [{"text": "Invented", "tier": "durable", "id": item}], []) ["saved"]
    assert memory.vector_store.docs == before


@pytest.mark.parametrize("tier", ["standard", "info", "", None, [], {}])
def test_unknown_tiers_are_rejected_without_changing_stored_memory(memory, tier):
    add(memory, "Enjoys landscape painting")
    before = copy.deepcopy(memory.vector_store.docs)
    result = add(memory, "A generated observation", {"tier": tier})
    assert not result.success
    result = write(memory, [{"text": "A generated observation", "tier": tier}],
                   [{"ok": True, "tool": "messages_get", "step": "s1"}])
    assert not result["saved"] and result["errors"]
    assert memory.vector_store.docs == before


def test_provenance_negative_cases_and_privacy_are_local_to_source():
    results = [{"ok": True, "tool": "messages_get", "step": "s1", "items": [{"id": "m1"}, {"id": "m2"}]},
               {"ok": True, "tool": "web_search", "step": "s2", "args": {"query": "observatory hours"}, "private": False}]
    values, errors = snapshots([
        {"text": "Open at dusk", "tier": "volatile", "source_step": "s2"},
        {"text": "Ambiguous", "tier": "volatile"},
        {"text": "Wrong identity", "tier": "volatile", "source_step": "s1", "id": "missing"},
        {"text": "Bad app", "tier": "volatile", "app": {}},
    ], results)
    assert len(values) == 1 and values[0][1]["data_class"] == "public" and len(errors) == 3
    assert not snapshots([{"text": "Failed", "tier": "volatile"}], [{"ok": False, "tool": "notes_get"}])[0]


@pytest.mark.parametrize("tool,item,first,second", [
    ("calendar_get_events", "class7", "Class begins at noon", "Class is in studio B"),
    ("messages_get", "reply9", "The choir meets Friday", "Bring the new sheet music"),
    ("web_search", "https://example.test/compiler", "Version 8 is released", "The release supports ARM"),
])
def test_multiple_facts_consolidate_and_repeated_reads_refresh_one_snapshot(memory, tool, item, first, second):
    results = [{"ok": True, "step": "s1", "tool": tool, "items": [{"id": item}], "args": {}}]
    facts = [{"text": t, "tier": "volatile", "source_step": "s1", "id": item} for t in [first, second, first]]
    assert write(memory, facts, results)["saved"] == ["volatile"]
    doc_id = next(iter(memory.vector_store.docs))
    assert set(memory.vector_store.docs[doc_id]["content"].splitlines()) == {first, second}
    for i in range(4):
        facts[0]["text"] = first + " (latest check)"
        assert write(memory, list(reversed(facts)), results)["saved"] == ["volatile"]
    assert list(memory.vector_store.docs) == [doc_id]
    assert memory.knowledge_index.get_active_count() == 1
    # A different item must remain separate even if its words are identical.
    other = [{"text": first, "tier": "volatile", "id": "other"}]
    write(memory, other, [{"ok": True, "tool": tool, "items": [{"id": "other"}]}])
    assert len(memory.vector_store.docs) == 2


@pytest.mark.parametrize("tool,args", [("web_search", {"query": "telescope availability"}),
                                      ("messages_get", {"contact": "Choir director"})])
def test_result_snapshots_without_item_ids_do_not_use_generated_wording_or_step(memory, tool, args):
    for i in range(4):
        output = write(memory, [{"text": "Current availability " + str(i), "tier": "volatile"}],
                       [{"ok": True, "tool": tool, "step": "s" + str(i), "args": args}])
        assert output["saved"] == ["volatile"]
    assert len(memory.vector_store.docs) == 1
    write(memory, [{"text": "Another source", "tier": "volatile"}],
          [{"ok": True, "tool": tool, "args": {"query": "museum tickets"}}])
    assert len(memory.vector_store.docs) == 2


@pytest.mark.parametrize("app", ["calendar", "messages", "alarms", "reminders", "notes"])
def test_invalidation_is_scoped_and_never_deletes_durable_memory(memory, app):
    affected = add(memory, "Current workshop state", volatile(app, "one")).affected_ids[0]
    durable = add(memory, "Enjoys ceramic art", {"tier": "durable", "app": app, "source_id": "one"}).affected_ids[0]
    unrelated = add(memory, "Another item", volatile(app, "two")).affected_ids[0]
    other_app = add(memory, "Another app", volatile("web", "one")).affected_ids[0]
    assert retire_volatile(memory, app=app, source_id="one") == 1
    assert affected not in memory.vector_store.docs
    assert set(memory.vector_store.docs) == {durable, unrelated, other_app}
    assert memory.knowledge_index.get_by_id(affected)["status"] == "deprecated"
    assert memory.knowledge_index.get_by_id(durable)["status"] == "active"
    assert retire_volatile(memory, app=app, source_id="absent") == 0
    assert retire_volatile(memory, app=app) == 1
    assert durable in memory.vector_store.docs


def test_aggregate_item_refs_and_legacy_aliases_can_be_invalidated(memory):
    observations, _ = snapshots([{"text": "Two rehearsals", "tier": "volatile"}],
        [{"ok": True, "tool": "alarm_get", "alarms": [{"id": "first"}, {"id": "second"}]}])
    add(memory, *observations[0])
    legacy = add(memory, "Legacy alarm", volatile("alarm", "third")).affected_ids[0]
    assert retire_volatile(memory, app="alarms", source_id="second") == 1
    assert legacy in memory.vector_store.docs
    assert retire_volatile(memory, app="alarms", source_id="third") == 1


def test_app_query_snapshot_is_invalidated_when_an_edit_can_change_its_results(memory):
    observations, _ = snapshots([{"text": "No pending library renewals", "tier": "volatile"}],
        [{"ok": True, "tool": "reminder_get", "args": {"status": "open"}, "reminders": []}])
    ident = add(memory, *observations[0]).affected_ids[0]
    assert retire_volatile(memory, app="notes", source_id="edited") == 0
    assert ident in memory.vector_store.docs
    assert retire_volatile(memory, app="reminders", source_id="edited") == 1


@pytest.mark.parametrize("app,payload,required", [
    ("calendar", {"title": "Ceramics class", "date": "2027-01-12", "start_time": "11:00"}, "title"),
    ("messages", {"contact": "Choir leader", "body": "New scores are ready"}, "body"),
    ("notes", {"title": "Sketching supplies"}, "title"),
    ("alarms", {"time": "07:20", "label": "Water plants"}, "time"),
    ("reminders", {"text": "Renew library books", "due_datetime": "2027-01-15T12:00"}, "text"),
])
@pytest.mark.parametrize("action", ["update", "delete", "clear"])
def test_app_routes_invalidate_only_successful_mutations(server, memory, app, payload, required, action):
    from fastapi.testclient import TestClient

    server.pipeline = AgentPipeline(LLM(), server.store, lambda: {}, memory=memory)
    item = server.store.create(app, payload)["item"]
    affected = add(memory, "Current app snapshot", volatile(app, item["id"])).affected_ids[0]
    durable = add(memory, "An enduring interest", {"tier": "durable", "app": app, "source_id": item["id"]}).affected_ids[0]
    client = TestClient(server.app)
    path = "/api/apps/" + app + "/" + item["id"]
    assert client.put(path, json={required: ""}).status_code == 400
    assert client.delete("/api/apps/" + app + "/absent").status_code == 404
    assert affected in memory.vector_store.docs
    if action == "update":
        response = client.put(path, json={"notes": "Updated details"})
    else:
        response = client.delete("/api/apps/" + app if action == "clear" else path)
    assert response.status_code == 200
    assert affected not in memory.vector_store.docs and durable in memory.vector_store.docs
    assert memory.knowledge_index.get_by_id(affected)["status"] == "deprecated"


MUTATIONS = [
    ("calendar_create_event", {"title": "Printmaking class", "date": "2027-02-03", "start_time": "10:30"}),
    ("calendar_delete_event", {"event_id": "target"}),
    ("notes_create", {"title": "Telescope setup", "body": "Use the lunar filter"}),
    ("notes_delete", {"note_id": "target"}),
    ("alarm_create", {"time": "06:15", "label": "Water the seedlings"}),
    ("alarm_delete", {"alarm_id": "target"}),
    ("reminder_create", {"text": "Renew library books", "due_datetime": "2027-02-04T18:00"}),
    ("reminder_delete", {"reminder_id": "target"}),
    ("messages_send", {"to": "Choir director", "body": "The new score is ready"}),
]


class MutationLLM(LLM):
    def __init__(self, steps, observe=True):
        self.steps, self.observe = steps, observe

    def chat_json(self, messages, **kwargs):
        prompt = " ".join(m["content"] for m in messages)
        if "Decide the single next step" in prompt:
            spec=REGISTRY[self.steps[0]["tool"]]
            return {"next":{"app":spec["app"],"action":spec["action"],"request":"Apply the requested change"}} if json.loads(messages[-1]["content"])["done_so_far"]=="None." else {"done":True}
        if "Plan calls for this app" in prompt:
            return {"calls":[{k:v for k,v in step.items() if k in {"tool","args"}} for step in self.steps],"question":""}
        if "Summarize only supported" in prompt:
            results = json.loads(json.loads(messages[-1]["content"])["results"])
            return {"facts": [{"text": "Fresh state observed during this turn", "tier": "volatile",
                               "source_step": r["step"]}
                              for r in results if self.observe and r.get("ok")]}
        if "You are a topic monitoring assistant." in prompt:
            return {"is_same_topic": True, "new_topic": "General"}
        return {"memory_sufficient": False, "profile_updates": {}, "extracted_facts": []}


def mutation_pipeline(store, memory, tool, args, observe=True):
    model = MutationLLM([{"id": "s1", "tool": tool, "args": args}], observe)
    pipe=AgentPipeline(model, store, lambda: {"auto_approve_write_self": False}, memory=memory)
    if any(key.endswith("_id") for key in args):
        # Expose the target through a real read before the delete round.
        read=next(name for name,spec in REGISTRY.items() if spec["app"]==REGISTRY[tool]["app"] and spec["action"]=="read")
        original=model.chat_json
        def plan(messages,**kwargs):
            if "Plan calls for this app" in messages[0]["content"]:
                earlier=app_input(messages[-1]["content"])["results"]
                if not earlier: return {"calls":[{"tool":read,"args":{}}],"question":""}
            return original(messages,**kwargs)
        model.chat_json=plan
    return pipe


def app_query(memory, app):
    tool = next(name for name, spec in REGISTRY.items() if spec["app"] == app and spec["kind"] == "read")
    observed, errors = snapshots([{"text": "Previously no matching items", "tier": "volatile"}],
                                [{"ok": True, "tool": tool, "args": {}, "items": []}])
    assert not errors
    return add(memory, *observed[0]).affected_ids[0]


@pytest.mark.parametrize("tool,args", MUTATIONS)
def test_real_pipeline_writes_retire_old_snapshots_before_saving_same_turn_facts(memory, tmp_path, tool, args):
    assert {name for name, _ in MUTATIONS} == {name for name, spec in REGISTRY.items()
                                               if spec["kind"] in {"write_self", "outward"}}
    store = PhoneStore(tmp_path / "phone.db")
    app = REGISTRY[tool]["app"]
    # Give deletion tools a real target, using the app's valid seeded item schema.
    target = {**store.list(app)["items"][0], "id": "target"}
    assert store.create(app, target)["ok"]
    query = app_query(memory, app)
    old = add(memory, "Previous target state", volatile(app, "target")).affected_ids[0]
    keep = {
        add(memory, "Another source item", volatile(app, "unrelated")).affected_ids[0],
        add(memory, "An enduring preference", {"tier": "durable", "app": app, "source_id": "target"}).affected_ids[0],
        add(memory, "Current weather elsewhere", volatile("web", "forecast")).affected_ids[0],
    }
    pipe = mutation_pipeline(store, memory, tool, args)
    async def confirm(card):
        # Merely planning/requesting approval must leave every snapshot intact.
        assert query in memory.vector_store.docs and old in memory.vector_store.docs
        return {"decision": "approve"}
    result = asyncio.run(pipe.run("Apply the requested change", request_confirmation=confirm))
    assert result["tools_used"][-1] == tool
    assert query not in memory.vector_store.docs
    assert keep <= memory.vector_store.docs.keys()
    if "target" in args.values():
        assert old not in memory.vector_store.docs
    else:
        assert old in memory.vector_store.docs
    writer = next(t["output"] for t in result["trace"] if t["stage"] == "MemoryWriter")
    assert writer["saved"] == ["volatile"]*len(result["tools_used"]) and not writer["errors"]
    fresh = [doc for doc in memory.vector_store.docs.values() if "Fresh state observed" in doc["content"]]
    assert len(fresh) == len(result["tools_used"]) and all(doc["metadata"]["app"] == app for doc in fresh)
    assert memory.knowledge_index.get_by_id(query)["status"] == "deprecated"


@pytest.mark.parametrize("tool,args", MUTATIONS)
@pytest.mark.parametrize("outcome", ["failed", "rejected"])
def test_real_pipeline_failed_and_unapproved_writes_change_no_memory(memory, tmp_path, tool, args, outcome):
    store = PhoneStore(tmp_path / "phone.db")
    app_query(memory, REGISTRY[tool]["app"])
    add(memory, "Stored source state", volatile(REGISTRY[tool]["app"], "target"))
    before = copy.deepcopy(memory.vector_store.docs)
    records = memory.knowledge_index.get_all(limit=-1)
    items = {app: store.list(app) for app in store.APPS}
    pipe = mutation_pipeline(store, memory, tool, {} if outcome == "failed" else args, observe=False)
    async def confirm(card):
        return {"decision": "approve" if outcome == "failed" else "reject"}
    result = asyncio.run(pipe.run("Apply the requested change", request_confirmation=confirm))
    assert tool not in result["tools_used"]
    assert memory.vector_store.docs == before
    assert memory.knowledge_index.get_all(limit=-1) == records
    assert {app: store.list(app) for app in store.APPS} == items


@pytest.mark.parametrize("tool", [name for name, spec in REGISTRY.items()
                                  if spec["kind"] == "read" and spec["app"] != "web"])
def test_real_pipeline_reads_never_retire_snapshots(memory, tmp_path, tool):
    app_query(memory, REGISTRY[tool]["app"])
    before = copy.deepcopy(memory.vector_store.docs)
    pipe = mutation_pipeline(PhoneStore(tmp_path / "phone.db"), memory, tool, {}, observe=False)
    result = asyncio.run(pipe.run("Read the current app"))
    assert result["tools_used"] == [tool]
    assert memory.vector_store.docs == before


@pytest.mark.parametrize("app", PhoneStore.APPS)
def test_post_new_item_retires_app_query_snapshots(server, memory, app):
    from fastapi.testclient import TestClient

    server.pipeline = AgentPipeline(LLM(), server.store, lambda: {}, memory=memory)
    query = app_query(memory, app)
    before = copy.deepcopy(memory.vector_store.docs)
    client = TestClient(server.app)
    assert client.post("/api/apps/" + app, json={}).status_code == 400
    assert memory.vector_store.docs == before
    payload = {**server.store.list(app)["items"][0]}
    payload.pop("id")
    response = client.post("/api/apps/" + app, json=payload)
    assert response.status_code == 200
    assert query not in memory.vector_store.docs
    assert memory.knowledge_index.get_by_id(query)["status"] == "deprecated"


def test_simulated_incoming_message_retires_queries(server, memory):
    from fastapi.testclient import TestClient

    server.pipeline = AgentPipeline(LLM(), server.store, lambda: {}, memory=memory)
    query = app_query(memory, "messages")
    response = TestClient(server.app).post("/api/phone/send-incoming-message",
        json={"contact": "Studio manager", "body": "The kiln booking is confirmed"})
    assert response.status_code == 200
    assert query not in memory.vector_store.docs


@pytest.mark.parametrize("tool,args", MUTATIONS)
def test_direct_tool_callers_share_the_same_retirement_boundary(memory, tmp_path, tool, args):
    store = PhoneStore(tmp_path / "phone.db")
    app = REGISTRY[tool]["app"]
    assert store.create(app, {**store.list(app)["items"][0], "id": "target"})["ok"]
    pipe = mutation_pipeline(store, memory, tool, args)
    query = app_query(memory, app)
    # Proposals, reply loops and other callers invoke these functions directly.
    assert pipe.tools[tool](**args)["ok"]
    assert query not in memory.vector_store.docs


def test_expiry_sweep_retires_hashes_reconciles_orphans_and_allows_identical_reobservation(memory, tmp_path):
    text = "Workshop seats available"
    expired = add(memory, text, volatile(hours=-1)).affected_ids[0]
    fresh = add(memory, "Compiler support available", volatile("web", "release", hours=2)).affected_ids[0]
    durable = add(memory, "Enjoys printmaking", {"tier": "durable", "expires_at": phone_clock.iso()}).affected_ids[0]
    orphan = add(memory, "Legacy deleted snapshot", volatile("messages", "old")).affected_ids[0]
    memory.vector_store.docs.pop(orphan)
    idle = IdlePipeline(None, PhoneStore(tmp_path / "phone.db"), SimpleNamespace(memory=memory), lambda: {}, lambda n: None)
    assert idle._sweep_expired() == 1
    assert set(memory.vector_store.docs) == {fresh, durable}
    assert all(memory.knowledge_index.get_by_id(i)["status"] == "deprecated" for i in [expired, orphan])
    assert add(memory, text, volatile()).action == UpdateAction.ADDED
    assert memory.knowledge_index.get_by_id(durable)["status"] == "active"
    assert idle._sweep_expired() == 0


def test_failed_sweep_reads_or_deletes_do_not_retire_live_hashes(memory):
    ident = add(memory, "A rehearsal time", volatile(hours=-1)).affected_ids[0]
    memory.vector_store.fail_delete = True
    assert retire_volatile(memory, now=phone_clock.now()) == 0
    assert memory.knowledge_index.get_by_id(ident)["status"] == "active"
    memory.vector_store.fail_read = True
    with pytest.raises(RuntimeError):
        retire_volatile(memory, now=phone_clock.now())
    assert memory.knowledge_index.get_by_id(ident)["status"] == "active"


def test_hash_fast_path_repairs_an_old_orphan_without_waiting_for_idle(memory):
    ident = add(memory, "Legacy durable record").affected_ids[0]
    memory.vector_store.docs.pop(ident)
    result = add(memory, "Legacy durable record")
    assert result.success and result.action == UpdateAction.ADDED
    assert memory.knowledge_index.get_by_id(ident)["status"] == "deprecated"


def test_failed_hash_backing_read_never_retires_a_durable_record(memory):
    ident = add(memory, "Keeps a weekly sketchbook").affected_ids[0]
    before = copy.deepcopy(memory.vector_store.docs)
    memory.vector_store.fail_read = True
    assert not add(memory, "Keeps a weekly sketchbook").success
    assert memory.knowledge_index.get_by_id(ident)["status"] == "active"
    assert memory.vector_store.docs == before


def test_sweep_repairs_vector_only_orphan_and_handles_legacy_naive_expiry(memory):
    ident = add(memory, "Existing vector", volatile("notes", "sketch")).affected_ids[0]
    memory.knowledge_index.delete(ident)
    assert retire_volatile(memory, now=phone_clock.now()) == 0
    assert memory.knowledge_index.get_by_id(ident)["status"] == "active"
    memory.vector_store.docs[ident]["metadata"]["expires_at"] = (phone_clock.now() - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    assert retire_volatile(memory, now=phone_clock.now()) == 1
    assert memory.knowledge_index.get_by_id(ident)["status"] == "deprecated"


def test_legacy_volatile_without_idempotency_key_refreshes_exact_repeat(memory):
    meta = volatile("notes", "sketch")
    meta.pop("idempotency_key")
    ident = add(memory, "Workshop address", meta).affected_ids[0]
    meta["expires_at"] = (phone_clock.now() + timedelta(hours=3)).isoformat()
    assert add(memory, "Workshop address", meta).action == UpdateAction.REPLACED
    assert list(memory.vector_store.docs) == [ident]
    assert memory.vector_store.docs[ident]["metadata"]["expires_at"] == meta["expires_at"]


@pytest.mark.parametrize("app,tool", [("calendar", "calendar_get_events"), ("alarm", "alarm_get")])
def test_new_snapshot_adopts_legacy_item_identity_without_duplicate_on_rewording(memory, app, tool):
    ident = add(memory, "Original workshop schedule", volatile(app, "item7")).affected_ids[0]
    output = write(memory, [{"text": "The workshop schedule was refreshed", "tier": "volatile", "id": "item7"}],
                   [{"ok": True, "tool": tool, "items": [{"id": "item7"}]}])
    assert output["saved"] == ["volatile"]
    assert list(memory.vector_store.docs) == [ident]
    assert memory.vector_store.docs[ident]["content"] == "The workshop schedule was refreshed"


@pytest.mark.parametrize("merge", [False, True])
def test_replace_preserves_lifecycle_metadata_privacy_and_source_refs(memory, merge):
    old_meta = volatile("messages", "choir", data_class="private", custom="retained")
    ident = add(memory, "Rehearsal details", old_meta).affected_ids[0]
    old = memory.vector_store.get_knowledge_by_id(ident)
    result = memory.agent._do_replace(old, "New rehearsal details", "New rehearsal details", "Music", "public", "New", "newhash",
                                     is_merge=merge, metadata={"data_class": "public"})
    assert result.success
    meta = memory.vector_store.docs[ident]["metadata"]
    for key in ["tier", "expires_at", "app", "source_id", "idempotency_key", "custom"]:
        assert meta[key] == old_meta[key]
    assert meta["data_class"] == "private"
    assert any(r["source_id"] == "choir" for r in source_refs(meta))
    assert "expires_at" not in combine_metadata({"tier": "durable"}, {"data_class": "public"}, merge=merge)


def test_explicit_merge_keeps_earliest_expiry_all_sources_and_durable_inputs(memory):
    first = add(memory, "The class starts at 10", volatile("calendar", "class", hours=1, data_class="private")).affected_ids[0]
    second = add(memory, "The class has space", volatile("web", "booking", hours=3, data_class="public")).affected_ids[0]
    durable = add(memory, "Likes small art classes", {"tier": "durable"}).affected_ids[0]
    early = memory.vector_store.docs[first]["metadata"]["expires_at"]
    result = memory.submit_update(MemoryUpdateRequest(UpdateType.MERGE_KNOWLEDGE, "test", "tester",
        {"source_ids": [first, second, durable], "merged_content": "A suitable class is available at 10"}))
    assert result.success
    meta = memory.vector_store.docs[result.affected_ids[0]]["metadata"]
    assert meta["tier"] == "volatile" and meta["expires_at"] == early and meta["data_class"] == "private"
    assert {r["source_id"] for r in source_refs(meta)} == {"class", "booking"}
    assert retire_volatile(memory, app="web", source_id="booking") == 2
    assert durable in memory.vector_store.docs and memory.knowledge_index.get_by_id(durable)["status"] == "active"


def test_refresh_extends_expiry_but_semantic_merge_uses_earliest():
    first, later = volatile(hours=1), volatile(hours=4)
    assert combine_metadata(first, later)["expires_at"] == later["expires_at"]
    assert combine_metadata(first, later, merge=True)["expires_at"] == first["expires_at"]


def test_durable_merge_has_no_new_expiry_and_retains_original_stored_records(memory):
    first = add(memory, "Studies botanical illustration", {"tier": "durable", "data_class": "private"}).affected_ids[0]
    second = add(memory, "Practices watercolor every week", {"tier": "durable", "data_class": "public"}).affected_ids[0]
    result = memory.submit_update(MemoryUpdateRequest(UpdateType.MERGE_KNOWLEDGE, "test", "tester",
        {"source_ids": [first, second], "merged_content": "Studies plants through weekly watercolor practice"}))
    assert result.success
    assert first in memory.vector_store.docs and second in memory.vector_store.docs
    meta = memory.vector_store.docs[result.affected_ids[0]]["metadata"]
    assert meta["tier"] == "durable" and "expires_at" not in meta and meta["data_class"] == "private"
    assert retire_volatile(memory, now=phone_clock.now() + timedelta(days=365)) == 0
    assert len(memory.vector_store.docs) == 3


def test_volatile_similarity_never_replaces_durable_or_other_sources(memory):
    durable = add(memory, "Prefers evening music practice").affected_ids[0]
    memory.llm.strategy = "replace"
    memory.vector_store.similar = [{**memory.vector_store.docs[durable], "distance": 0}]
    assert add(memory, "Tonight rehearsal begins at 8", volatile("messages", "choir")).action == UpdateAction.ADDED
    assert memory.vector_store.docs[durable]["content"] == "Prefers evening music practice"


def test_refresh_failure_is_reported_without_changing_index_or_adding_duplicate(memory):
    meta = volatile("messages", "rehearsal")
    ident = add(memory, "Rehearsal at noon", meta).affected_ids[0]
    before = memory.knowledge_index.get_by_id(ident)
    memory.vector_store.fail_update = True
    result = add(memory, "Rehearsal at two", meta)
    assert not result.success and len(memory.vector_store.docs) == 1
    assert memory.knowledge_index.get_by_id(ident) == before
    assert memory.vector_store.docs[ident]["content"] == "Rehearsal at noon"


def test_writer_and_idle_report_surface_failed_update_results(memory, tmp_path):
    def reject(request):
        return SimpleNamespace(success=False, message="embedding unavailable")
    memory.submit_update = reject
    result = write(memory, [{"text": "Museum tickets available", "tier": "volatile"}],
                   [{"ok": True, "tool": "web_search", "args": {"query": "museum tickets"}}])
    assert result["saved"] == [] and any("embedding unavailable" in e for e in result["errors"])
    tools = {"notes_get": lambda **kw: {"ok": True, "notes": [{"id": "n2", "title": "Practice schedule"}]}}
    executor = PrefetchExecutor(tools, memory, PhoneStore(tmp_path / "phone.db"))
    result = executor.run({"tool": "notes_get", "kind": "read", "topic": "Practice", "args": {}})
    assert result["report"]["memory_saved"] is False
    assert "embedding unavailable" in result["report"]["memory_error"]
    assert not memory.vector_store.docs


def test_idle_repeated_app_reads_refresh_one_snapshot(memory, tmp_path):
    tools = {"notes_get": lambda **kw: {"ok": True, "notes": [{"id": "n2", "title": "Practice schedule"}]}}
    executor = PrefetchExecutor(tools, memory, PhoneStore(tmp_path / "phone.db"))
    for i in range(4):
        report = executor.run({"tool": "notes_get", "kind": "read", "topic": "Practice", "args": {}})["report"]
        assert report["memory_saved"] is True
    assert len(memory.vector_store.docs) == 1
    assert retire_volatile(memory, app="notes", source_id="n2") == 1


def test_idle_repeated_search_with_changing_urls_refreshes_one_report(memory, tmp_path):
    memory.get_user_profile = lambda: None
    calls = []

    def search(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "results": [{"url": "https://example.test/edition/" + str(len(calls)),
                                          "title": "Current telescope availability", "snippet": "In stock"}]}

    executor = PrefetchExecutor({"web_search": search}, memory, PhoneStore(tmp_path / "phone.db"), LLM())
    candidate = {"tool": "web_search", "kind": "search", "topic": "Telescope stock",
                 "query": "telescope availability", "args": {"query": "telescope availability"}}
    for i in range(4):
        assert executor.run(candidate)["report"]["memory_saved"] is True
    assert len(memory.vector_store.docs) == 1
    candidate["args"] = {"query": "ceramics studio availability"}
    candidate["query"] = "ceramics studio availability"
    assert executor.run(candidate)["report"]["memory_saved"] is True
    assert len(memory.vector_store.docs) == 2


def test_real_chroma_update_embedding_failure_preserves_document_and_propagates(tmp_path):
    from chromadb.utils.embedding_functions import EmbeddingFunction

    class FakeEmbedding(EmbeddingFunction):
        fail = False

        def __init__(self):
            pass

        def __call__(self, input):
            if self.fail:
                raise RuntimeError("offline embedding failure")
            return [[0.1, 0.2, 0.3] for _ in input]

    embedding = FakeEmbedding()
    vector = VectorStore("tester", StorageConfig(data_dir=tmp_path), embedding_function=embedding)
    vector.add_knowledge("doc", "Old workshop details", {"tier": "durable"})
    embedding.fail = True
    with pytest.raises(Exception, match="offline embedding failure"):
        vector.update("doc", "New workshop details", {"tier": "durable"}, "knowledge")
    assert vector.get_knowledge_by_id("doc")["content"] == "Old workshop details"
    embedding.fail = False
    assert vector.update("doc", "New workshop details", {"tier": "durable"}, "knowledge")
    assert vector.get_knowledge_by_id("doc")["content"] == "New workshop details"
    with pytest.raises(ValueError, match="Unknown collection"):
        vector.update("doc", "Ignored", {}, "typo")
