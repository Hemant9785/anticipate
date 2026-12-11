"""Batch 6: offline clocks, workers, migrations and recovery across varied domains."""
from harness.tests.planning_helpers import decisions
import asyncio
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from core.config import Config, StorageConfig
from harness.agent import hooks
from harness.agent.due import DueScheduler
from harness.agent.idle import IdlePipeline, Prefilter, PrefetchExecutor
from harness.agent.llm import LLMCoordinator
from harness.agent.loops import put, rows
from harness.agent.pipeline import AgentPipeline
from harness.apps.store import PhoneStore, make_tools
from harness.clock import phone_clock
from harness.tests.test_suggest_service import server


@pytest.fixture
def clock(monkeypatch):
    current=[datetime.fromisoformat("2032-04-02T08:00:00+05:30")]  # Friday
    monkeypatch.setattr(phone_clock,"now",lambda:current[0])
    def set_time(value):
        current[0]=datetime.fromisoformat(value)
    return set_time


@pytest.fixture
def store(tmp_path):
    value=PhoneStore(tmp_path/"phone.db")
    value.clear_all()
    return value


def test_due_enabled_open_recurrence_jumps_edits_and_restart(store,clock):
    notices=[]
    scheduler=DueScheduler(store,notices.append)
    def alarm(label,**kw):return store.create("alarms",dict(time="09:00",label=label,repeat="daily",**kw))["item"]
    enabled=alarm("Water orchids")
    disabled=alarm("Telescope calibration",enabled=False)
    done=store.create("reminders",dict(text="Return library atlas",due_datetime="2032-04-02T09:00:00+05:30",status="done"))["item"]
    reminder=store.create("reminders",dict(text="Renew choir room",due_datetime="2032-04-02T09:00:00+05:30"))["item"]
    scheduler.check()
    clock("2032-04-02T09:01:00+05:30")
    assert {n["source_id"] for n in scheduler.check()}=={enabled["id"],reminder["id"]}
    assert scheduler.check()==[]
    clock("2032-04-03T09:01:00+05:30")
    assert [n["source_id"] for n in scheduler.check()]==[enabled["id"]]
    clock("2042-04-03T09:01:00+05:30")
    assert len(scheduler.check())==1  # Ten years does not replay thousands of ticks.
    restarted=DueScheduler(store,notices.append)
    assert restarted.check()==[]
    clock("2042-04-04T09:01:00+05:30")
    assert len(restarted.check())==1
    store.update("reminders",reminder["id"],{"due_datetime":"2042-04-04T10:30:00+05:30"})
    restarted.check()
    clock("2042-04-04T10:31:00+05:30")
    assert [n["source_id"] for n in restarted.check()]==[reminder["id"]]
    assert not {disabled["id"],done["id"]}&{n["source_id"] for n in notices}
    assert len({n["id"] for n in notices})==len(notices)


@pytest.mark.parametrize("repeat,dates",[
    ("weekdays",["2032-04-02", "2032-04-05"]),
    ("weekends",["2032-04-03", "2032-04-04"]),
    ("never",["2032-04-02"]),
])
def test_due_repeat_modes_and_backward_clock(store,clock,repeat,dates):
    store.create("alarms",dict(time="09:00",repeat=repeat,label="Printmaking class"))
    scheduler=DueScheduler(store,lambda n:None)
    fired=[]
    for day in range(2,6):
        date=f"2032-04-{day:02}"
        clock(date+"T09:01:00+05:30")
        if scheduler.check():fired.append(date)
    assert fired==dates
    clock("2032-04-02T08:30:00+05:30");assert scheduler.check()==[]
    clock("2032-04-05T09:01:00+05:30");assert scheduler.check()==[]


def test_due_startup_skips_overdue_and_periodic_checks_do_not_write(store,clock,monkeypatch):
    store.create("reminders",dict(text="Submit mosaic sketch",due_datetime="2030-01-01T10:00:00+05:30"))
    store.create("alarms",dict(time="07:00",label="Feed aquarium"))
    notices=[];scheduler=DueScheduler(store,notices.append)
    with store._conn() as db:before=list(db.execute("SELECT key,value FROM meta"))
    assert scheduler.check()==[]
    with store._conn() as db:assert [tuple(r) for r in db.execute("SELECT key,value FROM meta")]==[tuple(r) for r in before]
    assert notices==[]
    statements=[];connect=store._conn
    def traced_connection():
        db=connect();db.set_trace_callback(statements.append);return db
    monkeypatch.setattr(store,"_conn",traced_connection)
    assert scheduler.check()==[]
    assert not any(sql.startswith(("INSERT","UPDATE","DELETE")) for sql in statements)
    clock("2032-04-03T07:00:00+05:30")
    assert len(scheduler.check())==1


@pytest.mark.parametrize("repeat",["never","daily"])
def test_new_or_reenabled_alarm_cannot_fire_before_its_schedule_existed(store,clock,repeat):
    scheduler=DueScheduler(store,lambda n:None)
    clock("2032-04-02T11:00:00+05:30")
    item=store.create("alarms",{"time":"10:00","label":"Seedling lights","repeat":repeat})["item"]
    assert scheduler.check()==[]
    clock("2032-04-03T10:01:00+05:30")
    assert len(scheduler.check())==1
    store.update("alarms",item["id"],{"enabled":False})
    store.update("alarms",item["id"],{"enabled":True})
    assert scheduler.check()==[]
    clock("2032-04-04T10:01:00+05:30")
    assert len(scheduler.check())==1


@pytest.mark.parametrize("empty",["messages","notes","all"])
def test_seed_once_and_deliberate_empty_survives_restart(tmp_path,empty):
    path=tmp_path/"seed.db";original=PhoneStore(path)
    original.create("notes",{"title":"Glazing schedule","body":"Cone six"})
    original.clear_all(None if empty=="all" else empty)
    before={app:original.list(app)["items"] for app in original.APPS}
    restarted=PhoneStore(path);restarted.seed_if_empty()
    assert {app:restarted.list(app)["items"] for app in restarted.APPS}==before
    assert restarted.list("messages" if empty=="all" else empty)["items"]==[]
    restarted.reset()
    assert restarted.list("messages")["items"]  # Explicit reset still seeds.


@pytest.mark.parametrize("has_note",[False,True])
def test_legacy_database_without_marker_is_never_seeded(tmp_path,has_note):
    path=tmp_path/"legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE items(app TEXT,id TEXT PRIMARY KEY,data TEXT)")
        if has_note:db.execute("INSERT INTO items VALUES('notes','n',?)",(json.dumps({"id":"n","title":"Old herbarium"}),))
    value=PhoneStore(path)
    assert value.list("messages")["items"]==[]
    assert len(value.list("notes")["items"])==int(has_note)
    assert PhoneStore(path).list("notes")==value.list("notes")


def test_chat_count_covers_queued_turns_and_cancelled_waiters():
    async def run():
        gate=LLMCoordinator();await gate.chat_begin()
        second=asyncio.create_task(gate.chat_begin());await asyncio.sleep(0)
        cancelled=asyncio.create_task(gate.chat_begin());await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):await cancelled
        gate.chat_end()
        assert gate.chat_active and gate.user_event.is_set()
        await second
        assert await gate.idle_stage(lambda:"must not run") is None
        gate.chat_end()
        assert not gate.chat_active and not gate.user_event.is_set()
        assert await gate.idle_stage(lambda:"can run")=="can run"
    asyncio.run(run())


def test_cancelled_idle_thread_keeps_ownership_until_finished():
    entered,release=Event(),Event()
    async def run():
        gate=LLMCoordinator()
        def worker():entered.set();assert release.wait(5)
        task=asyncio.create_task(gate.idle_stage(worker))
        assert await asyncio.to_thread(entered.wait,2)
        task.cancel();await asyncio.sleep(0)
        assert gate.lock.locked() and not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):await task
        assert not gate.lock.locked()
    try:asyncio.run(run())
    finally:release.set()


@pytest.fixture
def reliable_server(server,monkeypatch):
    import harness.agent.idle as module
    monkeypatch.setattr(module,"llm_coordinator",server.llm_coordinator)
    worker=IdlePipeline(None,server.store,server.pipeline,lambda:{},lambda n:None)
    monkeypatch.setattr(server,"idle",worker)
    monkeypatch.setattr(server,"due_scheduler",DueScheduler(server.store,server.notifications.append))
    return server


@pytest.mark.parametrize("endpoint",["clear","reset"])
def test_clear_and_reset_wait_for_idle_writes_and_block_new_work(reliable_server,monkeypatch,endpoint):
    s=reliable_server;entered,release=Event(),Event()
    import harness.agent.idle as module
    def write_late(*args):
        entered.set();assert release.wait(5)
        put(s.store,"prediction_report",{"id":"late","summary":"Marine survey"})
        return {}
    monkeypatch.setattr(module.Critic,"run",write_late)
    async def run():
        task=asyncio.create_task(s.idle.run())
        assert await asyncio.to_thread(entered.wait,2)
        clear=asyncio.create_task(s.reset() if endpoint=="reset" else s.data_clear({"scopes":["agent_state"]}))
        await asyncio.sleep(0)
        assert not clear.done() and s.idle.cancel_requested and s.llm_coordinator.maintenance_active
        with pytest.raises(HTTPException) as err:await s.idle_run()
        assert err.value.status_code==409
        with pytest.raises(RuntimeError):await s.llm_coordinator.chat_begin()
        release.set();assert (await task)["paused"];assert (await clear)["ok"]
        assert rows(s.store,"prediction_report")==[]
        assert not s.llm_coordinator.maintenance_active
    try:asyncio.run(run())
    finally:release.set()


@pytest.mark.parametrize("endpoint",["/api/data/clear","/api/reset"])
def test_clear_guards_preserve_data_during_chat_or_confirmation(reliable_server,endpoint):
    s=reliable_server
    put(s.store,"prediction_report",{"id":"keep","summary":"Rail timetable"})
    for busy in ("chat","pending"):
        s.llm_coordinator.chat_active=busy=="chat"
        if busy=="pending":s.pending["test"]=object()
        try:
            result=TestClient(s.app).post(endpoint,json={"scopes":["agent_state"]})
            assert result.status_code==409
            assert rows(s.store,"prediction_report")[0]["id"]=="keep"
        finally:s.llm_coordinator.chat_active=False;s.pending.pop("test",None)


def test_periodic_due_worker_uses_phone_time_and_shutdown_cancels(reliable_server,clock,monkeypatch):
    s=reliable_server;s.store.clear_all()
    s.store.create("reminders",{"text":"Check kiln temperature","due_datetime":"2032-04-02T08:01:00+05:30"})
    notices=[];monkeypatch.setattr(s,"due_scheduler",DueScheduler(s.store,notices.append))
    async def run():
        clock("2032-04-02T08:02:00+05:30")
        task=asyncio.create_task(s.due_worker());s.worker_tasks.append(task)
        await asyncio.sleep(1.1)
        assert len(notices)==1
        await s.stop_workers()
        assert task.cancelled() and s.worker_tasks==[]
        clock("2032-04-03T08:02:00+05:30")
        await asyncio.sleep(0)
        assert len(notices)==1
    asyncio.run(run())


def candidate(topic="Migratory birds",query=None):
    return {"topic":topic,"query":query or topic,"reason":"Follow-up","confidence":.9,
            "tool":"web_search","kind":"search","args":{"query":query or topic}}


@pytest.mark.parametrize("topic",["Migratory birds","Public transport","\u9676\u82b8"])
def test_prefilter_requires_fresh_complete_request_coverage(clock,topic):
    c=candidate(topic)
    record={"coverage":{"tool":c["tool"],"args":c["args"]},"created_at":"2032-04-02T07:00:00+05:30",
            "expires_at":"2032-04-02T09:00:00+05:30","topic":topic,"summary":"A partial mention of "+topic}
    def filtered(report):return Prefilter().run([c],[report],["Existing knowledge mentions "+topic])
    assert filtered(record)==[]
    assert Prefilter().run([c],[],["Existing knowledge mentions "+topic])==[c]
    for bad in ({**record,"coverage":{"tool":"web_search","args":{"query":topic+" accessibility"}}},
                {**record,"expires_at":"2032-04-02T07:30:00+05:30"},
                {**record,"created_at":"2032-04-03T07:00:00+05:30"},
                {"topic":topic,"created_at":record["created_at"]},
                {**record,"expires_at":"bad"}):
        assert filtered(bad)==[c]


def test_prefetch_stores_coverage_only_after_success(store,clock):
    c=candidate("Archive opening hours")
    c.update(tool="notes_get",kind="lookup",args={"keyword":"Archive"})
    executor=PrefetchExecutor(make_tools(store),None,store)
    report=executor.run(c)["report"]
    assert report["coverage"]=={"tool":"notes_get","args":{"keyword":"Archive"}}
    assert datetime.fromisoformat(report["expires_at"])>phone_clock.now()
    executor.tools["notes_get"]=lambda **kw:{"ok":False,"error":"Unavailable"}
    assert executor.run(c)["report"] is None
    assert len(rows(store,"prediction_report"))==1


@pytest.mark.parametrize("path",["memory","tools","plain"])
def test_all_inline_deliveries_render_and_no_profile_is_invented(store,clock,monkeypatch,path):
    from harness.agent import stages
    monkeypatch.setattr(AgentPipeline,"_make_memory",lambda _:None)
    worker=IdlePipeline(None,store,SimpleNamespace(memory=None),lambda:{},lambda n:None)
    for ident,topic,summary in [("a","Ceramics supplies","Clay supplier hours"),("b","Ceramics studio","Kiln booking slots"),
                                ("c","Orchestra rehearsal","Rehearsal hall")]:
        put(store,"idle_delivery",{"id":ident,"topic":topic,"summary":summary,"decision":"queue","created_at":phone_clock.iso()})
    monkeypatch.setattr(hooks,"on_turn_start",worker.take_inline)
    monkeypatch.setattr(hooks,"on_turn_end",lambda **kw:None)
    monkeypatch.setattr(stages.Gate,"run",lambda *a,**kw:{"answerable":path=="memory"})
    monkeypatch.setattr(stages.ToolPlanner,"run",decisions([{"app":"notes","action":"read","request":"Read notes"}] if path=="tools" else []))
    monkeypatch.setattr(stages.AppPlanner,"run",lambda *a,**kw:{"calls":[{"tool":"notes_get","args":{}}],"question":""})
    class Model:
        def __init__(self):self.prompts=[]
        def chat(self,messages,**kw):self.prompts.extend(m["content"] for m in messages);return "Here is the answer"
        def chat_json(self,*a,**kw):return {}
    model=Model();pipe=AgentPipeline(model,store,lambda:{})
    result=asyncio.run(pipe.run("Ceramics plans"))
    assert "Clay supplier hours" in result["answer"] and "Kiln booking slots" in result["answer"]
    assert "Rehearsal hall" not in result["answer"]
    assert worker.take_inline("Ceramics")==[]
    assert len(worker.take_inline("Orchestra"))==1
    assert all("Asha" not in p and "Bengaluru" not in p for p in model.prompts)
    assert any("No user profile information available" in p for p in model.prompts)


def test_inline_claim_is_atomic_and_ignores_old_or_dismissed_reports(store,clock):
    worker=IdlePipeline(None,store,SimpleNamespace(memory=None),lambda:{},lambda n:None)
    for ident,changes in [("fresh",{}),("old",{"created_at":"2032-04-01T00:00:00+05:30"}),
                          ("dismissed",{"decision":"dismissed"})]:
        put(store,"idle_delivery",{"id":ident,"topic":"Museum access","summary":"Opening times",
            "decision":"queue","created_at":phone_clock.iso(),**changes})
    with ThreadPoolExecutor(2) as pool:
        claimed=list(pool.map(worker.take_inline,["Museum visit","Museum visit"]))
    assert sorted(len(items) for items in claimed)==[0,1]
    assert all(not item.get("delivered_at") for item in rows(store,"idle_delivery") if item["id"]!="fresh")


def test_failed_memory_retries_on_settings_save_and_reports_status(reliable_server,monkeypatch):
    s=reliable_server
    pipe=AgentPipeline.__new__(AgentPipeline);pipe.memory=None;pipe.memory_error="Memory unavailable: offline"
    calls=[]
    def make():
        calls.append(s.load_settings()["embedding_model"])
        pipe.memory_error=""
        return SimpleNamespace(current_topic=None,current_messages=[])
    monkeypatch.setattr(pipe,"_make_memory",make)
    monkeypatch.setattr(s,"pipeline",pipe)
    client=TestClient(s.app)
    assert "offline" in client.get("/api/settings").json()["embedding_warning"]
    assert client.put("/api/settings",json={"embedding_model":"offline-vector"}).status_code==200
    assert calls==["offline-vector"] and pipe.memory is not None and hooks._memory is pipe.memory
    assert client.put("/api/settings",json={"temperature":.5}).status_code==200
    assert calls==["offline-vector"]  # A healthy unchanged store is not rebuilt.


def test_memory_init_failure_is_visible_and_embedding_binding_is_immutable(monkeypatch):
    import httpx
    import memory.memory_system as module
    settings={"endpoint":"http://fake.invalid","embedding_model":"spectral-v1"}
    captured=[];requests=[]
    monkeypatch.setattr(httpx,"get",lambda *a,**kw:SimpleNamespace(json=lambda:{"models":[{"name":"spectral-v1"}]}))
    def init(*args,**kwargs):
        captured.append((args,kwargs))
        if len(captured)==1:raise OSError("Storage temporarily locked")
        return SimpleNamespace()
    monkeypatch.setattr(module,"MemorySystem",init)
    pipe=AgentPipeline.__new__(AgentPipeline);pipe.settings_provider=lambda:settings;pipe.llm=None
    assert pipe._make_memory() is None and "Storage temporarily locked" in pipe.memory_error
    assert pipe._make_memory() is not None and pipe.memory_error==""
    assert captured[-1][0][0]=="asha"  # Stored identity is intentionally unchanged.
    embed=captured[-1][1]["embedding_function"]
    settings.update(endpoint="http://other.invalid",embedding_model="spectral-v2")
    def post(url,**kw):
        requests.append((url,kw["json"]))
        return SimpleNamespace(raise_for_status=lambda:None,json=lambda:{"embeddings":[[1,2,3]]})
    monkeypatch.setattr(httpx,"post",post)
    assert [list(vector) for vector in embed(["Wetland survey"])]==[[1,2,3]]
    assert requests==[("http://fake.invalid/api/embed",{"model":"spectral-v1","input":["Wetland survey"]})]


def test_ui_has_no_invented_personal_identity():
    root=Path(__file__).resolve().parents[1]/"ui"
    for name in ("app.js","index.html"):
        text=(root/name).read_text(encoding="utf-8")
        assert "Asha" not in text and "Bengaluru" not in text


def test_embedding_spaces_reembed_without_deleting_old_vectors_or_json(tmp_path):
    # Chroma keeps process-global Rust/HNSW caches for every test database. Give
    # this multi-space migration case its own runtime rather than sharing cache
    # eviction state with unrelated stores from the rest of the suite.
    result=subprocess.run([sys.executable,"-c",
        "from pathlib import Path; import sys; from harness.tests.test_reliability import _embedding_space_case; _embedding_space_case(Path(sys.argv[1]))",
        str(tmp_path)],cwd=Path(__file__).resolve().parents[2],capture_output=True,text=True,encoding="utf-8",timeout=45)
    assert result.returncode==0,result.stdout+result.stderr


def _embedding_space_case(tmp_path):
    from chromadb.utils.embedding_functions import EmbeddingFunction
    from memory.vector_store import VectorStore
    class Embed(EmbeddingFunction):
        def __init__(self,identity=None,dimensions=3,fail=False):
            self.memory_identity=identity;self.dimensions=dimensions;self.fail=fail;self.inputs=[]
        def __call__(self,input):
            if self.fail:raise RuntimeError("offline embedding failure")
            self.inputs.extend(input)
            return [[float(len(text)%7)+1]*self.dimensions for text in input]
        def name(self):return "reliability-fake"
    cfg=StorageConfig(data_dir=tmp_path)
    old=VectorStore("asha",cfg,Embed())
    for kind,text in [("knowledge","Tidal survey"),("conversations","Cello recital"),("preferences","Accessible seating")]:
        getattr(old,"_"+kind).add(ids=[kind],documents=[text],metadatas=[{"topic":text}])
    # Independent authoritative JSON data must not change during embedding migration.
    from memory.profile_store import ProfileStore
    profile=ProfileStore("asha",cfg);profile.update({"interests":["Botanical illustration"]})
    before=profile.file_path.read_bytes()
    first=VectorStore("asha",cfg,Embed("model-a",4))
    manifest=Path(first.persist_dir)/"embedding_space.json";committed=manifest.read_bytes()
    second_embed=Embed("model-b",6);second=VectorStore("asha",cfg,second_embed)
    assert set(second_embed.inputs)=={"Tidal survey","Cello recital","Accessible seating"}
    for kind in ("knowledge","conversations","preferences"):
        assert getattr(old,"_"+kind).count()==getattr(first,"_"+kind).count()==getattr(second,"_"+kind).count()==1
    assert second.search_knowledge("Marine records")
    unchanged=Embed("model-b",6)
    assert VectorStore("asha",cfg,unchanged)._knowledge.count()==1 and unchanged.inputs==[]
    with pytest.raises(RuntimeError,match="offline embedding failure"):
        VectorStore("asha",cfg,Embed("model-c",7,fail=True))
    assert json.loads(manifest.read_text(encoding="utf-8"))["identity"]=="model-b"
    assert profile.file_path.read_bytes()==before
    assert committed!=manifest.read_bytes()
    # Switching back copies the latest documents, including deletions, never a stale cache.
    second._knowledge.delete(ids=["knowledge"])
    third=VectorStore("asha",cfg,Embed("model-a",4))
    assert third._knowledge.count()==0 and first._knowledge.count()==1 and old._knowledge.count()==1
