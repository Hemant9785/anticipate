"""Offline sidecar, lifecycle and HTTP contracts."""
import asyncio
import importlib
import json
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
    await service.after_reply(result or {"is_returning_topic": True, "returning_topic_name": "Topic"},
                           query, turn, emitter(events), "Topic", "Reply", ["notes_get"])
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
        assert service.topics.observe({"is_same_topic": True}, "Topic")["count"] == 2
    asyncio.run(scenario())


def test_feedback_accept_mute_clear(tmp_path):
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
        service.clear()
        assert service.muted() == [] and service.log() == {"suggestions": [], "clusters": [], "feedback": []}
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
    with store._conn() as db:
        db.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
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
        for key, values in {"suggest_topic_followups": [0, True, "2", 1.2], "suggest_reply_max_chars": [0, True, "4", 1.2], "suggest_top_k": [0, 11, True, "4"]}.items():
            for value in values:
                assert client.put("/api/settings", json={key: value}).status_code == 400
        assert client.put("/api/settings", json={"suggest_topic_followups": 3, "suggest_top_k": 5}).status_code == 200
        assert client.put("/api/settings", json={"suggest_enabled": "false"}).status_code == 400


def test_renamed_setting_preserves_saved_value(server):
    server.SETTINGS_PATH.write_text(json.dumps({"suggest_topic_returns": 3}), encoding="utf-8")
    settings = server.load_settings()
    assert settings["suggest_topic_followups"] == 3 and "suggest_topic_returns" not in settings
    server.SETTINGS_PATH.write_text(json.dumps({"suggest_topic_returns": 3, "suggest_topic_followups": 4}), encoding="utf-8")
    assert server.load_settings()["suggest_topic_followups"] == 4


@pytest.mark.parametrize("scope", ["fresh", "agent_state", "phone_seed", "phone_empty", "reset"])
def test_clear_routes(server, scope):
    suggestion = asyncio.run(ready(server.suggest))
    server.suggest.feedback(suggestion["id"], "dislike")
    with TestClient(server.app) as client:
        response = client.post("/api/reset") if scope == "reset" else client.post("/api/data/clear", json={"scopes": [scope]})
        assert response.status_code == 200
        assert server.suggest.muted() == [] and server.suggest.log()["suggestions"] == []


def test_cancellation_drops_slow_judge_without_waiting(tmp_path):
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
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 0.2)
            assert task.cancelled() and service.log()["suggestions"] == []
        finally:
            release.set()
    asyncio.run(scenario())


def test_real_pipeline_returns_pre_save_topic(tmp_path, monkeypatch):
    from harness.tests.test_pipeline import FakeLLM as PipelineLLM, FakeMemory
    from harness.agent import stages
    monkeypatch.setattr(hooks, "on_turn_start", lambda _: [])
    monkeypatch.setattr(hooks, "on_turn_end", lambda **_: None)
    monkeypatch.setattr(stages.Gate, "run", lambda *args: {"answerable": True})
    memory = FakeMemory()
    memory.current_topic = "Before"
    memory.get_user_profile = lambda: SimpleNamespace(to_prompt_text=lambda: "Profile")
    pipe = AgentPipeline(PipelineLLM(), PhoneStore(tmp_path / "hook.db"), lambda: {}, memory=memory)
    monkeypatch.setattr(pipe, "_save_conversation", lambda *args: setattr(memory, "current_topic", "After"))
    result = asyncio.run(pipe.run("Current"))
    assert result["previous_topic"] == "Before" and memory.current_topic == "After"
    assert result["topic_result"]["is_same_topic"]
    assert result["tools_used"] == []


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
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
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


def test_consecutive_trigger_reply_cap_and_earlier_context(tmp_path):
    service, _ = make_service(tmp_path, settings={"suggest_reply_max_chars": 5})
    service.get_context = lambda _: {"recent": ["First", "Second", "Third"]}
    async def scenario():
        for query, topic in (("First", {"new_topic": "Topic"}),
                             ("Second", {"is_same_topic": True}),
                             ("Third", {"is_same_topic": True})):
            events = []
            await service.after_reply(topic, query, "turn", emitter(events), "Topic",
                                      "12345EXCLUDED", ["notes_get"])
        assert events[0]["type"] == "suggestion"
        prompt = service.llm.calls[0][0]["content"]
        assert 'Assistant reply: "12345"' in prompt and "EXCLUDED" not in prompt
        assert 'Tools used this turn: ["notes_get"]' in prompt
        assert 'Earlier messages in this topic: ["First", "Second"]' in prompt
        with service.topics.store._conn() as db:
            assert db.execute("SELECT count FROM suggest_topics").fetchone()[0] == 0
    asyncio.run(scenario())


def test_already_stale_turn_counts_but_never_prepares_or_judges(tmp_path):
    service, embed = make_service(tmp_path, settings={"suggest_topic_followups": 1})
    service.topics.observe({"new_topic": "Topic"})
    embed.calls.clear()
    asyncio.run(service.after_reply({"is_same_topic": True}, "Query", "old", emitter([]),
                                   "Topic", "Reply", [], lambda: False))
    assert service.llm.calls == [] and embed.calls == []
    with service.topics.store._conn() as db:
        assert db.execute("SELECT count FROM suggest_topics").fetchone()[0] == 0


def test_post_reply_stream_order_save_and_coordinator_release(server, monkeypatch):
    monkeypatch.setattr(server, "ollama_status", lambda: {"reachable": True, "model_available": True})
    async def run(query, session_id, emit, confirm):
        await emit({"type": "final", "answer": "Reply", "trace": []})
        return {"answer": "Reply", "trace": [], "topic_result": {"new_topic": "Topic"}}
    monkeypatch.setattr(server, "_run_chat_pipeline", run)
    async def after_reply(*args):
        assert not server.llm_coordinator.chat_active and not server.llm_coordinator.lock.locked()
        assert server.history("s")["messages"][-1]["content"] == "Reply"
        await args[3]({"type": "suggestion", "suggestion": {"id": "chip"}})
    monkeypatch.setattr(server.suggest, "after_reply", after_reply)
    async def scenario():
        response = await server.chat({"message": "Query", "session_id": "s"})
        events = [json.loads(packet.removeprefix("data: ")) async for packet in response.body_iterator]
        assert [e["type"] for e in events] == ["final", "suggestion", "done"]
    asyncio.run(scenario())


@pytest.mark.parametrize("queued", [False, True])
def test_new_chat_drops_old_judge_without_coordinator_interference(server, monkeypatch, tmp_path, queued):
    entered, release = threading.Event(), threading.Event()
    class Slow(FakeLLM):
        def chat_json(self, messages, before_call=None):
            if not queued: before_call()
            entered.set()
            assert release.wait(5)
            return super().chat_json(messages, before_call=before_call if queued else None)
    service, _ = make_service(tmp_path, store=server.store, llm=Slow())
    service.topics.observe({"new_topic": "Topic"})
    service.topics.observe({"is_same_topic": True}, "Topic")
    monkeypatch.setattr(server, "suggest", service)
    monkeypatch.setattr(server, "ollama_status", lambda: {"reachable": True, "model_available": True})
    new_active, finish_new = asyncio.Event(), asyncio.Event()
    async def run(query, session_id, emit, confirm):
        if query == "New":
            new_active.set()
            await finish_new.wait()
        await emit({"type": "final", "answer": query, "trace": []})
        return {"answer": query, "trace": [], "topic_result": {"is_same_topic": True}, "previous_topic": "Topic"}
    monkeypatch.setattr(server, "_run_chat_pipeline", run)
    async def consume(response):
        return [json.loads(p.removeprefix("data: ")) async for p in response.body_iterator]
    async def scenario():
        old = asyncio.create_task(consume(await server.chat({"message": "Old", "session_id": "s"})))
        new = None
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert server.history("s")["messages"][-1]["content"] == "Old"
            assert not server.llm_coordinator.chat_active
            new = asyncio.create_task(consume(await server.chat({"message": "New", "session_id": "s"})))
            await asyncio.wait_for(new_active.wait(), 1)
            release.set()
            assert [e["type"] for e in await asyncio.wait_for(old, 2)] == ["final", "done"]
            # Old completion must not release the newer chat's coordinator.
            assert server.llm_coordinator.chat_active and server.llm_coordinator.lock.locked()
            assert service.log()["suggestions"] == []
            assert len(service.llm.calls) == (0 if queued else 1)
        finally:
            release.set();finish_new.set()
            if new: await new
            await old
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["judge", "pipeline", "confirmation_only"])
def test_failed_or_confirmation_only_turn_is_safe(server, monkeypatch, failure):
    monkeypatch.setattr(server, "ollama_status", lambda: {"reachable": True, "model_available": True})
    async def run(query, session_id, emit, confirm):
        if failure == "pipeline": raise RuntimeError("pipeline failed")
        await emit({"type": "final", "answer": "Confirmation reply", "trace": []})
        return {"answer": "Confirmation reply", "trace": []}
    async def broken(*args): raise RuntimeError("judge failed")
    monkeypatch.setattr(server, "_run_chat_pipeline", run)
    if failure == "judge":monkeypatch.setattr(server.suggest, "after_reply", broken)
    async def scenario():
        response = await server.chat({"message": "Query", "session_id": "safe"})
        events = [json.loads(p.removeprefix("data: ")) async for p in response.body_iterator]
        assert [e["type"] for e in events] == (["error", "done"] if failure == "pipeline" else ["final", "done"])
        if failure != "pipeline": assert server.history("safe")["messages"][-1]["content"] == "Confirmation reply"
        assert not server.llm_coordinator.chat_active
    asyncio.run(scenario())
