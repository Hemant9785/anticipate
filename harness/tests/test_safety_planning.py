"""Batch 4: provenance, execution intent, plan structure, references and settings (offline)."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from core.config import StorageConfig
from core.models import UserFact
from harness.agent import hooks
from harness.agent.egress import check_egress, private_memory_texts
from harness.agent.idle import PrefetchExecutor, Prefilter
from harness.agent.pipeline import AgentPipeline
from harness.agent.registry import REGISTRY, app_tools
from harness.agent.stages import ActionGate, Executor, Gate, ToolPlanner, AppPlanner, validate_call, substitute_refs
from harness.apps.store import PhoneStore
from harness.clock import phone_clock
from memory.fact_store import FactStore
from harness.tests.test_suggest_service import server


class Reply:
    def __init__(self, value): self.value=value; self.calls=0
    def chat_json(self,*args,**kwargs): self.calls+=1; return self.value


@pytest.mark.parametrize("entity,value", [("Observatory booking","RX-481"),("Choir audition","Lina Sethi"),("Clinic appointment","2027-04-13")])
def test_fact_labels_survive_old_files_extraction_merge_and_reload(tmp_path,entity,value):
    cfg=StorageConfig(data_dir=tmp_path)
    path=cfg.get_facts_path("reader")
    path.parent.mkdir(parents=True,exist_ok=True)
    legacy={"entity":entity,"entity_type":"event","attributes":{"reference":value}}
    path.write_text(json.dumps({"facts":{entity.lower():legacy}}),encoding="utf-8")
    facts=FactStore("reader",cfg)
    assert facts.get_fact(entity).metadata["data_class"]=="private"
    facts.add_facts_from_extraction([{"entity":entity,"attributes":{"venue":"West annex"},"metadata":{"data_class":"public"}}])
    reloaded=FactStore("reader",cfg).get_fact(entity)
    assert reloaded.attributes=={"reference":value,"venue":"West annex"}
    assert reloaded.metadata["data_class"]=="private"
    facts.add_facts_from_extraction([{"entity":"Published telescope manual","metadata":{"data_class":"public","app":"web"}}])
    assert FactStore("reader",cfg).get_fact("Published telescope manual").metadata["data_class"]=="public"


@pytest.mark.parametrize("value", ["NX-924","Imani Cruz","9148207365"])
def test_memory_egress_covers_copied_runs_shapes_and_all_arguments(value):
    fact=UserFact("Lab reservation","event",{"reference":value}).to_dict()
    memory=[{"facts":[fact]}]
    args={"query":"Check "+value+" availability"}
    card=check_egress("web_search",args,args,{},REGISTRY,memory)
    assert card["source_memories"]==["Lab reservation"]
    args={"to":value,"body":"Please confirm"}
    assert check_egress("messages_send",args,args,{},REGISTRY,memory)
    assert check_egress("notes_create",{"title":value,"body":"x"},{"title":value,"body":"x"},{},REGISTRY,memory) is None
    public=[{"facts":[{**fact,"metadata":{"data_class":"public","app":"web"}}]}]
    assert check_egress("web_search",args,args,{},REGISTRY,public) is None
    assert check_egress("web_search",{"query":"Lunar eclipse visibility"},{"query":"Lunar eclipse visibility"},{},REGISTRY,memory) is None


def test_privacy_uses_labels_and_source_refs_not_topic_words():
    docs=[{"content":"Distributed systems lecture","metadata":{"source_refs":json.dumps([{"app":"notes","source_id":"n7"}])}},
          {"content":"Secret gardens and personal notes in literature","metadata":{"data_class":"public","source_topic":"Private notes"}}]
    mem=SimpleNamespace(get_all_facts=lambda:[],vector_store=SimpleNamespace(_knowledge=SimpleNamespace(
        get=lambda **k:{"documents":[d["content"] for d in docs],"metadatas":[d["metadata"] for d in docs]})))
    assert private_memory_texts(mem)==["Distributed systems lecture"]
    for doc,expected in zip(docs,[True,False]):
        args={"query":doc["content"]}
        assert bool(check_egress("web_search",args,args,{},REGISTRY,[doc])) is expected


def test_retrieved_private_memory_reaches_action_gate_and_reject_blocks(tmp_path,monkeypatch):
    monkeypatch.setattr(hooks,"on_turn_start",lambda q:[])
    monkeypatch.setattr(hooks,"on_turn_end",lambda **k:None)
    class LLM:
        calls=0
        def chat_json(self,messages,**kwargs):
            self.calls+=1
            text=" ".join(m["content"] for m in messages)
            if "You are a topic monitoring assistant." in text: return {}
            if "List, in the order they must run" in text:
                items=[{"app":"web","action":"read","request":"Check VK-803 online"}]
                progress=json.loads(messages[-1]["content"])["done_so_far"]
                return {"steps":items if progress=="None." else []}
            if "Plan calls for this app" in text: return {"calls":[{"tool":"web_search","args":{"query":"Check VK-803"}}],"question":""}
            if "Summarize only" in text: return {"facts":[]}
            return {"memory_sufficient":True,"must_execute":True}
        def chat(self,*a,**k): self.calls+=1; return "Search was declined."
    memory=SimpleNamespace(retrieve_context=lambda q:[{"content":"VK-803","metadata":{"data_class":"private","app":"notes"}}])
    llm=LLM();pipe=AgentPipeline(llm,PhoneStore(tmp_path/"phone.db"),lambda:{},memory=memory,
        web_search=lambda **k:pytest.fail("Private memory escaped"))
    pipe._write_memory=lambda *a:{};pipe._save_conversation=lambda *a:None
    cards=[]
    async def reject(card): cards.append(card);return {"decision":"reject"}
    result=asyncio.run(pipe.run("Check the reservation online",request_confirmation=reject))
    assert cards[0]["kind"]=="egress" and cards[0]["egress"]["source_memories"]
    assert not result["tools_used"] and llm.calls==7


@pytest.mark.parametrize("value", ["PK-448","Amara Dale"])
def test_idle_blocks_private_values_before_prefetch_and_after_rewrite(tmp_path,value):
    mem=SimpleNamespace(get_all_facts=lambda:[UserFact("Workshop","event",{"reference":value})],get_user_profile=lambda:None)
    def candidate(query): return {"topic":query,"query":query,"kind":"search","tool":"web_search","args":{"query":query},"confidence":.9,"reason":"Upcoming"}
    pre=Prefilter()
    assert pre.run([candidate(value)],[],[],private_texts=private_memory_texts(mem))==[]
    llm=Reply({"queries":[{"query":value}]})
    executor=PrefetchExecutor({"web_search":lambda **k:pytest.fail("Private rewrite escaped")},mem,PhoneStore(tmp_path/"phone.db"),llm)
    assert executor.run(candidate(value))["dropped"] and llm.calls==0
    assert executor.run(candidate("Telescope maintenance"))["dropped"] and llm.calls==1
    # Explicitly public research may execute, even when its topic contains privacy words.
    calls=[]
    executor.llm=None
    executor.tools={"web_search":lambda **args:calls.append(args) or {"ok":True,"results":[]}}
    c=candidate("Personal notes in Renaissance literature");c["kind"]="lookup"
    assert executor.run(c)["result"]["ok"] and len(calls)==1


@pytest.mark.parametrize("query,must_execute", [
    ("Send the rehearsal address to Nia",True),
    ("Which reminders are still open?",True),
    ("Check the current ferry timetable",True),
    ("Which instrument do I play?",False),
    ("What is my preferred soil mix?",False),
])
def test_gate_separates_answerability_from_execution_without_extra_calls(query,must_execute):
    llm=Reply({"memory_sufficient":True,"must_execute":must_execute,"search_queries":[]})
    verdict=Gate(llm).run(query,[{"content":"Previously known information"}],phone_clock.iso())
    assert verdict["memory_sufficient"] is True
    assert verdict["answerable"] is (not must_execute)
    assert verdict["must_execute"] is must_execute and llm.calls==1


@pytest.mark.parametrize("value", [None,"false",0,{},[]])
def test_invalid_execution_intent_cannot_skip_tools(value):
    assert not Gate(Reply({"memory_sufficient":True,"must_execute":value})).run("A request",[],phone_clock.iso())["answerable"]


def step(tool="notes_delete",args=None,**extra):
    return {"id":"s1","tool":tool,"args":{"note_id":"n3"} if args is None else args,**extra}


@pytest.mark.parametrize("plan", [None,[], {"done":False}, {"done":1},
    {"steps":{}},{"steps":"x"},{"steps":[{}]},{"steps":["x"]},{"requests":[]},
    {"steps":[{"app":[],"action":"read","request":"x"}]},
    {"steps":[{"app":"missing","action":"read","request":"x"}]},
    {"steps":[{"app":"notes","action":[],"request":"x"}]},
    {"steps":[{"app":"notes","action":"send","request":"x"}]},
    {"steps":[{"app":"notes","action":"read","request":""}]},
    {"steps":[{"app":"notes","action":"read","request":"x"},{"app":"missing","action":"read","request":"x"}]},
    {"done":True,"steps":[{"app":"notes","action":"read","request":"x"}]}])
def test_malformed_plan_never_crashes_or_keeps_partial_actions(plan):
    llm=Reply(plan)
    result=ToolPlanner(llm).run("Update the workshop schedule",[],phone_clock.iso())
    assert "steps" not in result and result["error"] and llm.calls==1


@pytest.mark.parametrize("call", [None,step(tool=[]),step(args={"note_id":{"id":"n3"}}),
    step(args={}),step(args={"note_id":"n3","extra":True}),
    step(tool="web_search",args={"query":"violin","max_results":True}),
    step(tool="web_search",args={"query":"orchids","max_results":11}),
    step(tool="web_search",args={"query":None}),step(args={"note_id":"{{s9.items.0.id}}"})])
def test_malformed_calls_never_validate(call):
    assert validate_call(call,REGISTRY,{"s1":{"items":[{"id":"n3"}]}})


@pytest.mark.parametrize("tool,args", [("calendar_create_event",{"title":"Robotics fair","date":"2027-05-09","start_time":"11:00"}),
    ("messages_send",{"to":"Elif","body":"Rehearsal starts at noon"}),
    ("web_search",{"query":"Mangrove restoration methods","max_results":3})])
def test_valid_registry_calls_are_unchanged(tool,args):
    request={"app":REGISTRY[tool]["app"],"action":REGISTRY[tool]["action"],"request":"Do the requested task"}
    assert ToolPlanner(Reply({"steps":[request]})).run("Request",[],phone_clock.iso())=={"steps":[request],"replan":False}
    plan={"calls":[{"tool":tool,"args":args}],"question":""}
    assert AppPlanner(Reply(plan)).run("Request",[],phone_clock.iso(),request,[])==plan
    assert validate_call(plan["calls"][0],app_tools(request),{}) is None
    assert ToolPlanner(Reply({"done":True})).run("A statement",[],phone_clock.iso())=={"steps":[],"replan":False}


@pytest.mark.parametrize("tool,key", [("notes_delete","note_id"),("calendar_delete_event","event_id"),("alarm_delete","alarm_id"),("reminder_delete","reminder_id")])
def test_missing_or_ambiguous_reference_never_selects_another_item(tool,key):
    outputs={"s1":{"items":[{"id":"first"},{"id":"second"}]}}
    calls=[];executor=Executor({tool:lambda **args:calls.append(args) or {"ok":True}})
    for path in ("items.8.id","items.id","id","items.1.missing"):
        action=step(tool,{key:"{{s1."+path+"}}"},id="s2")
        assert executor.run_step(action,outputs)["ok"] is False
    assert calls==[]
    valid=step(tool,{key:"{{s1.items.1.id}}"},id="s2")
    assert executor.run_step(valid,outputs)["ok"] and calls==[{key:"second"}]
    with pytest.raises(ValueError,match="Unresolved reference"):
        substitute_refs("{{s1.items.8.id}}",outputs)


def test_bad_approved_args_do_not_execute():
    assert not Executor({"notes_delete":lambda **k:pytest.fail("Invalid edit executed")}).run_step(
        step(args={"note_id":7}),{},prepared=True)["ok"]


def test_incremental_extraction_cannot_drop_user_privacy_or_source_refs(tmp_path):
    facts=FactStore("reader",StorageConfig(data_dir=tmp_path))
    extracted={"extracted_facts":[{"entity":"Ceramics studio","attributes":{"access":"ST-693"},
        "metadata":{"data_class":"public","source_refs":json.dumps([{"app":"notes","source_id":"n4"}])}}]}
    memory=SimpleNamespace(get_topic_running_summary=lambda *a:"",get_user_profile=lambda:SimpleNamespace(to_prompt_dict=lambda:{}),
        add_facts=lambda data,source_topic:facts.add_facts_from_extraction(data,source_topic))
    pipe=AgentPipeline.__new__(AgentPipeline);pipe.llm=Reply(extracted);pipe.memory=memory
    pipe._write_memory("My studio access code is ST-693","Noted",{"facts":[]},[],{})
    fact=facts.get_fact("Ceramics studio")
    assert fact.metadata["data_class"]=="private" and fact.metadata["source"]=="user_conversation"
    assert json.loads(fact.metadata["source_refs"])[0]["source_id"]=="n4"
    assert pipe.llm.calls==1


@pytest.mark.parametrize("tool,args", [("reminder_create",{"text":"Pack the microscope","due_datetime":"2027-03-18T14:00"}),
    ("alarm_get",{})])
def test_memory_sufficient_explicit_action_and_live_request_execute_existing_tool_path(tmp_path,monkeypatch,tool,args):
    monkeypatch.setattr(hooks,"on_turn_start",lambda q:[])
    monkeypatch.setattr(hooks,"on_turn_end",lambda **k:None)
    class LLM:
        calls=0
        def chat_json(self,messages,**kwargs):
            self.calls+=1
            text=" ".join(m["content"] for m in messages)
            if "You are a topic monitoring assistant." in text:return {}
            if "List, in the order they must run" in text:
                items=[{"app":REGISTRY[tool]["app"],"action":REGISTRY[tool]["action"],"request":"Requested task"}]
                progress=json.loads(messages[-1]["content"])["done_so_far"]
                return {"steps":items if progress=="None." else []}
            if "Plan calls for this app" in text:return {"calls":[{"tool":tool,"args":args}],"question":""}
            if "Summarize only" in text:return {"facts":[]}
            return {"memory_sufficient":True,"must_execute":True}
        def chat(self,*a,**k): self.calls+=1;return "Tool result"
    llm=LLM();mem=SimpleNamespace(retrieve_context=lambda q:[{"content":"Previous equipment plans"}])
    pipe=AgentPipeline(llm,PhoneStore(tmp_path/"phone.db"),lambda:{},memory=mem)
    calls=[];pipe.tools[tool]=lambda **kw:calls.append(kw) or {"ok":True}
    pipe._write_memory=lambda *a:{};pipe._save_conversation=lambda *a:None
    async def approve(card):return {"decision":"approve"}
    result=asyncio.run(pipe.run("Set the equipment reminder" if tool=="reminder_create" else "Which alarms are enabled now?",request_confirmation=approve))
    assert result["tools_used"]==[tool] and calls==[args] and llm.calls==(6 if REGISTRY[tool]["kind"]!="read" else 7)


def test_all_setting_types_ranges_and_threshold_relationships(server):
    for key,default in server.DEFAULT.items():
        bad_values=[None,[],{}]
        if type(default) is bool: bad_values += ["false",0,1]
        elif type(default) in (int,float): bad_values += [True,"2",-1,float("inf"),float("nan")]
        else: bad_values += [True,7,""]
        for value in bad_values:
            with pytest.raises(ValueError,match="invalid"): server.save_settings({key:value})
    for update in ({"queue_threshold":80},{"push_threshold":20},{"num_ctx":511},{"suggest_top_k":11},
                   {"temperature":2.1},{"endpoint":"ftp://example.test"},{"unknown":True}):
        with pytest.raises(ValueError): server.save_settings(update)
    valid={**server.DEFAULT,"auto_approve_write_self":True,"idle_auto":True,"suggest_enabled":False,
           "queue_threshold":50,"push_threshold":50,"model":"test-model","endpoint":"https://model.example.test:443"}
    assert server.save_settings(valid)==valid
    assert server.load_settings()==valid
    assert ActionGate("false").classify("notes_delete")["requires_confirmation"]


@pytest.mark.parametrize("raw", [{"model":"kept-model","auto_approve_write_self":"false","idle_auto":"true","num_ctx":{},
    "push_threshold":5,"queue_threshold":90,"suggest_topic_returns":4,"old_extension":{"value":1}},
    [],None,"broken-json"])
def test_saved_bad_settings_load_safely_without_rewriting_user_files(server,raw):
    text=raw if raw=="broken-json" else json.dumps(raw)
    server.SETTINGS_PATH.write_text(text,encoding="utf-8")
    loaded=server.load_settings()
    assert loaded["auto_approve_write_self"] is False and loaded["num_ctx"]>=512
    assert loaded["queue_threshold"]<=loaded["push_threshold"]
    assert server.SETTINGS_PATH.read_text(encoding="utf-8")==text
    if isinstance(raw,dict):
        assert loaded["model"]=="kept-model" and loaded["idle_auto"] is True
        assert loaded["suggest_topic_followups"]==4 and loaded["old_extension"]=={"value":1}


@pytest.mark.parametrize("result,ref", [({"events": [{"id": "e1"}]}, "event_id"), ({"notes": [{"id": "n1"}]}, "id")])
def test_a_single_found_item_resolves_without_an_exact_path(result, ref):
    from harness.agent.stages import substitute_refs
    missing = []
    value = substitute_refs({"x": "{{s1." + ref + "}}"}, {"s1": result}, missing)["x"]
    assert value in {"e1", "n1"} and not missing


@pytest.mark.parametrize("result,ref", [({"events": [{"id": "a"}, {"id": "b"}]}, "event_id"),
                                        ({"events": []}, "event_id"), ({"events": [{"id": "a"}]}, "events.1.id")])
def test_several_none_or_missing_index_never_pick_an_item(result, ref):
    from harness.agent.stages import substitute_refs
    missing = []
    assert substitute_refs({"x": "{{s1." + ref + "}}"}, {"s1": result}, missing)["x"] == "" and missing


def test_stray_words_cannot_hide_extra_decisions_or_bad_requests():
    request={"app":"alarms","action":"create","request":"Set an alarm at 05:45"}
    assert ToolPlanner(Reply({"steps":[request]})).run("set an alarm",[],"")=={"steps":[request],"replan":False}
    for decision in ({"steps":[request,"action"]},{"steps":[request],"action":"read"},
                     {"steps":[{**request,"app":"missing"}]}, {"steps":[request],"done":True}):
        bad=ToolPlanner(Reply(decision)).run("set an alarm",[],"")
        assert "steps" not in bad and bad["error"]


@pytest.mark.parametrize("plan",[{},{"done":True},{"steps":[]}])
def test_empty_decisions_mean_done(plan):
    assert ToolPlanner(Reply(plan)).run("thanks",[],"")=={"steps":[],"replan":False}

