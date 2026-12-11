"""Batch 5 regressions: real SQLite/routes and scripted model responses, no Ollama."""
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from harness.agent import hooks
from harness.agent.loops import create_loop, put, rows
from harness.agent.watcher import on_incoming_message
from harness.apps.store import PhoneStore, make_tools
from harness.clock import phone_clock
from harness.tests.test_suggest_service import server  # isolated server fixture


class Model:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def chat_json(self, messages, **kwargs):
        self.calls.append(messages)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def store(tmp_path):
    return PhoneStore(tmp_path / "loops.db")


def legacy_loop(store, topic="Ceramics workshop"):
    # Old records have neither reply_message_ids nor resolved/requires_reply.
    item = {"id": "loop", "contact": "Alex", "sent_message": "Can you join the workshop",
            "source_query": "Invite Alex to the workshop", "intent": "Will Alex attend?",
            "topic": topic, "status": "open", "created_at": phone_clock.iso()}
    put(store, "open_loops", item)
    return item


def reply(store, model, body="I can attend", ident="reply", **changes):
    return on_incoming_message(store, model, {"id": ident, "contact": "Alex",
        "direction": "incoming", "body": body, **changes})


def classify(outcome="yes", resolved=True, extracted=None):
    return {"outcome": outcome, "resolved": resolved, "detail": "Contact answered",
            "extracted": extracted or {}}


def proposal(store, kind="note", ident="proposal", **changes):
    payloads = {
        "note": {"title": "Choir rehearsal", "body": "Use the smaller hall"},
        "reminder": {"text": "Return telescope", "due_datetime": "2027-05-01T14:15"},
        "calendar_event": {"title": "Museum visit", "date": "2027-04-12", "start_time": "11:45"},
        "message_draft": {"to": "Alex", "body": "Which studio is available"},
    }
    item = {"id": ident, "loop_id": "loop", "kind": kind, "payload": payloads[kind],
            "summary": "Review suggestion", "status": "proposed", "legacy_extension": "caf\u00e9", **changes}
    put(store, "proposed_artifacts", item)
    return item


def endpoint(kind, ident="proposal"):
    return f"/api/proposed/{ident}/" + ("send-confirmed" if kind == "message_draft" else "accept")


@pytest.mark.parametrize("confirmed", [True, False, "true", None])
def test_specific_send_route_and_explicit_confirmation(server, monkeypatch, confirmed):
    draft = proposal(server.store, "message_draft")
    calls = []
    monkeypatch.setattr(server.pipeline, "tools", {"messages_send": lambda **kw: calls.append(kw) or {"ok": True}}, raising=False)
    client = TestClient(server.app)
    result = client.post(endpoint("message_draft"), json={"confirmed": confirmed})
    assert result.status_code == (200 if confirmed is True else 400)
    assert calls == ([draft["payload"]] if confirmed is True else [])
    assert rows(server.store, "proposed_artifacts")[0]["status"] == ("accepted" if confirmed is True else "proposed")


def test_generic_actions_and_wrong_kind_cannot_send(server, monkeypatch):
    item = proposal(server.store, "message_draft")
    monkeypatch.setattr(server.pipeline, "tools", {}, raising=False)
    client = TestClient(server.app)
    assert client.post(endpoint("note"), json={}).json()["requires_confirmation"] is True
    assert rows(server.store, "proposed_artifacts")[0] == item
    assert client.post("/api/proposed/proposal/unknown", json={}).status_code == 400
    proposal(server.store, "note")
    assert client.post(endpoint("message_draft"), json={"confirmed": True}).status_code == 400
    assert client.post("/api/proposed/missing/send-confirmed", json={"confirmed": True}).status_code == 404


@pytest.mark.parametrize("kind,tool", [("note", "notes_create"), ("reminder", "reminder_create"),
    ("calendar_event", "calendar_create_event"), ("message_draft", "messages_send")])
def test_concurrent_acceptance_executes_once_and_blocks_edits(server, monkeypatch, kind, tool):
    item = proposal(server.store, kind)
    entered, release = Event(), Event()
    calls = []

    def execute(**payload):
        calls.append(payload)
        entered.set()
        assert release.wait(5), "test must release tool"
        return {"ok": True}

    monkeypatch.setattr(server.pipeline, "tools", {tool: execute}, raising=False)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(lambda: TestClient(server.app).post(endpoint(kind), json={"confirmed": True}))
        try:
            assert entered.wait(5)
            client = TestClient(server.app)
            assert client.post(endpoint(kind), json={"confirmed": True}).status_code == 409
            assert client.post("/api/proposed/proposal/edit", json={"payload": {}}).status_code == 409
            assert client.post("/api/proposed/proposal/dismiss", json={}).status_code == 409
            # A different proposal remains editable while the first tool runs.
            proposal(server.store, "note", "other")
            assert client.post("/api/proposed/other/edit", json={"payload": {"title": "New"}}).status_code == 200
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 200
    assert calls == [item["payload"]]
    assert TestClient(server.app).post(endpoint(kind), json={"confirmed": True}).status_code == 409


@pytest.mark.parametrize("kind,tool", [("note", "notes_create"), ("message_draft", "messages_send")])
@pytest.mark.parametrize("raises", [False, True])
def test_failed_execution_restores_exact_legacy_record_for_retry(server, monkeypatch, kind, tool, raises):
    item = proposal(server.store, kind)
    legacy_loop(server.store)
    calls = []

    def execute(**payload):
        calls.append(payload)
        if len(calls) == 1:
            if raises:
                raise RuntimeError("temporarily unavailable")
            return {"ok": False, "error": "temporarily unavailable"}
        return {"ok": True}

    monkeypatch.setattr(server.pipeline, "tools", {tool: execute}, raising=False)
    client = TestClient(server.app, raise_server_exceptions=False)
    assert client.post(endpoint(kind), json={"confirmed": True}).status_code == (500 if raises else 400)
    assert rows(server.store, "proposed_artifacts")[0] == item
    assert rows(server.store, "open_loops")[0]["status"] == "open"
    assert client.post(endpoint(kind), json={"confirmed": True}).status_code == 200
    assert len(calls) == 2


@pytest.mark.parametrize("body,outcome,topic", [
    ("I might be able to help", "maybe", "Food bank shift"),
    ("Which lens do you need", "question", "Telescope loan"),
    ("Yes, if the delivery arrives", "yes", "Pottery firing"),
])
def test_unsettled_reply_then_definitive_reply_is_processed(store, body, outcome, topic):
    legacy_loop(store, topic)
    model = Model(classify(outcome, False), classify("no", True))
    draft = reply(store, model, body)[0]
    assert draft["kind"] == "message_draft"
    assert rows(store, "open_loops")[0]["status"] == "open"
    assert reply(store, model, body) == []  # duplicate unresolved input does not stage again
    assert len(model.calls) == 1
    final = reply(store, model, "I cannot commit", "later")[0]
    assert final["kind"] == "note"
    assert rows(store, "open_loops")[0]["status"] == "replied"
    context = json.loads(model.calls[1][1]["content"])
    assert context["previous_reply"] == body and context["previous_classification"]["resolved"] is False
    assert reply(store, model, "a duplicate final answer", "last") == []
    assert len(model.calls) == 2  # one existing classifier call per fresh reply


@pytest.mark.parametrize("response", [classify("unrelated", False), classify("unrelated", True), {}, [], RuntimeError("offline"),
    {"outcome": "yes", "resolved": "true"}, {"outcome": "yes"},
    {"outcome": "invalid", "resolved": True}])
def test_unrelated_missing_or_invalid_judgment_never_resolves(store, response):
    legacy_loop(store)
    model = Model(response)
    made = reply(store, model, "Yes! Sure, okay, I am in.")
    assert rows(store, "open_loops")[0]["status"] == "open"
    assert all(a["kind"] == "message_draft" for a in made)
    assert len(model.calls) == 1


@pytest.mark.parametrize("changes", [{"direction": "outgoing"}, {"contact": "Someone else"}])
def test_nonmatching_messages_do_not_classify_or_change_loop(store, changes):
    original = legacy_loop(store)
    model = Model()
    assert reply(store, model, **changes) == []
    assert rows(store, "open_loops")[0] == original and model.calls == []


def test_sending_clarification_leaves_loop_waiting_for_later_answer(server, monkeypatch):
    legacy_loop(server.store)
    draft = reply(server.store, Model(classify("question", False)), "Which gallery")[0]
    monkeypatch.setattr(server.pipeline, "tools", make_tools(server.store), raising=False)
    response = TestClient(server.app).post(endpoint("message_draft", draft["id"]), json={"confirmed": True})
    assert response.status_code == 200
    assert rows(server.store, "open_loops")[0]["status"] == "open"
    assert reply(server.store, Model(classify("yes", True)), "I will attend", "final")[0]["kind"] == "calendar_event"


@pytest.mark.parametrize("body,requires", [
    ("Please confirm the rehearsal slot", True),
    ("The question mark on the sign is blue? Thanks for the update!", False),
    ("Can you lend the microscope", True),
    ("The microscope is back in the cabinet", False),
    ("Please send the access code", True),
    ("Received, thank you", False),
])
def test_existing_intent_call_decides_whether_a_reply_is_awaited(store, body, requires):
    model = Model({"requires_reply": requires, "intent": "A requested answer"})
    loop = create_loop(store, model, "Sam", {"id": "sent", "body": body}, "User request")
    assert bool(loop) is requires
    assert len(rows(store, "open_loops")) == int(requires)
    assert len(model.calls) == 1


@pytest.mark.parametrize("response", [{"intent": "legacy output"}, {"requires_reply": "true", "intent": "x"},
    {"requires_reply": True, "intent": []}, {"requires_reply": True, "intent": " "}, [], RuntimeError("offline")])
def test_invalid_intent_does_not_fabricate_a_loop(store, response):
    model = Model(response)
    assert create_loop(store, model, "Sam", {"body": "Please answer!"}, "request") is None
    assert rows(store, "open_loops") == [] and len(model.calls) == 1


@pytest.mark.parametrize("requires", [True, False])
def test_turn_hook_writes_waiting_memory_only_for_actual_loops(store, monkeypatch, requires):
    class Memory:
        def __init__(self):self.facts = []
        def add_facts(self, facts, **kwargs):self.facts.extend(facts)

    for name in ("_store", "_llm", "_notify", "_idle", "_memory"):
        monkeypatch.setattr(hooks, name, getattr(hooks, name))
    memory = Memory()
    model = Model({"requires_reply": requires, "intent": "Availability"})
    hooks.configure(store, model, memory=memory)
    hooks.on_turn_end(query="Send lab status", trace=[{"stage": "Executor",
        "input": {"step": {"tool": "messages_send"}}, "output": {"ok": True,
        "item": {"id": "sent", "contact": "Sam", "body": "Lab is ready"}}}])
    assert bool(memory.facts) is requires
    assert len(model.calls) == 1


@pytest.mark.parametrize("topic,extracted,expected", [
    ("Printmaking", {}, ("", "", "")),
    ("Observatory", {"date": "2020-02-29"}, ("2020-02-29", "", "")),
    ("Museum", {"date": "2030-03-17", "time": "15:35", "end_time": "16:40"}, ("2030-03-17", "15:35", "16:40")),
    ("Choir", {"date": "December 12", "time": "evening"}, ("", "", "")),
    ("Workshop", {"date": "2027-02-29", "time": "25:30", "end_time": 8}, ("", "", "")),
])
def test_calendar_uses_structured_supported_fields_without_invention(store, monkeypatch, topic, extracted, expected):
    monkeypatch.setattr(phone_clock, "now", lambda: datetime(2028, 6, 15, 12))
    loop = legacy_loop(store, topic)
    loop["source_query"] = "Old date 2001-01-01; revised details are in the conversation"
    put(store, "open_loops", loop)
    model = Model(classify(extracted=extracted))
    payload = reply(store, model)[0]["payload"]
    assert (payload["date"], payload["start_time"], payload["end_time"]) == expected
    assert json.loads(model.calls[0][1]["content"])["source_query"] == loop["source_query"]
    assert len(model.calls) == 1


@pytest.mark.parametrize("missing", ["date", "start_time"])
def test_calendar_accept_requires_user_to_fill_missing_fields(server, monkeypatch, missing):
    item = proposal(server.store, "calendar_event")
    item["payload"][missing] = ""
    put(server.store, "proposed_artifacts", item)
    monkeypatch.setattr(server.pipeline, "tools", make_tools(server.store), raising=False)
    client = TestClient(server.app)
    assert client.post(endpoint("calendar_event"), json={}).status_code == 400
    assert rows(server.store, "proposed_artifacts")[0] == item
    item["payload"][missing] = "2020-02-29" if missing == "date" else "16:25"
    assert client.post("/api/proposed/proposal/edit", json={"payload": item["payload"]}).status_code == 200
    result = client.post(endpoint("calendar_event"), json={})
    assert result.status_code == 200
    assert result.json()["result"]["item"][missing] == item["payload"][missing]


def test_calendar_proposal_ui_shows_and_edits_missing_fields():
    subprocess.run(["node", "harness/tests/proposal_ui_test.js"],
        cwd=Path(__file__).resolve().parents[2], check=True, timeout=10)
