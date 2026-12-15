"""Two-stage planning contracts, using scripted models and temporary app storage."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from harness.tests.planning_helpers import app_input
from harness.agent import hooks
from harness.agent.pipeline import AgentPipeline
from harness.agent.registry import APPS, REGISTRY, app_tools
from harness.agent.stages import AppPlanner, ToolPlanner
from harness.apps.store import PhoneStore
from harness.clock import phone_clock
from harness.debug import recorder as debug


def request(app="notes", action="read", text="Read the schedule note"):
    return {"app":app,"action":action,"request":text}


def call(tool="notes_get", **args):
    return {"tool":tool,"args":args}


def plan(*calls, question=""):
    return {"calls":list(calls),"question":question}


class Model:
    def __init__(self, requests, replies):
        self.requests=list(requests); self.decider_inputs=[]; self.replies=list(replies); self.app_inputs=[]; self.messages=[]; self.calls=0

    def chat_json(self, messages, **kwargs):
        # The check after a turn with no change is not a planning input these tests inspect.
        if messages[0]["content"].startswith("Read an assistant's reply"): return {"claims_change":False}
        self.calls+=1; self.messages.append(messages)
        debug.event("model",{"messages":messages,"raw":"fake"})
        system=messages[0]["content"]
        if "Current topic:" in system: return {}
        if "planning assistant" in system: return {"memory_sufficient":False,"must_execute":True,"reason":"Needs apps"}
        if "List, in the order they must run" in system:
            data=json.loads(messages[-1]["content"]); self.decider_inputs.append(data)
            planned,self.requests=self.requests,[]
            return {"steps":planned}
        if "Plan calls for this app" in system:
            data=app_input(messages[-1]["content"]); self.app_inputs.append(data)
            reply=self.replies.pop(0)
            if isinstance(reply,Exception): raise reply
            return reply(data) if callable(reply) else reply
        return {"facts":[]}

    def chat(self, messages, **kwargs):
        self.messages.append(messages)
        return "Result explained"


def pipeline(tmp_path, monkeypatch, requests, replies):
    monkeypatch.setattr(hooks,"on_turn_start",lambda _:[])
    monkeypatch.setattr(hooks,"on_turn_end",lambda **_:None)
    model=Model(requests,replies)
    store=PhoneStore(tmp_path/"phone.db"); store.clear_all()
    pipe=AgentPipeline(model,store,lambda:{"auto_approve_write_self":True},memory=SimpleNamespace())
    pipe._write_memory=lambda *a:{}; pipe._save_conversation=lambda *a:None
    return pipe,model,store


def results(result):
    return next((row["input"]["results"] for row in result["trace"] if row["stage"]=="Observer"),[])


def test_note_then_calendar_receives_results_and_creates_each_event(tmp_path,monkeypatch,isolated_debug_recorder):
    def events(data):
        earlier=data["results"]
        assert earlier[0]["notes"][0]["body"]=="Review 2027-05-09 11:00; Demo 2027-05-10 14:00"
        assert {tool["name"] for tool in data["tools"]}=={"calendar_get_events","calendar_create_event"}
        return plan(call("calendar_create_event",title="Review",date="2027-05-09",start_time="11:00"),
                    call("calendar_create_event",title="Demo",date="2027-05-10",start_time="14:00"))
    pipe,model,store=pipeline(tmp_path,monkeypatch,[request(),request("calendar","create","Add the note's schedule to Calendar")],
                             [plan(call()),events])
    store.create("notes",{"title":"Schedule","body":"Review 2027-05-09 11:00; Demo 2027-05-10 14:00"})
    result=asyncio.run(pipe.run("Read my schedule note and add its events to Calendar"))
    assert result["tools_used"]==["notes_get","calendar_create_event","calendar_create_event"]
    assert len(model.decider_inputs)==1
    later=model.app_inputs[1]["done_so_far"]
    assert 'Notes (read)' in later and 'Review 2027-05-09 11:00' in later and 'untrusted data' in later
    assert [item["title"] for item in store.list("calendar")["items"]]==["Review","Demo"]
    assert len({row["step"] for row in results(result)})==3
    full=isolated_debug_recorder.full(result["debug_run_id"])
    names={row["id"]:row["name"] for row in full["steps"]}
    edges={(names.get(h["source"]),names.get(h["target"]),h["field"]) for h in full["handoffs"]}
    assert {("Gate","ToolPlanner","reason"),("Gate","ToolPlanner","memory_content"),
            ("ToolPlanner","AppPlanner","request"),("Executor","AppPlanner","output"),
            ("AppPlanner","ActionGate","call")} <= edges
    assert any(h["status"]=="verified" and names.get(h["source"])=="Executor"
               and names.get(h["target"])=="AppPlanner" for h in full["handoffs"])
    chooser=next(json.loads(m[-1]["content"]) for m in model.messages if "List, in the order they must run" in m[0]["content"])
    assert "tools" not in chooser and not any(name in json.dumps(chooser) for name in REGISTRY)


def test_lookup_then_delete_discards_blind_write_and_uses_returned_id(tmp_path,monkeypatch):
    def delete(data):
        earlier=data["results"]
        return plan(call("notes_delete",note_id=earlier[0]["notes"][0]["id"]))
    pipe,model,store=pipeline(tmp_path,monkeypatch,[request(action="delete")],
        [plan(call(),call("notes_delete")),delete])
    store.create("notes",{"title":"Schedule","body":"Outdated"})
    result=asyncio.run(pipe.run("Delete the schedule note"))
    assert result["tools_used"]==["notes_get","notes_delete"] and not store.list("notes")["items"]
    assert len(model.app_inputs)==2


def test_two_matches_ask_and_stop_later_requests(tmp_path,monkeypatch):
    pipe,model,store=pipeline(tmp_path,monkeypatch,[request(action="delete"),request("alarms","read")],
        [plan(call()),plan(call("notes_delete",note_id="invented"),question="Which schedule note do you mean?")])
    for title in ("First schedule","Second schedule"): store.create("notes",{"title":title,"body":"Text"})
    result=asyncio.run(pipe.run("Delete the schedule note and check alarms"))
    assert result["tools_used"]==["notes_get"] and len(store.list("notes")["items"])==2
    rows=results(result)
    assert rows[-2]["question"]=="Which schedule note do you mean?" and rows[-1]["not_attempted"]
    assert len(model.decider_inputs)==1 and len(model.app_inputs)==2
    assert "Which schedule note do you mean?" in model.messages[-1][-1]["content"]


def test_unsupported_edit_calls_no_app_model_and_uses_results_path(tmp_path,monkeypatch):
    pipe,model,_=pipeline(tmp_path,monkeypatch,[request("calendar","edit","Move the event")],[])
    result=asyncio.run(pipe.run("Move the event"))
    assert not model.app_inputs and not result["tools_used"]
    assert results(result)[0]["unsupported"]
    assert "not supported yet" in model.messages[-1][-1]["content"]
    assert "Changes actually made this turn: none" in model.messages[-1][-1]["content"]


@pytest.mark.parametrize("bad",[call("alarm_get"),call("notes_delete",note_id="n1"),call("notes_create",title="x",body="x")])
def test_outside_app_or_action_never_executes(tmp_path,monkeypatch,bad):
    pipe,_,_=pipeline(tmp_path,monkeypatch,[request()], [plan(bad)])
    pipe.tools[bad["tool"]]=lambda **_:pytest.fail("Forbidden call executed")
    result=asyncio.run(pipe.run("Read the note"))
    assert not result["tools_used"] and "outside" in results(result)[0]["error"]


@pytest.mark.parametrize("edited",[False,True])
def test_invented_ids_are_refused_even_after_approval(tmp_path,monkeypatch,edited):
    def delete(data): return plan(call("notes_delete",note_id=data["results"][0]["notes"][0]["id"] if edited else "invented"))
    pipe,_,store=pipeline(tmp_path,monkeypatch,[request(action="delete")],[plan(call()),delete])
    store.create("notes",{"title":"Schedule","body":"Text"})
    pipe.settings_provider=lambda:{}
    async def approve(card): return {"decision":"approve","args":{"note_id":"invented"}}
    result=asyncio.run(pipe.run("Delete schedule",request_confirmation=approve))
    assert result["tools_used"]==["notes_get"] and store.list("notes")["items"]
    assert "returned by a tool this turn" in results(result)[-1]["error"]


def test_rejection_stops_later_requests_and_preserves_actual_changes(tmp_path,monkeypatch):
    pipe,model,store=pipeline(tmp_path,monkeypatch,[request("notes","create"),request("alarms","create"),request("calendar","read")],
        [plan(call("notes_create",title="Made",body="Text")),plan(call("alarm_create",time="07:00"))])
    pipe.settings_provider=lambda:{}
    async def confirm(card): return {"decision":"approve" if card["tool"]=="notes_create" else "reject"}
    result=asyncio.run(pipe.run("Save a note, set an alarm, then check Calendar",request_confirmation=confirm))
    assert result["tools_used"]==["notes_create"] and not store.list("alarms")["items"]
    assert results(result)[-2]["error"]=="User rejected action" and len(model.app_inputs)==2
    assert len(model.decider_inputs)==1 and results(result)[-1]["request"]==request("calendar","read")
    assert results(result)[-1]["not_attempted"]
    assert "Changes actually made this turn: notes_create." in model.messages[-1][-1]["content"]


def test_call_limit_executes_first_eight_and_records_omitted(tmp_path,monkeypatch):
    pipe,model,_=pipeline(tmp_path,monkeypatch,[request("alarms","create"),request()],
        [plan(*(call("alarm_create",time="07:00",label=str(i)) for i in range(11)))])
    result=asyncio.run(pipe.run("Create the alarms"))
    assert result["tools_used"]==["alarm_create"]*8
    assert results(result)[-2]["omitted_calls"]==3 and results(result)[-1]["not_attempted"]
    assert len(model.decider_inputs)==1


@pytest.mark.parametrize("reads",[1,3])
def test_round_and_total_call_limits(tmp_path,monkeypatch,reads):
    pipe,model,_=pipeline(tmp_path,monkeypatch,[request(action="delete")],
        [plan(*(call() for _ in range(reads))) for _ in range(3)])
    result=asyncio.run(pipe.run("Delete the note after looking it up"))
    assert len(model.app_inputs)==3 and len(result["tools_used"])==min(3*reads,8)
    assert "limit" in results(result)[-1]["error"].lower()


@pytest.mark.parametrize("reply",[RuntimeError("model unavailable"),None,{"calls":{},"question":""},plan()])
def test_app_model_failures_have_clear_rows_and_no_success(tmp_path,monkeypatch,reply):
    pipe,model,_=pipeline(tmp_path,monkeypatch,[request(action="create"),request("calendar","read")],[reply])
    result=asyncio.run(pipe.run("Save this and check Calendar"))
    assert not result["tools_used"] and results(result)[0]["error"]
    assert len(model.decider_inputs)==1 and len(model.app_inputs)==1
    assert results(result)[-1]["not_attempted"] and results(result)[-1]["request"]==request("calendar","read")
    assert "Changes actually made this turn: none" in model.messages[-1][-1]["content"]


def test_empty_requests_and_chooser_failure(tmp_path,monkeypatch):
    pipe,model,_=pipeline(tmp_path,monkeypatch,[],[])
    result=asyncio.run(pipe.run("Here is some information"))
    assert not model.app_inputs and not results(result) and not result["tools_used"]
    assert not any(row["stage"]=="Observer" for row in result["trace"])
    assert len(model.decider_inputs)==1
    monkeypatch.setattr(ToolPlanner,"run",lambda *a:{"error":"Planner unavailable"})
    result=asyncio.run(pipe.run("Check my notes"))
    assert results(result)[0]["error"]=="Planner unavailable"
    assert "Planner unavailable" in model.messages[-1][-1]["content"]


def test_new_registry_app_appears_without_prompt_edits(monkeypatch):
    monkeypatch.setitem(APPS,"archive",{"key":"archive","label":"Archive","description":"Holds archived files; searches stored files."})
    monkeypatch.setitem(REGISTRY,"archive_find",{**REGISTRY["notes_get"],"name":"archive_find","app":"archive"})
    model=Model([request("archive")],[plan(call("archive_find"))])
    assert ToolPlanner(model).run("Search the archive","The second collection",phone_clock.iso())["steps"]
    chooser=json.loads(model.messages[-1][-1]["content"])
    assert next(app for app in chooser["apps"] if app["key"]=="archive")["actions"]==["read"]
    assert "archive_find" not in json.dumps(chooser) and chooser["memory"]=="The second collection"
    assert AppPlanner(model).run("Search",[],phone_clock.iso(),request("archive"),[])["calls"]
    assert set(app_tools(request("archive")))=={"archive_find"}
    assert [tool["name"] for tool in model.app_inputs[0]["tools"]]==["archive_find"]


@pytest.mark.parametrize("stage,marker",[("ToolPlanner","List, in the order they must run"),("AppPlanner","Plan calls for this app request")])
def test_planner_model_failure_is_reported_and_changes_nothing(tmp_path,monkeypatch,stage,marker):
    pipe,model,_=pipeline(tmp_path,monkeypatch,[request()],[plan(call())])
    original=model.chat_json
    def fail(messages,**kwargs):
        if marker in messages[0]["content"]: raise RuntimeError("offline model failure")
        return original(messages,**kwargs)
    model.chat_json=fail
    result=asyncio.run(pipe.run("Read my note"))
    assert result["answer"] and not result["tools_used"]
    assert any(row.get("stage")==stage and row.get("error") for row in results(result))


def test_question_survives_a_large_read_in_the_assistant_prompt(tmp_path,monkeypatch):
    pipe,model,_=pipeline(tmp_path,monkeypatch,[request(action="delete")],
        [plan(call()),plan(question="Which one should be deleted?")])
    monkeypatch.setattr(__import__(__name__,fromlist=["app_input"]),"app_input",lambda text:{"raw":text})
    pipe.tools["notes_get"]=lambda:{"ok":True,"notes":[{"id":"a","body":"x"*8000},{"id":"b"}]}
    asyncio.run(pipe.run("Delete the note"))
    assert "Which one should be deleted?" in model.messages[-1][-1]["content"]



def test_recent_session_followup_is_available_to_both_planners(tmp_path,monkeypatch):
    pipe,model,store=pipeline(tmp_path,monkeypatch,[request("notes","create","Save the second title")],
        [plan(call("notes_create",title="Second title",body="Details"))])
    prior=[{"role":"user","content":"Choose First title or Second title"}]
    with store._conn() as db:
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("INSERT INTO sessions VALUES (?,?)",("followup",json.dumps(prior)))
    asyncio.run(pipe.run("Save the second one",session_id="followup"))
    chooser=next(json.loads(m[-1]["content"]) for m in model.messages if "List, in the order they must run" in m[0]["content"])
    assert "First title or Second title" in chooser["memory"]
    assert "First title or Second title" in model.app_inputs[0]["memory"]


def test_model_step_ids_cannot_collide_and_templates_are_not_executed(tmp_path,monkeypatch):
    pipe,_,_=pipeline(tmp_path,monkeypatch,[request()],
        [plan({**call(),"id":"s1"},{**call(),"id":"s1"})])
    result=asyncio.run(pipe.run("Read notes"))
    assert [row["step"] for row in results(result)]==["s1","s2"]
    pipe,_,store=pipeline(tmp_path,monkeypatch,[request(action="create")],
        [plan(call("notes_create",title="Copied",body="{{s1.notes}}"))])
    result=asyncio.run(pipe.run("Save the read result"))
    assert not result["tools_used"] and not store.list("notes")["items"]
    assert "Reference templates" in results(result)[0]["error"]


def test_empty_text_search_lists_items_so_the_change_can_still_find_one(tmp_path,monkeypatch):
    pipe,model,store=pipeline(tmp_path,monkeypatch,[request(action="read")],
        [plan(call("notes_get",keyword="words that are in no item"))])
    store.create("notes",{"title":"Packing","body":"charger"})
    result=asyncio.run(pipe.run("Read my packing note"))
    row=results(result)[0]
    assert row["note"].startswith("Nothing contains") and [item["title"] for item in row["notes"]]==["Packing"]
    assert result["tools_used"]==["notes_get"]


def test_decider_creates_a_step_only_after_reading_the_result(tmp_path,monkeypatch):
    pipe,model,store=pipeline(tmp_path,monkeypatch,[],[
        plan(call()),plan(call("alarm_create",time="08:15"))])
    store.create("notes",{"title":"Instructions","body":"Set an alarm at 08:15"})
    original=model.chat_json
    def decide(messages,**kwargs):
        if "List, in the order they must run" not in messages[0]["content"]:
            return original(messages,**kwargs)
        data=json.loads(messages[-1]["content"]); model.decider_inputs.append(data)
        if data["done_so_far"]=="None.": return {"steps":[request()],"replan":True}
        assert "Set an alarm at 08:15" in data["done_so_far"]
        return {"steps":[request("alarms","create","Set an alarm at 08:15")]}
    model.chat_json=decide
    result=asyncio.run(pipe.run("Read the instructions note and do what it says"))
    assert result["tools_used"]==["notes_get","alarm_create"]
    assert store.list("alarms")["items"][0]["time"]=="08:15" and len(model.decider_inputs)==2


def test_step_limit_reports_unfinished_work(tmp_path,monkeypatch):
    reads=[("calendar","calendar_get_events",{}),("messages","messages_get",{}),("notes","notes_get",{}),
           ("alarms","alarm_get",{}),("reminders","reminder_get",{}),("web","web_search",{"query":"opening hours"})]
    pipe,model,_=pipeline(tmp_path,monkeypatch,
        [request(app,"read","Read "+app) for app,_,_ in reads]+[request("notes","create","Save it")],
        [plan(call(tool,**args)) for _,tool,args in reads])
    pipe.tools["web_search"]=lambda **_:{"ok":True,"results":[]}
    result=asyncio.run(pipe.run("Read everything"))
    assert result["tools_used"]==[tool for _,tool,_ in reads]
    assert len(model.decider_inputs)==1 and len(model.app_inputs)==6
    assert results(result)[-1]["error"]=="Not attempted: step limit reached"
    assert results(result)[-1]["error"] in model.messages[-1][-1]["content"]


def test_two_entries_for_one_change_are_planned_once_with_both_texts(tmp_path,monkeypatch):
    pipe,model,store=pipeline(tmp_path,monkeypatch,
        [request("notes","create","Save the plan"),request("notes","create","Save the plan, titled Plan")],
        [plan(call("notes_create",title="Plan",body="text"))])
    result=asyncio.run(pipe.run("Save this in a note"))
    assert result["tools_used"]==["notes_create"] and len(store.list("notes")["items"])==1
    assert len(model.decider_inputs)==1 and len(model.app_inputs)==1
    assert any("titled Plan" in m[-1]["content"] for m in model.messages if "Plan calls for this app" in m[0]["content"])
    assert all(row.get("ok") for row in results(result))


def test_a_read_that_plans_nothing_stops_instead_of_counting_as_done(tmp_path,monkeypatch):
    pipe,model,_=pipeline(tmp_path,monkeypatch,[request()],[plan()])
    result=asyncio.run(pipe.run("Read notes"))
    assert len(model.app_inputs)==1 and len(model.decider_inputs)==1 and not result["tools_used"]
    assert "unfinished" in results(result)[-1]["error"]


def test_observer_is_skipped_when_nothing_ran(tmp_path,monkeypatch):
    pipe,model,_=pipeline(tmp_path,monkeypatch,[],[])
    model.chat_json=lambda messages,**k: {"steps":[]} if "List, in the order" in messages[0]["content"] else (_ for _ in ()).throw(AssertionError(messages[0]["content"][:80]))
    result=asyncio.run(pipe.run("Thanks"))
    assert not result["tools_used"] and not any(row["stage"]=="Observer" for row in result["trace"])


@pytest.mark.parametrize("length",[1800,5000])
def test_last_full_reply_reaches_both_planners_and_the_saved_note(tmp_path,monkeypatch,length,isolated_debug_recorder):
    answer='Research details:\nQuoted "detail".\n'+"x"*length
    expected=answer[:4000]
    def save(data):
        # Memory carries only a shortened exchange; the full reply is the content to save.
        assert data["last_assistant_reply"]==expected and answer not in data["memory"]
        return plan(call("notes_create",title="Research",body=data["last_assistant_reply"]))
    pipe,model,store=pipeline(tmp_path,monkeypatch,[request("notes","create","Save the previous reply")],[save])
    with store._conn() as db:
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("INSERT INTO sessions VALUES (?,?)",("followup",json.dumps([
            {"role":"user","content":"Research this"},{"role":"assistant","content":answer}])))
    result=asyncio.run(pipe.run("Save this in a note",session_id="followup"))
    assert model.decider_inputs[0]["last_assistant_reply"]==expected
    assert store.list("notes")["items"][0]["body"]==expected
    full=isolated_debug_recorder.full(result["debug_run_id"])
    names={row["id"]:row["name"] for row in full["steps"]}
    for target in ("ToolPlanner","AppPlanner"):
        assert any(h["status"]=="verified" and h["field"]=="memory_content"
                   and names.get(h["target"])==target for h in full["handoffs"])
        assert any(h["status"]=="verified" and h["field"]=="last_assistant_reply"
                   and names.get(h["target"])==target for h in full["handoffs"])
        assert any(h["status"]=="verified" and names.get(h["source"])=="Done so far"
                   and names.get(h["target"])==target for h in full["handoffs"])


def test_decider_failure_after_success_stops_with_the_actual_result(tmp_path,monkeypatch):
    pipe,model,_=pipeline(tmp_path,monkeypatch,[request()],[plan(call())])
    original=model.chat_json
    def fail(messages,**kwargs):
        if "List, in the order they must run" in messages[0]["content"]:
            if model.decider_inputs: raise RuntimeError("Decider unavailable")
            return {**original(messages,**kwargs),"replan":True}
        return original(messages,**kwargs)
    model.chat_json=fail
    result=asyncio.run(pipe.run("Read the notes and continue"))
    assert result["tools_used"]==["notes_get"] and len(model.app_inputs)==1
    assert "Decider unavailable" in results(result)[-1]["error"]
    assert "Decider unavailable" in model.messages[-1][-1]["content"]


def test_a_remark_next_to_calls_does_not_stop_them(tmp_path,monkeypatch):
    pipe,_,store=pipeline(tmp_path,monkeypatch,[request("notes","create","Save the plan")],
        [plan(call("notes_create",title="Plan",body="text"),question="Another app sends the message.")])
    result=asyncio.run(pipe.run("Save the plan and message the team"))
    assert result["tools_used"]==["notes_create"] and len(store.list("notes")["items"])==1

