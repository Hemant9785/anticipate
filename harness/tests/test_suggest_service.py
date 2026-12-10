"""Offline sidecar, lifecycle and HTTP contracts."""
import asyncio
import importlib
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from harness.agent import hooks
from harness.agent.llm import LLMCoordinator
from harness.agent.pipeline import AgentPipeline
from harness.apps.store import PhoneStore
from harness.suggest.service import SuggestService
from harness.suggest.retrieval import CapabilityIndex
from harness.suggest.state import SuggestState, TABLES
from harness.tests.suggest_fakes import CATALOG, VERDICT, Embeddings, FakeLLM


def make_service(tmp_path, *, settings=None, store=None, llm=None):
    store = store or PhoneStore(tmp_path / "phone.db")
    embed = Embeddings()
    index = CapabilityIndex(embed, CATALOG, tmp_path / "index.json", "fake")
    service = SuggestService(store, lambda: settings or {}, llm=llm or FakeLLM(), index=index,
        embed_fn=embed, get_context=lambda topic: {"user_profile": "Profile", "recent": ["Earlier"]})
    return service, embed


def emitter(events):
    async def emit(event): events.append(event)
    return emit


async def ask(service, query="Current", turn="t", result=None):
    events = []
    await service.on_topic(result or {"is_returning_topic": True, "returning_topic_name": "Topic"},
                           query, turn, emitter(events))
    return events


async def ready(service):
    await ask(service, result={"new_topic": "Topic"})
    assert await ask(service) == []
    return (await ask(service))[0]["suggestion"]


def test_topic_threshold_resets_and_context_only_when_due(tmp_path):
    service, embed = make_service(tmp_path)
    async def scenario():
        suggestion = await ready(service)
        assert suggestion["source"] == "topic" and suggestion["topic"] == "Topic"
        assert suggestion["capability_names"] == ["Available", "Planned"]
        assert suggestion["reason"] == VERDICT["pattern"]
        assert len(service.llm.calls) == 1
        assert "Earlier" in service.llm.calls[0][0]["content"]
        assert await ask(service, result={"is_same_topic": True}) == []
        assert await ask(service) == []
        assert await ask(service) == []  # cooldown gates the verdict
        assert len(service.llm.calls) == 2
        assert service.topics.observe({"is_same_topic": True}, "Topic")["count"] == 0
    asyncio.run(scenario())


def test_feedback_accept_mute_clear_and_withdraw(tmp_path):
    service, _ = make_service(tmp_path, settings={"suggest_cooldown_messages": 0})
    async def scenario():
        suggestion = await ready(service)
        accepted = service.accept(suggestion["id"])
        assert not accepted["executable"] and accepted["note"]
        assert accepted["message"].endswith("Task: " + VERDICT["agent_prompt"])
        service.feedback(suggestion["id"], "dislike")
        assert service.muted()[0]["key"] == "a+b"
        assert await ask(service) == [] and await ask(service) == []
        assert service.unmute("a+b")
        events = []
        await service.on_turn_finished("t", ["notes_get"], emitter(events))
        assert events == [{"type": "suggestion_withdraw", "id": suggestion["id"]}]
        service.clear()
        assert service.muted() == [] and service.log() == {"suggestions": [], "clusters": [], "feedback": []}
        assert service._shown == {}
        with service.state.store._conn() as db:
            assert all(db.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] == 0 for t in (*TABLES, "suggest_topics"))
    asyncio.run(scenario())


def test_disabled_and_invalid_judge(tmp_path):
    service, embed = make_service(tmp_path, settings={"suggest_enabled": False})
    assert asyncio.run(ask(service)) == [] and embed.calls == []
    service, _ = make_service(tmp_path, llm=FakeLLM({"bad": True}))
    async def scenario():
        await ask(service, result={"new_topic": "Topic"})
        await ask(service)
        assert await ask(service) == []
        assert service.log()["suggestions"][0]["invalid"]
    asyncio.run(scenario())


def test_clear_invalidates_inflight_judge(tmp_path):
    entered, release = threading.Event(), threading.Event()
    class Slow(FakeLLM):
        def chat_json(self, messages, **kwargs):
            entered.set()
            assert release.wait(5)
            return super().chat_json(messages, **kwargs)
    service, _ = make_service(tmp_path, llm=Slow())
    async def scenario():
        await ask(service, result={"new_topic": "Topic"})
        await ask(service)
        task = asyncio.create_task(ask(service))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            service.clear()
        finally:
            release.set()
        assert await task == [] and service.log()["suggestions"] == []
    asyncio.run(scenario())


@pytest.fixture
def server(tmp_path, monkeypatch):
    # Import the actual routes with all storage and memory initialization isolated.
    import harness.apps.store as store_module
    import harness.agent.idle as idle_module
    store = PhoneStore(tmp_path / "routes.db")
    monkeypatch.setattr(store_module, "PhoneStore", lambda *_: store)
    monkeypatch.setattr(AgentPipeline, "_make_memory", lambda _: None)
    for name in ("_store", "_llm", "_notify", "_idle", "_memory"):
        monkeypatch.setattr(hooks, name, getattr(hooks, name))
    monkeypatch.setattr(idle_module, "_clock_janitor", idle_module._clock_janitor)
    module = importlib.import_module("harness.server")
    monkeypatch.setattr(module, "store", store)
    monkeypatch.setattr(module, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(module, "pipeline", SimpleNamespace(memory=None))
    monkeypatch.setattr(module, "llm_coordinator", LLMCoordinator())
    monkeypatch.setattr(module, "ollama_status", lambda: {"reachable": False})
    hooks.configure(store, None)
    service, _ = make_service(tmp_path, store=store)
    monkeypatch.setattr(module, "suggest", service)
    yield module


def test_accept_feedback_and_settings_routes(server):
    suggestion = asyncio.run(ready(server.suggest))
    with TestClient(server.app) as client:
        url = "/api/suggestions/" + suggestion["id"]
        result = client.post(url + "/accept").json()
        assert result["ok"] and not result["executable"] and result["note"]
        available = {**suggestion, "id": "available", "key": "a", "capabilities": ["a"]}
        result = client.post("/api/suggestions/available/accept", json={"suggestion": available}).json()
        assert result["executable"] and result["note"] is None
        assert client.post("/api/suggestions/bad/accept").status_code == 400
        assert client.post(url + "/feedback", json={"value": "dislike"}).json() == {"ok": True}
        assert client.get("/api/suggestions/muted").json()["items"][0]["key"] == "a+b"
        assert client.delete("/api/suggestions/muted/a%2Bb").json() == {"ok": True}
        assert client.get("/api/suggestions/log").json()["feedback"]
        for key, values in {"suggest_topic_returns": [0, True, "2", 1.2], "suggest_top_k": [0, 11, True, "4"]}.items():
            for value in values:
                assert client.put("/api/settings", json={key: value}).status_code == 400
        assert client.put("/api/settings", json={"suggest_topic_returns": 3, "suggest_top_k": 5}).status_code == 200
        assert client.put("/api/settings", json={"suggest_enabled": "false"}).status_code == 400


@pytest.mark.parametrize("scope", ["fresh", "agent_state", "phone_seed", "phone_empty", "reset"])
def test_clear_routes(server, scope):
    suggestion = asyncio.run(ready(server.suggest))
    server.suggest.feedback(suggestion["id"], "dislike")
    with TestClient(server.app) as client:
        response = client.post("/api/reset") if scope == "reset" else client.post("/api/data/clear", json={"scopes": [scope]})
        assert response.status_code == 200
        assert server.suggest.muted() == [] and server.suggest.log()["suggestions"] == []
        assert server.suggest._shown == {}


def test_settle_cancels_slow_judge_without_waiting(server, tmp_path):
    entered, release = threading.Event(), threading.Event()
    class Slow(FakeLLM):
        def chat_json(self, messages, **kwargs):
            entered.set()
            assert release.wait(5)
            return super().chat_json(messages, **kwargs)
    service, _ = make_service(tmp_path, llm=Slow())
    async def scenario():
        await ask(service, result={"new_topic": "Topic"})
        await ask(service)
        task = asyncio.create_task(ask(service))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            await asyncio.wait_for(server._settle_suggestion(task), 0.2)
            assert task.cancelled() and service.log()["suggestions"] == []
        finally:
            release.set()
    asyncio.run(scenario())


def test_hook_runs_during_reply_and_failure_is_isolated(server, monkeypatch):
    events = []
    class Pipeline:
        memory = None
        async def run(self, query, session_id, emit, confirm, on_topic=None):
            await on_topic({"new_topic": "Topic"}, query)
            await emit({"type": "final", "answer": "unchanged"})
            return {"answer": "unchanged", "tools_used": [], "trace": []}
    monkeypatch.setattr(server, "pipeline", Pipeline())
    async def scenario():
        async def topic(result, query): events.append((result, query))
        async def confirm(_): return {"decision": "reject"}
        result = await server._run_chat_pipeline("Current", "s", emitter(events), confirm, topic)
        assert result["answer"] == "unchanged"
    asyncio.run(scenario())
    assert events[0] == ({"new_topic": "Topic"}, "Current") and events[1]["type"] == "final"


@pytest.mark.parametrize("fails", [False, True])
def test_real_pipeline_topic_hook_precedes_gate_and_is_isolated(tmp_path, monkeypatch, fails):
    from harness.agent import stages
    from harness.tests.test_pipeline import FakeLLM as PipelineLLM, FakeMemory
    monkeypatch.setattr(hooks, "on_turn_start", lambda _: [])
    monkeypatch.setattr(hooks, "on_turn_end", lambda **_: None)
    seen = []
    def gate(*args):
        assert seen and seen[0][1] == "Current"
        return {"answerable": True}
    monkeypatch.setattr(stages.Gate, "run", gate)
    memory = FakeMemory()
    memory.get_user_profile = lambda: SimpleNamespace(to_prompt_text=lambda: "Profile")
    pipe = AgentPipeline(PipelineLLM(), PhoneStore(tmp_path / "hook.db"), lambda: {}, memory=memory)
    async def hook(topic, query):
        seen.append((topic, query))
        if fails: raise RuntimeError("sidecar failed")
    result = asyncio.run(pipe.run("Current", on_topic=hook))
    assert result["answer"] and seen[0][0]["is_same_topic"]


def test_queued_judge_checks_cancellation_before_model_call(server, tmp_path):
    entered, release = threading.Event(), threading.Event()
    calls = []
    class Queued:
        def chat_json(self, messages, before_call=None):
            entered.set()
            assert release.wait(5)
            try:
                before_call()
            finally:
                calls.append("checked")
            calls.append("model")
            return VERDICT
    service, _ = make_service(tmp_path, llm=Queued())
    async def scenario():
        await ask(service, result={"new_topic": "Topic"})
        await ask(service)
        task = asyncio.create_task(ask(service))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            await server._settle_suggestion(task)
        finally:
            release.set()
    asyncio.run(scenario())
    assert calls == ["checked"]


def test_context_from_memory_contains_only_user_messages(server, monkeypatch):
    message = lambda role, content: SimpleNamespace(role=role, content=content)
    memory = SimpleNamespace(current_topic="Topic", current_messages=[message("user", "Current earlier")],
        get_user_profile=lambda: SimpleNamespace(to_prompt_text=lambda: "Profile"),
        get_conversation=lambda topic: SimpleNamespace(messages=[message("user", "Saved earlier"), message("assistant", "Reply")]))
    monkeypatch.setattr(server, "pipeline", SimpleNamespace(memory=memory))
    assert server._suggest_context("Topic") == {"user_profile": "Profile", "recent": ["Saved earlier", "Current earlier"]}
