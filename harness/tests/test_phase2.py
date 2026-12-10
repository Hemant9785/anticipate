import asyncio
import pytest

from harness.agent.idle import PrefetchExecutor, delivery_decision
from harness.agent.llm import LLMCoordinator
from harness.agent.loops import create_loop, put, rows
from harness.agent.watcher import check_timeouts, on_incoming_message
from harness.apps.store import PhoneStore, make_tools
from harness.clock import phone_clock


class FakeLLM:
    def __init__(self,outcome="yes"):self.outcome=outcome
    def chat_json(self,messages,**kwargs):
        text=" ".join(m["content"] for m in messages)
        if "one-line answer" in text:return {"requires_reply":True,"intent":"will Rohan join the Goa trip?"}
        if "Classify the reply" in text:return {"outcome":self.outcome,"resolved":self.outcome in {"yes","no"},"detail":"Rohan replied","extracted":{"date":"2026-12-20"}}
        return {}


def test_idle_executor_rejects_non_read_tools(tmp_path):
    store=PhoneStore(tmp_path/"phone.db");tools=make_tools(store)
    executor=PrefetchExecutor(tools,None,store)
    with pytest.raises(ValueError,match="only permits"):
        executor.run({"topic":"create note","tool":"notes_create","args":{"title":"x","body":"x"}})


def test_idle_does_not_acquire_llm_during_chat():
    c=LLMCoordinator();c.chat_active=True
    assert asyncio.run(c.idle_stage(lambda:"called")) is None


def test_push_score_delivery_thresholds():
    assert delivery_decision(70)=="push"
    assert delivery_decision(69)=="queue"
    assert delivery_decision(40)=="queue"
    assert delivery_decision(39)=="drop"
    assert delivery_decision(60,65,35)=="queue"


def test_reply_stages_artifact_then_accepts_without_early_calendar_write(tmp_path):
    store=PhoneStore(tmp_path/"phone.db")
    with store._conn() as c:c.execute("DELETE FROM items")
    llm=FakeLLM("yes")
    sent={"id":"msg1","contact":"Rohan","body":"Can you join Goa on 2026-12-20?"}
    loop=create_loop(store,llm,"Rohan",sent,"Invite Rohan to Goa on 2026-12-20","Goa trip")
    artifacts=on_incoming_message(store,llm,{"id":"reply1","contact":"Rohan","body":"Yes!","direction":"incoming"})
    assert rows(store,"open_loops")[0]["status"]=="replied"
    assert artifacts[0]["kind"]=="calendar_event"
    assert store.list("calendar")["items"]==[]
    payload=artifacts[0]["payload"]
    assert payload["start_time"]==payload["end_time"]==""
    payload={**payload,"start_time":"11:20"}  # user supplies the missing time
    result=make_tools(store)["calendar_create_event"](**payload)
    assert result["ok"] and store.list("calendar")["items"][0]["date"]=="2026-12-20"


def test_timeout_nudge_once_and_unrelated_keeps_loop_open(tmp_path):
    store=PhoneStore(tmp_path/"phone.db")
    with store._conn() as c:c.execute("DELETE FROM items")
    try:
        loop=create_loop(store,FakeLLM(),"Rohan",{"id":"m2","contact":"Rohan","body":"Goa?"},"Goa trip")
        artifacts=on_incoming_message(store,FakeLLM("unrelated"),{"id":"r2","contact":"Rohan","body":"Did you see the match?","direction":"incoming"})
        assert artifacts==[] and rows(store,"open_loops")[0]["status"]=="open"
        phone_clock.advance(hours=25)
        assert len(check_timeouts(store))==1
        assert check_timeouts(store)==[]
    finally:phone_clock.reset()


def test_dismissed_proposal_is_not_recreated_for_duplicate_reply(tmp_path):
    store=PhoneStore(tmp_path/"phone.db")
    with store._conn() as c:c.execute("DELETE FROM items")
    llm=FakeLLM("yes")
    create_loop(store,llm,"Rohan",{"id":"m3","contact":"Rohan","body":"Join Goa 2026-12-20"},"Goa trip 2026-12-20","Goa trip")
    incoming={"id":"reply3","contact":"Rohan","body":"Yes","direction":"incoming"}
    artifact=on_incoming_message(store,llm,incoming)[0]
    artifact["status"]="dismissed";put(store,"proposed_artifacts",artifact)
    assert on_incoming_message(store,llm,incoming)==[]
    assert len(rows(store,"proposed_artifacts"))==1


def test_idle_stage_runs_again_after_a_chat_turn_ends():
    import asyncio
    from harness.agent.llm import LLMCoordinator

    async def scenario():
        c = LLMCoordinator()
        await c.chat_begin(); c.chat_end()
        return await c.idle_stage(lambda: "ran")

    assert asyncio.run(scenario()) == "ran"
