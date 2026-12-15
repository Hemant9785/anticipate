"""Offline runtime evidence contracts; Ollama is replaced at the HTTP boundary."""
import asyncio
import copy
import json
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from harness.agent import hooks
from harness.agent.llm import OllamaLLM, finish_thread, _process_model_lock
from harness.agent.pipeline import AgentPipeline, _MemoryLLM
from harness.apps.store import PhoneStore
from harness.clock import phone_clock
from harness.debug import recorder as debug
from harness.tests.test_suggest_service import server


class Transport:
    def __init__(self, replies): self.replies = list(replies); self.payloads = []
    def post(self, url, json):
        self.payloads.append(copy.deepcopy(json))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception): raise reply
        text = reply if isinstance(reply, str) else __import__("json").dumps(reply, ensure_ascii=False)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"message":{"content":text,"thinking":"private reasoning"}})


class Memory:
    current_topic = "Errands"
    current_messages = []
    def __init__(self): self.writes = []; self.facts = []
    def retrieve_context(self, query): return [{"profile":"Likes concise answers"},{"content":"Remembered context"}]
    def get_current_messages_formatted(self): return "earlier " * 400
    def get_all_topics(self): return ["Errands"]
    def get_topic_running_summary(self, topic): return "Previous summary"
    def get_user_profile(self): return SimpleNamespace(to_prompt_dict=lambda: {"interests":["gardening"]})
    def submit_update(self, request):
        self.writes.append(request.data)
        return SimpleNamespace(success=True, message="saved")
    def add_facts(self, facts, source_topic=""): self.facts.extend(facts)
    def append_interaction_to_topic(self, *args, **kwargs): pass


def make_pipeline(tmp_path, monkeypatch, enabled=True):
    ids=iter(range(100))
    monkeypatch.setattr("harness.apps.store._id",lambda prefix:prefix+"_"+str(next(ids)))
    monkeypatch.setattr(hooks, "on_turn_start", lambda _: [])
    monkeypatch.setattr(hooks, "on_turn_end", lambda **_: None)
    monkeypatch.setattr(phone_clock, "now", lambda: datetime.fromisoformat("2026-12-10T12:00:00+05:30"))
    transport = Transport([
        {"is_same_topic":True,"new_topic":"Errands"},
        {"memory_sufficient":False,"must_execute":True,"reason":"Read the note, then make a reminder","search_queries":[]},
        {"steps":[{"app":"notes","action":"read","request":"Read the note"},
                  {"app":"reminders","action":"create","request":"Remind me to call Mom at 18:00 on 2026-12-10"}]},
        {"calls":[{"tool":"notes_get","args":{}}],"question":""},
        {"calls":[{"tool":"reminder_create","args":{"text":"Call Mom","due_datetime":"2026-12-10T18:00"}}],"question":""},
        {"facts":[]},
        "Added your reminder.",
        {"profile_updates":{},"extracted_facts":[]},
    ])
    settings = lambda: {"debug_trace":enabled,"model":"fake","endpoint":"http://fake","temperature":0.3,"num_ctx":8192}
    llm = OllamaLLM(settings, transport)
    store = PhoneStore(tmp_path / ("on.db" if enabled else "off.db"))
    store.clear_all()
    pipe = AgentPipeline(llm, store, settings, memory=Memory())
    pipe.tools["notes_get"] = lambda **_: {"ok":True,"body":"Web text <img src=x onerror=alert(1)> " + "x"*8000}
    events = []
    async def confirm(card):
        await asyncio.sleep(0)
        return {"decision":"approve","args":card["args"]}
    return pipe, transport, events, confirm


def test_recording_does_not_change_tool_turn(tmp_path, monkeypatch, isolated_debug_recorder):
    on, transport, events, confirm = make_pipeline(tmp_path, monkeypatch)
    async def emit(event): events.append(event)
    answer = asyncio.run(on.run("Remind me to call Mom", emit=emit, request_confirmation=confirm))
    recorded = isolated_debug_recorder.full(answer["debug_run_id"])
    off, off_transport, _, off_confirm = make_pipeline(tmp_path, monkeypatch, False)
    without = asyncio.run(off.run("Remind me to call Mom", request_confirmation=off_confirm))
    assert transport.payloads == off_transport.payloads
    assert answer["answer"] == without["answer"]
    assert answer["tools_used"] == without["tools_used"] == ["notes_get", "reminder_create"]
    assert len(isolated_debug_recorder.runs()) == 1
    assert events[-1]["debug_run_id"] == recorded["id"]
    assert recorded["kind"] == "chat" and recorded["status"] == "complete"
    calls = [c for s in recorded["steps"] for c in s["calls"]]
    assert len(calls) == len(transport.payloads) == 8
    assert [c["messages"] for c in calls] == [p["messages"] for p in transport.payloads]
    assert all(c["thinking"] == "private reasoning" for c in calls)
    assert not any(s["name"] == "unattributed" and s["calls"] for s in recorded["steps"])
    assert all(c["duration_ms"] >= c["lock_wait_ms"] >= 0 for c in calls)
    assert {s["name"] for s in recorded["steps"]} >= {"MemoryRetrieval", "ActionGate", "Executor", "MemoryWriter", "ConversationWrite", "Planning decision", "Tool: notes_get", "Tool: reminder_create"}
    ids = {s["id"] for s in recorded["steps"]} | {e["id"] for e in recorded["endpoints"]}
    assert all(h["source"] in ids and h["target"] in ids for h in recorded["handoffs"])
    by_id = {s["id"]:s for s in recorded["steps"]}
    verified = [h for h in recorded["handoffs"] if h["status"] == "verified"]
    assert verified
    for h in verified:
        assert any(h["serialized"] in m["content"] for c in by_id[h["target"]]["calls"] for m in c["messages"])
    truncations = [t for s in recorded["steps"] for t in s["truncations"]]
    assert any(t["original_length"] > 8000 and t["sent_length"] == 4500 for t in truncations)
    assert any(t["original_length"] > 8000 and t["sent_length"] == 6000 for t in truncations)
    assert any(t["sent_length"] == 1000 and t["start"] == -1000 for t in truncations)
    assert all(len(t["sent"]) == t["sent_length"] for t in truncations)


@pytest.mark.parametrize("method", ["start", "event", "update", "finish"])
def test_recorder_failure_is_swallowed(tmp_path, monkeypatch, isolated_debug_recorder, caplog, method):
    pipe, transport, _, confirm = make_pipeline(tmp_path, monkeypatch)
    def broken(*args, **kwargs): raise OSError("disk unavailable")
    monkeypatch.setattr(isolated_debug_recorder, method, broken)
    result = asyncio.run(pipe.run("Remind me", request_confirmation=confirm))
    assert result["answer"] == "Added your reminder." and len(transport.payloads) == 8
    assert caplog.text.count("Debug recording failed; execution continues") == 1


def test_concurrent_runs_and_real_worker_hop(isolated_debug_recorder):
    async def turn(label):
        with debug.run("chat", label) as rid:
            with debug.step("stage", label) as sid:
                await asyncio.sleep(0)
                await finish_thread(lambda: debug.note("worker", {"run":debug.current_run.get(),"step":debug.current_step.get(),"label":label}))
                debug.output(sid, label)
            return rid
    async def both(): return await asyncio.gather(turn("first"), turn("second"))
    ids = asyncio.run(both())
    for rid, label in zip(ids, ("first", "second")):
        result = isolated_debug_recorder.full(rid)
        worker = next(s for s in result["steps"] if s["name"] == "worker")
        assert worker["output"]["run"] == rid and worker["output"]["label"] == label
        assert worker["parent"] == worker["output"]["step"]
    assert debug.current_run.get() is None and debug.current_step.get() is None


def test_retry_standalone_and_legacy_adapter(isolated_debug_recorder):
    transport = Transport(["bad "*1000, {"ok":True}])
    llm = OllamaLLM(lambda:{"endpoint":"http://fake","model":"fake"}, transport)
    with debug.run("chat", "legacy") as rid:
        with debug.step("LegacyMemory") as sid:
            assert _MemoryLLM(llm).chat_json([{"role":"user","content":"JSON please"}]) == {"ok":True}
            debug.output(sid, {"ok":True})
    result = isolated_debug_recorder.full(rid)
    calls = result["steps"][0]["calls"]
    assert len(calls) == 2 and calls[0]["parse_error"] and calls[1]["retry"]
    assert calls[1]["parsed"] == {"ok":True}
    assert result["steps"][0]["truncations"][0]["sent_length"] == 3000
    transport.replies.append(RuntimeError("network down"))
    with pytest.raises(RuntimeError, match="network down"):llm.chat([{"role":"user","content":"Hi"}])
    standalone = isolated_debug_recorder.full(isolated_debug_recorder.runs()[0]["id"])
    assert standalone["status"] == "error" and standalone["steps"][0]["name"] == "unattributed"
    assert standalone["steps"][0]["calls"][0]["error"] == "network down"


def test_embedding_metadata_and_errors_exclude_vectors(isolated_debug_recorder):
    with debug.run("chat", "embed") as rid:
        with debug.step("Retrieval"):
            with debug.embedding("fake-embed", ["x"*300, "hello"]): pass
            with pytest.raises(ValueError):
                with debug.embedding("fake-embed", ["bad"]): raise ValueError("failure")
    entries = isolated_debug_recorder.full(rid)["steps"][0]["embeddings"]
    assert entries[0]["count"] == 2 and len(entries[0]["previews"][0]) == 160
    assert entries[1]["error"] == "failure" and entries[1]["duration_ms"] >= 0
    assert "vectors" not in json.dumps(entries)


def test_lock_wait_is_recorded(isolated_debug_recorder):
    transport = Transport(["ok"])
    llm = OllamaLLM(lambda:{"endpoint":"http://fake","model":"fake"}, transport)
    entered = threading.Event()
    def owner():
        with _process_model_lock:
            entered.set(); time.sleep(0.06)
    with debug.run("chat", "lock") as rid:
        with debug.step("lock owner"):
            thread = threading.Thread(target=owner); thread.start(); assert entered.wait(2)
            assert llm.chat([]) == "ok"
    thread.join()
    assert isolated_debug_recorder.full(rid)["steps"][0]["calls"][0]["lock_wait_ms"] >= 20


def test_retention_caps_disabled_and_clear(isolated_debug_recorder):
    with debug.run("chat", "off", False): debug.note("nothing", "written")
    assert not isolated_debug_recorder.path.exists()
    for i in range(202):
        with debug.run("chat", str(i)): debug.note("out", {"text":"value","unconsumed":True})
    runs = isolated_debug_recorder.runs()
    assert len(runs) == 200 and runs[0]["title"] == "201" and runs[-1]["title"] == "2"
    with debug.run("chat", "cap") as rid: debug.note("out", {"text":"\u0905"*debug.MAX_TEXT})
    value = isolated_debug_recorder.full(rid)["steps"][0]
    assert len(value["output"]["text"].encode("utf-8")) <= debug.MAX_TEXT
    assert "[recording capped" in value["output"]["text"] and value["no_consumer"] == ["text"]
    isolated_debug_recorder.clear()
    with isolated_debug_recorder.connection() as db: assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_handoff_verification_uses_actual_prompt_and_never_another_run(isolated_debug_recorder):
    with debug.run("chat", "one") as rid:
        debug.note("source", {"present":"hello","missing":"missing"})
        debug.handoff("source", "present", "target", "hello")
        debug.handoff("source", "missing", "target", "absent")
        with debug.step("target"):
            debug.event("model", {"messages":[{"role":"system","content":"hello"}],"raw":"ok"})
    full = isolated_debug_recorder.full(rid)
    assert [h["status"] for h in full["handoffs"]] == ["verified", "declared"]
    assert full["steps"][0]["no_consumer"] == []
    assert all(h["target"] == full["steps"][1]["id"] for h in full["handoffs"])


def test_debug_api_setting_and_data_clear(server, isolated_debug_recorder):
    with debug.run("chat", "test") as rid: debug.note("Example", "text")
    with TestClient(server.app) as client:
        listing = client.get('/api/debug/runs').json()["runs"]
        assert listing[0]["id"] == rid and "steps" not in listing[0]
        assert client.get('/api/debug/runs/'+rid).json()["steps"][0]["output"] == "text"
        assert client.get('/api/debug/runs/missing').status_code == 404
        assert client.get('/debug').status_code == 200
        assert client.get('/api/settings').json()["debug_trace"] is True
        assert client.put('/api/settings', json={"debug_trace":"false"}).status_code == 400
        assert client.put('/api/settings', json={"debug_trace":False}).status_code == 200
        assert client.delete('/api/debug/runs').json() == {"ok":True}
        assert client.get('/api/debug/runs').json() == {"runs":[]}
        with debug.run("chat", "again"):debug.note("step", "private")
        assert client.post('/api/data/clear', json={"scopes":["all"]}).status_code == 200
        assert client.get('/api/debug/runs').json() == {"runs":[]}


def test_debug_hostile_values_render_as_text():
    subprocess.run(["node", "harness/tests/debug_ui_test.js"], check=True, cwd=Path(__file__).resolve().parents[2], timeout=10)


def test_server_chat_includes_session_and_post_reply_suggester(server, tmp_path, monkeypatch, isolated_debug_recorder):
    from harness.suggest.judge import Judge
    from harness.tests.test_suggest_service import make_service
    from harness.tests.suggest_fakes import VERDICT
    pipe, transport, _, _ = make_pipeline(tmp_path, monkeypatch)
    with pipe.store._conn() as db: db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
    service, _ = make_service(tmp_path, store=pipe.store, settings={"suggest_topic_followups":1})
    service.topics.observe({"new_topic":"Errands"})
    service.judge = Judge(pipe.llm)
    transport.replies.append(VERDICT)
    monkeypatch.setattr(server, "pipeline", pipe)
    monkeypatch.setattr(server, "store", pipe.store)
    monkeypatch.setattr(server, "get_suggest_service", lambda:service)
    monkeypatch.setattr(server, "ollama_status", lambda:{"reachable":True,"model_available":True})
    # A read-only tool turn avoids having to answer a card through another request.
    transport.replies[2] = {"steps":[{"app":"notes","action":"read","request":"Read my notes"}]}
    del transport.replies[4]  # The second app request is absent in this turn.
    transport.replies.insert(transport.replies.index("Added your reminder.")+1, {"claims_change":False})  # Nothing changed.
    async def scenario():
        response = await server.chat({"message":"Read my notes", "session_id":"debug"})
        return [json.loads(p.removeprefix("data: ")) async for p in response.body_iterator]
    events = asyncio.run(scenario())
    assert [e["type"] for e in events][-3:] == ["final", "suggestion", "done"]
    assert len(isolated_debug_recorder.runs()) == 1
    rid = next(e["debug_run_id"] for e in events if e["type"] == "final")
    result = isolated_debug_recorder.full(rid)
    names = {s["name"] for s in result["steps"]}
    assert {"SuggesterRetrieval", "SuggesterJudge", "SuggesterTopic", "Suggestion threshold"} <= names
    assert result["title"] == "Read my notes" and result["status"] == "complete"
    assert len([c for s in result["steps"] for c in s["calls"]]) == 9
    assert server.history("debug")["messages"][-1]["debug_run_id"] == rid
    assert any(e["name"] == "store:session" for e in result["endpoints"])


def test_confirmation_is_visible_while_waiting(tmp_path, monkeypatch, isolated_debug_recorder):
    pipe, _, _, _ = make_pipeline(tmp_path, monkeypatch)
    async def confirm(card):
        full = isolated_debug_recorder.full(debug.current_run.get())
        stage = next(s for s in reversed(full["steps"]) if s["name"] == "ActionGate")
        assert stage["status"] == "running" and stage.get("ended") is None
        assert any(h["source"] == stage["id"] and h["field"] == "card" for h in full["handoffs"])
        await asyncio.sleep(0.01)
        return {"decision":"reject"}
    result = asyncio.run(pipe.run("Read and remind", request_confirmation=confirm))
    full = isolated_debug_recorder.full(result["debug_run_id"])
    last = next(s for s in reversed(full["steps"]) if s["name"] == "ActionGate")
    assert last["output"]["decision"] == "reject" and last["duration_ms"] >= 10
    assert result["tools_used"] == ["notes_get"]


def test_idle_records_legacy_agents_tools_and_delivery(tmp_path, monkeypatch, isolated_debug_recorder):
    from harness.agent import idle as idle_module
    from harness.agent.llm import LLMCoordinator
    monkeypatch.setattr(idle_module,"llm_coordinator",LLMCoordinator())
    transport=Transport([
        {"knowledge_gaps":[]},
        {"predictions":[{"topic":"check my calendar tomorrow","type":"scenario","confidence":0.9,"reason":"Planning tomorrow","trigger":"Plans"}]},
        {"score":90,"should_research":True},
        "Calendar summary",
        {"value":90,"cost":10},
    ])
    settings=lambda:{"model":"fake","endpoint":"http://fake","idle_max_items":1}
    llm=OllamaLLM(settings,transport)
    store=PhoneStore(tmp_path/"idle.db")
    pipe=SimpleNamespace(memory=None,tools={"calendar_get_events":lambda **_:{"ok":True,"items":[{"title":"Lunch"}]}})
    idle=idle_module.IdlePipeline(llm,store,pipe,settings,lambda _:None)
    result=asyncio.run(idle.run())
    assert result["ok"] and result["reports"][0]["decision"]=="push"
    runs=isolated_debug_recorder.runs()
    assert len(runs)==1 and runs[0]["kind"]=="idle research"
    full=isolated_debug_recorder.full(runs[0]["id"])
    assert {s["name"] for s in full["steps"]}>={"Critic","Predictor","Evaluator","Prefetch","PushScore","Delivery","Tool: calendar_get_events","Research decision"}
    assert len([c for s in full["steps"] for c in s["calls"]])==5


def test_entrypoint_run_kinds_and_clear_app(server, isolated_debug_recorder):
    with TestClient(server.app) as client:
        assert client.post('/api/phone/send-incoming-message',json={"contact":"Rohan","body":"Hello"}).status_code==200
        assert isolated_debug_recorder.runs()[0]["kind"]=="incoming contact message"
        assert client.delete('/api/apps/messages').status_code==200
        assert isolated_debug_recorder.runs()==[]
        # Invalid proposals are still useful evidence of the actual trigger/error.
        assert client.post('/api/proposed/missing/accept').status_code==404
        assert isolated_debug_recorder.runs()[0]["kind"]=="proposal accept"
        assert isolated_debug_recorder.runs()[0]["status"]=="error"


def test_clearing_during_recording_does_not_resurrect_run(isolated_debug_recorder):
    with debug.run("chat","clear"):
        with debug.step("slow") as sid:
            isolated_debug_recorder.clear()
            debug.output(sid,"late result")
            debug.note("late step","ignored")
    assert isolated_debug_recorder.runs()==[]


def test_handoff_to_enclosing_step_does_not_jump_to_later_repeat(isolated_debug_recorder):
    with debug.run("idle research","two candidates") as rid:
        with debug.step("Prefetch") as first:
            with debug.step("tool") as tool:
                debug.handoff(tool,"output","Prefetch","first result")
        with debug.step("Prefetch"): pass
    assert isolated_debug_recorder.full(rid)["handoffs"][0]["target"]==first


def test_rejected_profile_and_fact_writes_explain_why(tmp_path, isolated_debug_recorder):
    from core.config import StorageConfig
    from memory.profile_store import ProfileStore
    from memory.fact_store import FactStore
    config=StorageConfig(data_dir=tmp_path/"memory")
    profile=ProfileStore("test",config)
    facts=FactStore("test",config)
    with debug.run("chat","invalid writes") as rid:
        profile.update({"unknown":"bad","interests":{"op":"erase"}})
        assert facts.add_facts_from_extraction([{}, {"entity":" "}])==0
    full=isolated_debug_recorder.full(rid)
    rejected=[s["output"]["reason"] for s in full["steps"] if s["name"] in {"Profile field rejected","Fact rejected"}]
    assert set(rejected)=={"Unknown profile field","Unsupported operation for this field","Fact must have a string entity","Empty entity"}


def test_cuts_between_stages_attach_to_the_next_stage_but_stray_calls_stay_visible(isolated_debug_recorder):
    with debug.run("chat", "cuts"):
        debug.truncate("abcdef", "between stages", stop=3)
        with debug.step("Next"):
            pass
        debug.event("model", {"messages": []})
    steps = isolated_debug_recorder.full(isolated_debug_recorder.runs()[0]["id"])["steps"]
    assert [s["name"] for s in steps] == ["Next", "unattributed"]
    assert [t["label"] for t in steps[0]["truncations"]] == ["between stages"]

