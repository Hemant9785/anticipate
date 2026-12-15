import asyncio
import json

from harness.agent.pipeline import NOTHING_CHANGED, AgentPipeline
from harness.apps.store import PhoneStore


class FakeLLM:
    def __init__(self):self.calls=0
    def chat_json(self,messages,**kwargs):
        self.calls+=1
        prompt=" ".join(m["content"] for m in messages)
        if "You are a topic monitoring assistant." in prompt:return {"is_same_topic":True,"new_topic":"General"}
        if "List, in the order they must run" in prompt:
            items=[{"app":"reminders","action":"create","request":"Call Mom tomorrow"}]
            progress=json.loads(messages[-1]["content"])["done_so_far"]
            return {"steps":items if progress=="None." else []}
        if "Plan calls for this app" in prompt:return {"calls":[{"tool":"reminder_create","args":{"text":"Call Mom","due_datetime":"2026-12-10T18:00"}}],"question":""}
        if "Summarize only supported" in prompt:return {"facts":[{"text":"A reminder was set to call Mom.","tier":"durable"}]}
        return {"profile_updates":{},"extracted_facts":[]}
    def chat(self,messages,**kwargs):return "I added a reminder to call Mom."


class FakeMemory:
    def __init__(self):self.writes=[];self.vector_store=self;self.facts=[]
    def search_knowledge(self,*a,**k):return []
    def get_all_facts(self):return []
    def add_knowledge(self,*args):self.writes.append(args)
    def submit_update(self,request):self.writes.append(request.data);return type("R",(),{"success":True})()
    def add_facts(self,*a,**k):pass


def test_pipeline_end_to_end_with_confirmation(tmp_path):
    store=PhoneStore(tmp_path/"phone.db")
    with store._conn() as c:c.execute("DELETE FROM items")
    mem=FakeMemory();llm=FakeLLM();events=[];cards=[]
    async def emit(e):events.append(e)
    async def confirm(card):cards.append(card);return {"decision":"approve","args":card["args"]}
    pipe=AgentPipeline(llm,store,lambda:{"model":"fake","temperature":0.3,"num_ctx":8192,"auto_approve_write_self":False},memory=mem,web_search=lambda **k:{"ok":True,"results":[]})
    result=asyncio.run(pipe.run("Remind me to call Mom tomorrow",emit=emit,request_confirmation=confirm))
    assert result["answer"]=="I added a reminder to call Mom."
    assert [x["stage"] for x in result["trace"]]==["TopicMonitor","Gate","ToolPlanner","AppPlanner","ActionGate","Executor","Observer","Assistant","MemoryWriter"]
    assert cards[0]["tool"]=="reminder_create"
    assert store.list("reminders")["items"][0]["text"]=="Call Mom"
    assert mem.writes
    assert any(e.get("type")=="final" for e in events)


def test_plain_approve_without_args_still_runs_the_tool(tmp_path):
    """The server returns args=None when the user just clicks Approve; the planned args must be used."""
    store=PhoneStore(tmp_path/"phone.db")
    with store._conn() as c:c.execute("DELETE FROM items")
    async def emit(e):pass
    async def confirm(card):return {"decision":"approve","args":None}
    pipe=AgentPipeline(FakeLLM(),store,lambda:{"model":"fake","temperature":0.3,"num_ctx":8192,"auto_approve_write_self":False},memory=FakeMemory(),web_search=lambda **k:{"ok":True,"results":[]})
    asyncio.run(pipe.run("Remind me to call Mom tomorrow",emit=emit,request_confirmation=confirm))
    assert store.list("reminders")["items"][0]["text"]=="Call Mom"


def test_empty_plan_is_answered_directly_not_with_a_canned_failure(tmp_path):
    class NoToolLLM(FakeLLM):
        def chat_json(self,messages,**kwargs):
            prompt=" ".join(m["content"] for m in messages)
            if "List, in the order they must run" in prompt:return {"steps":[]}
            return super().chat_json(messages,**kwargs)
        def chat(self,messages,**kwargs):return "15% of 2,400 is 360."
    store=PhoneStore(tmp_path/"phone.db")
    async def emit(e):pass
    async def confirm(card):return {"decision":"approve","args":None}
    pipe=AgentPipeline(NoToolLLM(),store,lambda:{"model":"fake","temperature":0.3,"num_ctx":8192,"auto_approve_write_self":False},memory=FakeMemory(),web_search=lambda **k:{"ok":True,"results":[]})
    result=asyncio.run(pipe.run("What's 15% of 2,400?",emit=emit,request_confirmation=confirm))
    assert result["answer"]=="15% of 2,400 is 360."


class ReadThenWriteLLM(FakeLLM):
    """The plan lists the same read twice before the change that depends on it."""
    plans=0
    def chat_json(self,messages,**kwargs):
        prompt=" ".join(m["content"] for m in messages)
        if "List, in the order they must run" in prompt:
            self.plans+=1
            read={"app":"calendar","action":"read","request":"Find the audit"}
            create={"app":"reminders","action":"create","request":"Call Mom tomorrow"}
            return {"steps":[read,read,create]}
        if "Plan calls for this app" in prompt and "Calendar, read" in prompt:
            return {"calls":[{"tool":"calendar_get_events","args":{}}],"question":""}
        return super().chat_json(messages,**kwargs)


def _run(tmp_path,llm,decision="approve"):
    store=PhoneStore(tmp_path/"phone.db")
    with store._conn() as c:c.execute("DELETE FROM items")
    async def emit(e):pass
    async def confirm(card):return {"decision":decision,"args":None}
    pipe=AgentPipeline(llm,store,lambda:{"model":"fake","temperature":0.3,"num_ctx":8192,"auto_approve_write_self":False},memory=FakeMemory(),web_search=lambda **k:{"ok":True,"results":[]})
    return asyncio.run(pipe.run("Check the audit and remind me to call Mom",emit=emit,request_confirmation=confirm)),store


def test_reply_cannot_claim_a_rejected_change(tmp_path):
    class Stubborn(FakeLLM):
        def chat_json(self,messages,**kwargs):
            if "Read an assistant's reply" in messages[0]["content"]:return {"claims_change":True}
            return super().chat_json(messages,**kwargs)
    result,store=_run(tmp_path,Stubborn(),decision="reject")
    assert result["answer"]==NOTHING_CHANGED
    assert not store.list("reminders")["items"]


def test_a_repeated_read_does_not_drop_the_change_still_owed(tmp_path):
    llm=ReadThenWriteLLM(); result,store=_run(tmp_path,llm)
    assert llm.plans==1
    assert result["tools_used"]==["calendar_get_events","reminder_create"]
    assert store.list("reminders")["items"][0]["text"]=="Call Mom"
