"""Offline integration contracts: deterministic embeddings, no Ollama calls."""
import asyncio
import importlib
import math
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from harness.agent import hooks
from harness.agent.llm import LLMCoordinator
from harness.agent.pipeline import AgentPipeline
from harness.apps.store import PhoneStore
from harness.clock import phone_clock
from harness.suggest.catalog import load_catalog
from harness.suggest.matcher import CapabilityMatcher
from harness.suggest.service import SuggestService
from harness.suggest.state import SuggestState, TABLES


class Embeddings:
    def __init__(self, catalog, favored="calendar"):
        self.favored = favored
        self.owners = {text: item["id"] for item in catalog for text in item["examples"]}
        self.calls = []
        self.fail = False

    def __call__(self, texts, kind):
        self.calls.append((texts, kind))
        if self.fail:
            raise RuntimeError("embedding model down")
        if kind == "query":
            return [[1.0, 0.0] for _ in texts]
        return [[0.9, math.sqrt(0.19)] if self.owners[text] == self.favored else [0.0, 1.0]
                for text in texts]


def make_service(tmp_path, *, state_config=None, matcher_config=None, settings=None, store=None, favored="calendar"):
    store = store or PhoneStore(tmp_path / "phone.db")
    catalog = load_catalog()
    embed = Embeddings(catalog, favored)
    matcher = CapabilityMatcher(embed, catalog, tmp_path / "index.json", matcher_config)
    state = SuggestState(store, config=state_config)
    service = SuggestService(store, lambda: settings or {}, matcher=matcher, state=state,
                             coordinator=LLMCoordinator())
    return service, embed


async def ask(service, query, turn="turn"):
    events = []
    async def emit(event):
        events.append(event)
    await service.on_user_message(query, turn, emit)
    return events


def test_second_read_repeats_but_second_write_does_not(tmp_path):
    service, embed = make_service(tmp_path)
    async def scenario():
        first = await ask(service, "My calendar looks busy lately", "first")
        second = await ask(service, "My calendar looks busy lately", "second")
        assert first[0]["suggestion"]["source"] == "match"
        suggestion = second[0]["suggestion"]
        assert suggestion["key"] == "calendar+cron"
        assert suggestion["source"] == "repeat" and suggestion["confidence"] == 0.9
        assert suggestion["turn_id"] == "second"
        assert 0 <= (phone_clock.now() - datetime.fromisoformat(suggestion["created_at"])).total_seconds() < 2
        assert suggestion["title"] == "Calendar on a schedule"
        assert await ask(service, "Add this event to my calendar") == []
        assert await ask(service, "Add this event to my calendar") == []
    asyncio.run(scenario())
    assert sum(len(texts) for texts, kind in embed.calls if kind == "query") == 4


def test_repeat_priority_cooldown_and_one_chip(tmp_path):
    service, _ = make_service(tmp_path, state_config={"cooldown_messages": 10})
    async def scenario():
        events = [await ask(service, "My calendar looks busy lately", str(i)) for i in range(4)]
        assert [len(e) for e in events] == [1, 1, 0, 0]
        assert events[1][0]["suggestion"]["source"] == "repeat"
    asyncio.run(scenario())


def test_highest_confidence_match_only(tmp_path, monkeypatch):
    service, _ = make_service(tmp_path)
    original = service.matcher.match
    def match(*args, **kwargs):
        result = original(*args, **kwargs)
        first = result["suggestions"][0]
        result["suggestions"] = [{**first, "confidence": 0.6}, {**first, "id": "best", "confidence": 0.95}]
        return result
    monkeypatch.setattr(service.matcher, "match", match)
    events = asyncio.run(ask(service, "My calendar looks busy lately"))
    assert len(events) == 1 and events[0]["suggestion"]["id"] == "best"


def test_tool_used_withdraw_and_only_known_tools_recorded(tmp_path):
    service, _ = make_service(tmp_path)
    async def scenario():
        events = await ask(service, "My calendar looks busy lately")
        await service.on_turn_finished("turn", ["calendar_get_events", "web_search"], _emitter(events))
        assert events[-1] == {"type": "suggestion_withdraw", "id": events[0]["suggestion"]["id"]}
        assert service.state.familiarity("calendar") == 1 / 8
        assert service._shown == {}
        await asyncio.gather(*service._background)
    asyncio.run(scenario())


def _emitter(events):
    async def emit(event):
        events.append(event)
    return emit


def test_dislike_silences_qualifying_messages_unmute_restores(tmp_path):
    service, _ = make_service(tmp_path, state_config={"cooldown_messages": 0, "repeat_count": 100})
    async def scenario():
        suggestion = (await ask(service, "My calendar looks busy lately"))[0]["suggestion"]
        service.feedback(suggestion["id"], "dislike")
        assert service.muted()[0]["key"] == "calendar"
        assert await ask(service, "My calendar looks busy lately") == []
        assert service.unmute("calendar")
        assert len(await ask(service, "My calendar looks busy lately")) == 1
    asyncio.run(scenario())


def test_default_dislike_callback_only_logs(tmp_path, caplog):
    store = PhoneStore(tmp_path / "phone.db")
    service = SuggestService(store, lambda: {})
    with caplog.at_level("INFO"):
        service.feedback("s", "dislike", {"id": "s", "key": "calendar", "title": "Calendar"})
    assert "Suggestion muted: calendar" in caplog.text
    assert service.muted()[0]["key"] == "calendar"


def test_disabled_is_completely_silent(tmp_path):
    service, embed = make_service(tmp_path, settings={"suggest_enabled": False})
    assert asyncio.run(ask(service, "My calendar looks busy lately")) == []
    assert embed.calls == [] and service.log()["clusters"] == []
    with service.state.store._conn() as db:
        assert db.execute("SELECT COUNT(*) FROM suggest_meta").fetchone()[0] == 0


@pytest.mark.parametrize("vector", [[], [0, 0], [float("nan"), 0], [float("inf"), 0], ["bad", 0]])
def test_bad_vectors_never_raise(tmp_path, monkeypatch, vector):
    service, _ = make_service(tmp_path)
    monkeypatch.setattr(service.matcher, "embed_query", lambda _: vector)
    assert asyncio.run(ask(service, "My calendar looks busy lately")) == []


def test_match_and_emit_failures_never_raise(tmp_path, monkeypatch):
    service, _ = make_service(tmp_path)
    def fail(*args, **kwargs):
        raise RuntimeError("failure")
    monkeypatch.setattr(service.matcher, "match", fail)
    assert asyncio.run(ask(service, "calendar")) == []
    monkeypatch.undo()
    async def emit(_):
        raise RuntimeError("disconnected")
    asyncio.run(service.on_user_message("calendar", "turn", emit))


def test_warm_and_lazy_build_share_one_index(tmp_path):
    service, embed = make_service(tmp_path)
    async def scenario():
        await asyncio.gather(service.warm(), ask(service, "calendar"))
    asyncio.run(scenario())
    assert len([call for call in embed.calls if call[1] == "document"]) == 1
    assert len([call for call in embed.calls if call[1] == "query"]) == 1
    assert service.matcher.cache_path.exists()


def test_warm_failure_tolerated_and_first_message_retries(tmp_path):
    service, embed = make_service(tmp_path)
    embed.fail = True
    asyncio.run(service.warm())
    embed.fail = False
    assert len(asyncio.run(ask(service, "calendar"))) == 1


def test_cleanup_is_background_coordinated_and_cannot_emit(tmp_path, monkeypatch):
    service, _ = make_service(tmp_path)
    calls, events = [], []
    entered, release = asyncio.Event(), asyncio.Event()
    class Coordinator:
        async def idle_stage(self, fn):
            calls.append("idle_stage")
            entered.set()
            await release.wait()
            return fn()
    def cleanup(llm):
        calls.append(llm)
        raise RuntimeError("cleanup is isolated")
    service.coordinator = Coordinator()
    service.llm = object()
    monkeypatch.setattr(service.state, "maybe_cleanup", cleanup)
    async def scenario():
        await service.on_turn_finished("turn", [], _emitter(events))
        await entered.wait()
        assert calls == ["idle_stage"] and events == []
        release.set()
        await asyncio.gather(*service._background)
        assert calls == ["idle_stage", service.llm] and events == []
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


def test_chip_arrives_during_slow_synchronous_pipeline(server, tmp_path, monkeypatch):
    service, _ = make_service(tmp_path)
    started, release = threading.Event(), threading.Event()
    events = []
    class SlowPipeline:
        async def run(self, query, session_id, emit, confirm):
            started.set()
            assert release.wait(3), "test did not release pipeline"
            decision = await confirm({"tool": "calendar_get_events"})
            assert decision == {"decision": "approve"}
            await emit({"type": "final", "answer": "unchanged"})
            return {"answer": "unchanged", "trace": [], "tools_used": []}
    monkeypatch.setattr(server, "pipeline", SlowPipeline())
    async def scenario():
        pipeline = asyncio.create_task(server._run_chat_pipeline(
            "calendar", "s", _emitter(events), _approve))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            await asyncio.wait_for(service.on_user_message("calendar", "t", _emitter(events)), 2)
            assert events[0]["type"] == "suggestion" and not pipeline.done()
        finally:
            release.set()
        assert (await pipeline)["answer"] == "unchanged"
        assert events[-1]["type"] == "final"
    asyncio.run(scenario())


async def _approve(card):
    return {"decision": "approve"}


def test_embedding_failure_preserves_pipeline_result(server, tmp_path, monkeypatch):
    service, embed = make_service(tmp_path)
    embed.fail = True
    expected = {"answer": "360", "trace": [], "tools_used": []}
    class Pipeline:
        async def run(self, *args):
            return expected
    monkeypatch.setattr(server, "pipeline", Pipeline())
    async def scenario():
        events = []
        sidecar = asyncio.create_task(service.on_user_message("15% of 2,400?", "t", _emitter(events)))
        result = await server._run_chat_pipeline("15% of 2,400?", "s", _emitter(events), _approve)
        await sidecar
        assert result is expected and events == []
    asyncio.run(scenario())


def test_pending_sidecar_is_cancelled_without_waiting_for_embedding(server, tmp_path, monkeypatch):
    service, _ = make_service(tmp_path)
    entered, release = threading.Event(), threading.Event()
    def embed(_):
        entered.set()
        assert release.wait(3)
        return [1, 0]
    monkeypatch.setattr(service.matcher, "embed_query", embed)
    async def scenario():
        events = []
        task = asyncio.create_task(service.on_user_message("calendar", "t", _emitter(events)))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            await asyncio.wait_for(server._settle_suggestion(task), 0.2)
            assert task.cancelled() and events == []
        finally:
            release.set()
    asyncio.run(scenario())


def test_clear_invalidates_inflight_embedding(tmp_path, monkeypatch):
    service, _ = make_service(tmp_path)
    entered, release = threading.Event(), threading.Event()
    def embed(_):
        entered.set()
        assert release.wait(3)
        return [1, 0]
    monkeypatch.setattr(service.matcher, "embed_query", embed)
    async def scenario():
        events = []
        task = asyncio.create_task(service.on_user_message("calendar", "t", _emitter(events)))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            service.clear()
        finally:
            release.set()
        await task
        assert events == [] and service.log()["clusters"] == []
    asyncio.run(scenario())


def test_clear_invalidates_queued_cleanup(tmp_path, monkeypatch):
    service, _ = make_service(tmp_path)
    calls = []
    monkeypatch.setattr(service.state, "maybe_cleanup", lambda llm: calls.append(llm))
    async def scenario():
        await service.on_turn_finished("turn", [], _emitter([]))
        service.clear()
        await asyncio.gather(*service._background)
        assert calls == []
        with service.state.store._conn() as db:
            assert db.execute("SELECT COUNT(*) FROM suggest_meta").fetchone()[0] == 0
    asyncio.run(scenario())


def test_feedback_muted_unmute_and_log_routes(server):
    suggestion = asyncio.run(ask(server.suggest, "calendar"))[0]["suggestion"]
    # Exercise startup too; this service's embedding function is entirely fake.
    with TestClient(server.app, raise_server_exceptions=True) as client:
        response = client.post("/api/suggestions/" + suggestion["id"] + "/feedback",
                               json={"value": "dislike", "suggestion": suggestion})
        assert response.status_code == 200 and response.json() == {"ok": True}
        items = client.get("/api/suggestions/muted").json()["items"]
        assert items[0]["key"] == "calendar"
        log = client.get("/api/suggestions/log").json()
        assert log["ok"] and log["suggestions"][0]["id"] == suggestion["id"]
        assert log["clusters"] and log["feedback"][0]["value"] == "dislike"
        assert client.delete("/api/suggestions/muted/calendar").json() == {"ok": True}
        assert client.get("/api/suggestions/muted").json()["items"] == []
        combo = {**suggestion, "id": "combo", "key": "calendar+cron"}
        assert client.post("/api/suggestions/combo/feedback", json={"value": "dislike", "suggestion": combo}).status_code == 200
        assert client.delete("/api/suggestions/muted/calendar%2Bcron").status_code == 200
        assert server.suggest.muted() == []
        assert client.post("/api/suggestions/bad/feedback", json={"value": "other"}).status_code == 400
        assert client.post("/api/suggestions/bad/feedback", json={"value": []}).status_code == 400
        assert client.post("/api/suggestions/bad/feedback", json={"value": "like"}).status_code == 400
        assert client.post("/api/suggestions/bad/feedback", json={"value": "like", "suggestion": suggestion}).status_code == 400


@pytest.mark.parametrize("scope", ["fresh", "agent_state", "phone_seed", "phone_empty", "reset"])
def test_clear_routes_forget_all_service_state(server, scope):
    suggestion = asyncio.run(ask(server.suggest, "calendar"))[0]["suggestion"]
    server.suggest.state.record_usage("calendar")
    server.suggest.feedback(suggestion["id"], "dislike")
    before = phone_clock.get()
    try:
        with TestClient(server.app) as client:
            response = client.post("/api/reset") if scope == "reset" else client.post("/api/data/clear", json={"scopes": [scope]})
            assert response.status_code == 200
            assert server.suggest.log() == {"suggestions": [], "clusters": [], "feedback": []}
            assert server.suggest.muted() == [] and server.suggest._shown == {}
            assert server.suggest.state.familiarity("calendar") == 0
            assert server.suggest.state.allowed("calendar")
            with server.suggest.state.store._conn() as db:
                assert all(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == 0 for table in TABLES)
    finally:
        if before["is_mocked"]:
            phone_clock.set(before["phone_time"])
        else:
            phone_clock.reset()


def test_settings_default_and_boolean_validation(server):
    with TestClient(server.app) as client:
        assert client.get("/api/settings").json()["suggest_enabled"] is True
        assert client.put("/api/settings", json={"suggest_enabled": False}).json()["suggest_enabled"] is False
        assert client.get("/api/settings").json()["suggest_enabled"] is False
        assert client.put("/api/settings", json={"suggest_enabled": "false"}).status_code == 400


@pytest.mark.parametrize("outcome", ["ok", "failed", "rejected", "memory"])
def test_pipeline_reports_only_tools_that_executed_ok(tmp_path, monkeypatch, outcome):
    from harness.agent import stages
    from harness.tests.test_pipeline import FakeLLM, FakeMemory
    monkeypatch.setattr(hooks, "on_turn_start", lambda _: [])
    monkeypatch.setattr(hooks, "on_turn_end", lambda **_: None)
    monkeypatch.setattr(stages.Gate, "run", lambda *a: {"answerable": outcome == "memory"})
    memory = FakeMemory()
    memory.get_user_profile = lambda: SimpleNamespace(to_prompt_text=lambda: "Asha")
    pipe = AgentPipeline(FakeLLM(), PhoneStore(tmp_path / "pipeline.db"), lambda: {}, memory=memory)
    if outcome == "failed":
        pipe.tools["reminder_create"] = lambda **_: {"ok": False}
    async def confirm(_):
        return {"decision": "reject" if outcome == "rejected" else "approve"}
    result = asyncio.run(pipe.run("Remind me to call Mom tomorrow", request_confirmation=confirm))
    assert result["tools_used"] == (["reminder_create"] if outcome == "ok" else [])


def test_repeated_web_lookup_suggests_a_scheduled_search_but_the_first_never_does(tmp_path):
    """Daily stock/news checks: web search alone is never suggested, the 2nd lookup offers cron + web_search."""
    service, _ = make_service(tmp_path, favored="web_search")
    async def scenario():
        first = await ask(service, "Tesla stock price update", "first")
        second = await ask(service, "Tesla stock price update", "second")
        assert first == []
        suggestion = second[0]["suggestion"]
        assert suggestion["key"] == "cron+web_search" and suggestion["source"] == "repeat"
        assert suggestion["title"] == "Automate your daily lookup"
        assert "Web search" in suggestion["reason"]
    asyncio.run(scenario())
