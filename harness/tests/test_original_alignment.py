import asyncio
import json
from datetime import timedelta

from core.config import AgentModelConfig
from core.models import MemoryUpdateRequest, UpdateType
from harness.agent.idle import IdlePipeline, PrefetchExecutor, Predictor
from harness.agent.pipeline import AgentPipeline
from harness.agent.stages import Gate
from harness.apps.store import PhoneStore, make_tools
from harness.clock import phone_clock
from memory.memory_system import MemorySystem
from memory.memory_update_agent import MemoryUpdateAgent


class PlanFake:
    def __init__(self, verdict): self.verdict=verdict
    def run(self, query): return dict(self.verdict)


class Index:
    def __init__(self): self.hashes={}; self.records={}
    def exists_by_hash(self, value): return value in self.hashes
    def insert(self, item): self.hashes[item["content_hash"]]=item["id"]; self.records[item["id"]]=item
    def update_record(self, doc_id, content_hash, summary_preview, source_url):
        for h,ident in list(self.hashes.items()):
            if ident==doc_id: del self.hashes[h]
        self.hashes[content_hash]=doc_id
        self.records[doc_id].update(content_hash=content_hash,summary_preview=summary_preview,source_url=source_url)


class Collection:
    def __init__(self, vector): self.vector=vector
    def get(self, where=None, include=None):
        ids=[x for x,d in self.vector.docs.items() if not where or all(d["metadata"].get(k)==v for k,v in where.items())]
        return {"ids":ids,"documents":[self.vector.docs[x]["content"] for x in ids],"metadatas":[self.vector.docs[x]["metadata"] for x in ids]}


class Vector:
    def __init__(self): self.docs={}; self._knowledge=Collection(self)
    def search_knowledge(self,query,n_results=1): return []
    def add_knowledge(self,doc_id,content,metadata): self.docs[doc_id]={"content":content,"metadata":dict(metadata)}
    def update(self,doc_id,content,metadata,collection): self.docs[doc_id]={"content":content,"metadata":dict(metadata)}; return True


class DuplicateLLM:
    def chat_json(self,messages,**kwargs): return {"decision":"skip"}


def test_memory_update_agent_deduplicates_and_refreshes_volatile_key():
    vec,index=Vector(),Index()
    agent=MemoryUpdateAgent(vec,index,None,DuplicateLLM(),AgentModelConfig(model="fake"))
    def request(text,metadata):
        return MemoryUpdateRequest(UpdateType.ADD_KNOWLEDGE,"test","asha",{"content":text,"summary":text,"metadata":metadata})
    agent.process(request("Rohan likes Goa",{"tier":"durable"}))
    agent.process(request("Rohan likes Goa",{"tier":"durable"}))
    assert len(vec.docs)==1
    expiry1=(phone_clock.now()+timedelta(hours=1)).isoformat()
    agent.process(request("Calendar event Goa",{"tier":"volatile","app":"calendar","source_id":"evt1","idempotency_key":"same-event","expires_at":expiry1}))
    expiry2=(phone_clock.now()+timedelta(hours=2)).isoformat()
    agent.process(request("Calendar event Goa",{"tier":"volatile","app":"calendar","source_id":"evt1","idempotency_key":"same-event","expires_at":expiry2}))
    matches=[x for x in vec.docs.values() if x["metadata"].get("idempotency_key")=="same-event"]
    assert len(matches)==1 and matches[0]["metadata"]["expires_at"]==expiry2


def test_add_facts_merges_near_duplicate_entity_names():
    class Fact:
        def __init__(self,entity,attributes): self.entity=entity;self.attributes=dict(attributes)
        def merge_attributes(self,attrs): self.attributes.update(attrs)
    class Store:
        def __init__(self): self.items={}
        def _normalize_entity_name(self,name): return " ".join(name.casefold().split())
        def get_all_facts(self): return list(self.items.values())
        def add_facts_from_extraction(self,items,source_topic=""):
            for x in items:
                f=self.items.get(x["entity"])
                if f:f.merge_attributes(x.get("attributes",{}))
                else:self.items[x["entity"]]=Fact(x["entity"],x.get("attributes",{}))
            return len(items)
    memory=MemorySystem.__new__(MemorySystem);memory._fact_store=Store()
    memory.add_facts([{"entity":"Goa","attributes":{"place":"India"}}])
    memory.add_facts([{"entity":"Goa trip","attributes":{"date":"December"}}])
    assert len(memory.get_all_facts())==1
    assert memory.get_all_facts()[0].attributes=={"place":"India","date":"December"}


def test_sufficient_calendar_question_takes_assistant_path_without_tool_plan(tmp_path):
    class FakeLLM:
        calls=0
        def chat_json(self,messages,**kwargs):
            self.calls+=1;p=messages[-1]["content"]
            if "Current topic:" in p:return {"is_same_topic":True,"new_topic":"General"}
            if "current memory system" in p.lower():
                return {"memory_sufficient":True,"reason":"known","search_queries":[],"memory_context":"Asha prefers morning appointments."}
            return {"profile_updates":{},"extracted_facts":[]}
        def chat(self,messages,**kwargs):return "You prefer morning appointments."
    class Profile:
        def to_prompt_text(self):return "Profile: Asha"
    class Mem:
        current_topic="General"
        vector_store=type("VS",(),{"search_knowledge":lambda self,*a:[]})()
        def get_all_facts(self):return []
        def get_user_profile(self):return Profile()
        def get_all_topics(self):return []
        def get_current_messages_formatted(self):return ""
        def get_topic_running_summary(self,*a):return ""
        def submit_update(self,*a):return type("R",(),{"success":True})()
        def set_current_topic(self,topic):self.current_topic=topic
        def append_interaction_to_topic(self,*a,**k):pass
    async def run():
        pipe=AgentPipeline(FakeLLM(),PhoneStore(tmp_path/"phone.db"),lambda:{},memory=Mem())
        return await pipe.run("What appointment time do I prefer on my calendar?")
    result=asyncio.run(run())
    stages=[x["stage"] for x in result["trace"]]
    assert "Assistant" in stages and "ToolPlanner" not in stages
    assert result["answer"]=="You prefer morning appointments."


def test_expiry_sweep_deletes_only_expired_volatile(tmp_path):
    now=phone_clock.now()
    class CollectionStub:
        def get(self,include=None): return {"ids":["old","fresh","durable"],"metadatas":[
            {"tier":"volatile","expires_at":(now-timedelta(seconds=1)).isoformat()},
            {"tier":"volatile","expires_at":(now+timedelta(hours=1)).isoformat()},
            {"tier":"durable","expires_at":(now-timedelta(seconds=1)).isoformat()}]}
    class VecStub:
        _knowledge=CollectionStub()
        def __init__(self):self.deleted=[]
        def delete(self,ident,collection):self.deleted.append((ident,collection))
    class Mem: pass
    class Pipe: pass
    mem=Mem();mem.vector_store=VecStub();pipe=Pipe();pipe.memory=mem
    idle=IdlePipeline(None,PhoneStore(tmp_path/"phone.db"),pipe,lambda:{},lambda x:None)
    assert idle._sweep_expired()==1 and mem.vector_store.deleted==[("old","knowledge")]


def test_prefetch_search_uses_original_planner_and_report_prompts(tmp_path):
    store=PhoneStore(tmp_path/"phone.db");seen=[]
    class Fake:
        def chat_json(self,messages,**kwargs):
            p=messages[-1]["content"];seen.append(p)
            if "Search planning" in p or "search strategy" in p.lower(): return {"queries":[{"query":"Goa weather"},{"query":"Goa travel advisories"},{"query":"ignored third"}]}
            return {"queries":[{"query":"Goa weather"},{"query":"Goa travel advisories"}]}
        def chat(self,messages,**kwargs): seen.append(messages[-1]["content"]);return "Research report on Goa weather and logistics."
    tools={"web_search":lambda query,max_results=5:{"ok":True,"results":[{"title":query,"url":"https://example.test/"+str(len(seen)),"snippet":"Current useful result"}]}}
    result=PrefetchExecutor(tools,None,store,Fake()).run({"kind":"search","topic":"Goa trip logistics","tool":"web_search","query":"Goa trip logistics","args":{"query":"Goa trip logistics"}})
    assert result["report"]["summary"].startswith("Research report")
    assert len(result["report"]["sources"])==2
    assert any("plan a search strategy" in x.lower() and "existing information" in x.lower() for x in seen)
    assert any("search results" in x.lower() for x in seen)


def test_predictor_has_context_and_pipeline_topk_facts():
    class LLM:
        def __init__(self):self.prompts=[]
        def chat_json(self,messages,**kwargs):
            self.prompts.append(messages[-1]["content"]);return {"predictions":[]}
    llm=LLM(); turns=[{"query":"Plan Goa trip with Rohan","answer":"Rohan can join","topic":"Goa trip"}]
    Predictor(llm).run(turns,["Goa trip"],[{"topic":"Older report"}],"Role: traveler")
    prompt=llm.prompts[0]
    assert "Plan Goa trip with Rohan" in prompt and "Role: traveler" in prompt and "Older report" in prompt
    class Fact:
        def __init__(self,e,a):self.entity=e;self.entity_type="place";self.attributes=a;self.relationship=""
        def to_dict(self):return {"entity":self.entity,"entity_type":self.entity_type,"attributes":self.attributes}
    class Profile:
        def to_prompt_text(self):return "Role: traveler"
    class VS:
        def search_knowledge(self,*args):return []
    class Mem:
        vector_store=VS()
        def get_all_facts(self):return [Fact("Rohan",{"trip":"Goa"}),Fact("Goa trip",{"month":"December"})]+[Fact("Unrelated "+str(i),{"x":"y"}) for i in range(12)]
        def get_user_profile(self):return Profile()
    pipe=AgentPipeline(llm,None,lambda:{},memory=Mem())
    retrieved=pipe._retrieve("Rohan Goa trip")
    facts=retrieved[0]["facts"]
    assert len(facts)<=8 and {f["entity"] for f in facts}>={"Rohan","Goa trip"}
    assert retrieved[1]["profile"]=="Role: traveler"


def test_turn_end_persists_interactions_for_predictor(tmp_path):
    from harness.agent import hooks
    store=PhoneStore(tmp_path/"phone.db")
    hooks.configure(store,None,idle=None,memory=None)
    hooks.on_turn_end(query="Plan Goa with Rohan",answer="Rohan can join",trace=[],topic="Goa trip")
    class LLM:
        def __init__(self):self.prompt=""
        def chat_json(self,messages,**kwargs):self.prompt=messages[-1]["content"];return {"predictions":[]}
    class Pipe: memory=None
    idle=IdlePipeline(None,store,Pipe(),lambda:{},lambda x:None);idle._load_turns()
    model=LLM();Predictor(model).run(idle.interactions,["Goa trip"],[{"topic":"Previous report"}],"Profile: traveler")
    assert "Plan Goa with Rohan" in model.prompt and "Profile: traveler" in model.prompt and "Previous report" in model.prompt
