from datetime import datetime, timedelta

from harness.agent.llm import extract_json
from harness.agent.registry import APPS, REGISTRY
from harness.agent.stages import ActionGate, Executor, Gate, order_steps, substitute_refs
from harness.clock import PhoneClock
from harness.clock import phone_clock
from harness.agent.stages import TopicMonitor, memory_as_of
import pytest


def test_clock_advance_set_reset():
    c=PhoneClock();real=c.now();c.advance(hours=1);assert abs((c.now()-real).total_seconds()-3600)<2
    c.set("2025-01-02T03:04:00+05:30");assert c.now().year==2025
    assert c.reset()["is_mocked"] is False


def test_registry_schema_and_action_classification():
    expected={"calendar_get_events","calendar_create_event","calendar_delete_event","messages_send","messages_get","notes_create","notes_get","notes_delete","alarm_create","alarm_get","alarm_delete","reminder_create","reminder_get","reminder_delete","web_search"}
    assert set(REGISTRY)==expected
    assert all(entry["parameters"]["type"]=="object" and entry["kind"] in {"read","write_self","outward"} for entry in REGISTRY.values())
    assert APPS["web"]["label"]=="Browser"
    assert all(entry["action"] in {"read","create","delete"} for entry in REGISTRY.values())
    assert REGISTRY["messages_send"]["action"]=="create"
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


def test_memory_saved_time_prefixes_plain_facts_and_shared_profile(monkeypatch):
    monkeypatch.setattr(phone_clock,"now",lambda:datetime.fromisoformat("2026-12-10T12:00:00+05:30"))
    class LLM:
        def chat_json(self,messages,**kwargs):
            self.prompt=messages[-1]["content"]
            return {"memory_sufficient":True,"must_execute":False}
    llm=LLM()
    memories=[{"content":"Saved knowledge","updated_at":"2026-12-09T04:56:04+00:00","created_at":"2026-01-01T00:00:00+00:00"},
              {"facts":[{"entity":"Fact one","created_at":"2026-12-09T10:26:04+05:30"},
                        {"entity":"Fact two","metadata":{"timestamp":"2026-12-09T22:26:04+05:30"}}]},
              {"summary":"Metadata date","metadata":{"updated_at":"2026-12-09T10:26:04+05:30"}},
              {"profile":"Likes clear answers","updated_at":"2026-12-01T10:00:00+05:30"}]
    result=Gate(llm).run("What is known?",memories,phone_clock.iso())
    prefix="As of 9 December 2026, 10:26:04 am: "
    assert prefix+"Saved knowledge" in llm.prompt
    assert prefix+"Fact one" in llm.prompt
    assert "As of 9 December 2026, 10:26:04 pm: Fact two" in llm.prompt
    assert prefix+"Metadata date" in llm.prompt
    assert result["memory_content"].count("As of ")==5
    assert result["assistant_memory_content"].count("As of ")==5
    assert "As of 1 December 2026, 10:00:00 am: Likes clear answers" in result["memory_content"]
    for key in ("memory_content","assistant_memory_content"):
        assert "Memory may be out of date; use web search or the phone's apps for current information." in result[key]
        assert result[key].endswith(Gate.LIVE_SOURCE_NOTE)
    assert "Likes clear answers" in result["memory_content"]
    assert result["memory_content"] == result["assistant_memory_content"]


@pytest.mark.parametrize("item",[{"content":"Undated information"},
    {"content":"Undated information","metadata":{"expires_at":"2027-01-01T00:00:00+05:30"}},
    {"content":"Undated information","updated_at":"invalid"}])
def test_memory_without_saved_time_does_not_invent_an_as_of_date(item,monkeypatch):
    monkeypatch.setattr(phone_clock,"now",lambda:datetime.fromisoformat("2026-12-10T12:00:00+05:30"))
    class Planning:
        def run(self,query): return {"memory_sufficient":True,"must_execute":False}
    result=Gate(planning_agent=Planning()).run("What is known?",[item],phone_clock.iso())
    for key in ("memory_content","assistant_memory_content"):
        assert "Undated information" in result[key] and "As of " not in result[key]


@pytest.mark.parametrize("timestamp,clock",[("2026-12-09T10:26:04","10:26:04 am"),
    ("2026-12-09T04:56:04Z","10:26:04 am"),
    ("2026-12-09T00:00:00+05:30","12:00:00 am"),
    ("2026-12-09T12:00:00+05:30","12:00:00 pm")])
def test_saved_time_uses_phone_timezone_and_twelve_hour_clock(timestamp,clock,monkeypatch):
    monkeypatch.setattr(phone_clock,"now",lambda:datetime.fromisoformat("2026-12-10T12:00:00+05:30"))
    assert memory_as_of({"created_at":timestamp})=="As of 9 December 2026, "+clock+": "


@pytest.mark.parametrize("topic,shown",[("General","None yet"),("Research","Research")])
def test_topic_monitor_general_has_no_subject_yet(topic,shown):
    class LLM:
        def chat_json(self,messages,**kwargs): self.prompt=messages[-1]["content"]; return {}
    llm=LLM()
    TopicMonitor(llm).run("Save that answer",topic)
    assert "Current topic: "+shown+"\n" in llm.prompt
    assert "A message that only refers back to the previous answer or asks to act on it stays on the current topic." in llm.prompt


class _Verdict:
    def __init__(self,verdict): self.verdict=verdict
    def run(self,query): return {"memory_context":"","search_queries":[],**self.verdict}


@pytest.mark.parametrize("verdict,answerable",[
    ({"memory_sufficient":True,"must_execute":False,"needs_app_state":True},False),
    ({"memory_sufficient":True,"must_execute":False,"needs_app_state":False},True),
    ({"memory_sufficient":True,"must_execute":False},True),
    ({"memory_sufficient":True,"must_execute":True,"needs_app_state":False},False)])
def test_answers_that_depend_on_phone_apps_are_never_taken_from_memory(verdict,answerable):
    result=Gate(None,_Verdict(verdict)).run("Prepare me for the day",[],phone_clock.iso())
    assert result["answerable"] is answerable
    assert result["must_execute"] is (not answerable)


def test_planner_and_gate_prompts_think_as_the_user():
    from core.prompts import Prompts
    from harness.agent.prompts_p2 import TOOL_PLANNER
    assert "Think as the user would on their own phone" in TOOL_PLANNER
    assert "reads may cover any app" in TOOL_PLANNER
    assert "needs_app_state" in Prompts.PLANNING
    assert "needs_app_state" in Prompts.PLANNING.split("Output format")[1]
