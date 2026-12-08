import asyncio

from harness.agent.pipeline import AgentPipeline
from harness.apps.store import PhoneStore


class FakeLLM:
    def __init__(self):self.calls=0
    def chat_json(self,messages,**kwargs):
        self.calls+=1
        prompt=" ".join(m["content"] for m in messages)
        if "Current topic:" in prompt:return {"is_same_topic":True,"new_topic":"General"}
        if "Plan only" in prompt:return {"steps":[{"id":"s1","tool":"reminder_create","args":{"text":"Call Mom","due_datetime":"2026-12-10T18:00"},"depends_on":[]}]}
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
    assert [x["stage"] for x in result["trace"]]==["TopicMonitor","Gate","ToolPlanner","ActionGate","Executor","Observer","Assistant","MemoryWriter"]
    assert cards[0]["tool"]=="reminder_create"
    assert store.list("reminders")["items"][0]["text"]=="Call Mom"
    assert mem.writes
    assert any(e.get("type")=="final" for e in events)
