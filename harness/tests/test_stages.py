from datetime import datetime, timedelta

from harness.agent.llm import extract_json
from harness.agent.registry import REGISTRY
from harness.agent.stages import ActionGate, Executor, Gate, order_steps, substitute_refs
from harness.clock import PhoneClock


def test_clock_advance_set_reset():
    c=PhoneClock();real=c.now();c.advance(hours=1);assert abs((c.now()-real).total_seconds()-3600)<2
    c.set("2025-01-02T03:04:00+05:30");assert c.now().year==2025
    assert c.reset()["is_mocked"] is False


def test_registry_schema_and_action_classification():
    expected={"calendar_get_events","calendar_create_event","calendar_delete_event","messages_send","messages_get","notes_create","notes_get","notes_delete","alarm_create","alarm_get","alarm_delete","reminder_create","reminder_get","reminder_delete","web_search"}
    assert set(REGISTRY)==expected
    assert all(entry["parameters"]["type"]=="object" and entry["kind"] in {"read","write_self","outward"} for entry in REGISTRY.values())
    assert REGISTRY["calendar_get_events"]["parameters"]["type"]=="object"
    assert REGISTRY["messages_send"]["kind"]=="outward"
    assert ActionGate().classify("messages_send")["requires_confirmation"]
    assert ActionGate().classify("calendar_create_event")["requires_confirmation"]
    assert not ActionGate(auto_approve=True).classify("notes_create")["requires_confirmation"]
    assert ActionGate(auto_approve=True).classify("messages_send")["requires_confirmation"] is True


def test_json_extraction():
    assert extract_json('```json\n{"steps":[]}\n```')=={"steps":[]}
    assert extract_json('answer: {"answerable":true} thanks')=={"answerable":True}


def test_reference_substitution():
    assert substitute_refs({"body":"Event: {{s1.events.0.title}}","obj":"{{s2.value}}"},{"s1":{"events":[{"title":"Coffee"}]},"s2":{"value":{"x":1}}})=={"body":"Event: Coffee","obj":"{\"x\": 1}"}
    assert Executor({"demo":lambda **kw:{"ok":True,"data":kw}}).run_step({"tool":"demo","args":{"x":"{{s1.id}}"}},{"s1":{"id":"abc"}})["data"]["x"]=="abc"
    assert [x["id"] for x in order_steps([{"id":"s2","depends_on":["s1"]},{"id":"s1","depends_on":[]}])]==["s1","s2"]


def test_gate_uses_planning_verdict_and_filters_expiry_without_regex_routing():
    now=datetime.now().astimezone()
    fresh={"content":"likes Goa","metadata":{"expires_at":(now+timedelta(minutes=1)).isoformat()}}
    stale={"content":"price","metadata":{"expires_at":(now-timedelta(minutes=1)).isoformat()}}
    class Planning:
        def __init__(self,sufficient=True):self.sufficient=sufficient;self.content=""
        def run(self,query):return {"memory_sufficient":self.sufficient,"must_execute":False,"memory_context":"likes Goa","search_queries":[],"reason":"fake"}
    planner=Planning(); gate=Gate(planning_agent=planner)
    result=gate.run("Am I free on my calendar?",[fresh,stale,{"content":"staged","id":"staged_x"}],now.isoformat())
    assert result["answerable"] is True
    assert result["memory_sufficient"] is True
    assert "price" not in result["memory_content"] and "staged" not in result["memory_content"]
    assert "live sources" in result["memory_content"]
    assert Gate(planning_agent=Planning(False)).run("Where do I like?",[fresh],now.isoformat())["answerable"] is False
    class Broken:
        def run(self,query):raise ValueError("bad planning JSON")
    failed=Gate(planning_agent=Broken()).run("Where is it?",[fresh],now.isoformat())
    assert failed["answerable"] is False and "bad planning JSON" in failed["error"]


def test_gate_instantiates_original_planning_agent_with_prompt_and_maps_fake_verdict():
    class FakeLLM:
        def __init__(self,value):self.value=value;self.prompt=""
        def chat_json(self,messages,**kwargs):self.prompt=messages[-1]["content"];return self.value
    now=datetime.now().astimezone().isoformat()
    memory=[{"content":"Goa is the trip destination.","metadata":{}}]
    yes=FakeLLM({"memory_sufficient":True,"must_execute":False,"memory_context":"Goa is the trip destination.","search_queries":[],"reason":"known"})
    no=FakeLLM({"memory_sufficient":False,"memory_context":"Goa is the trip destination.","search_queries":["current calendar"],"reason":"live"})
    assert Gate(yes).run("What is my trip destination?",memory,now)["answerable"] is True
    assert "Phone apps" in yes.prompt and "Goa is the trip destination." in yes.prompt
    assert Gate(no).run("What is on my calendar?",memory,now)["answerable"] is False
