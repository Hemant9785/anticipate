from datetime import datetime, timedelta

from harness.apps.store import PhoneStore, make_tools


def toolset(tmp_path):
    store=PhoneStore(tmp_path/"phone.db")
    with store._conn() as c:c.execute("DELETE FROM items")
    return store,make_tools(store,lambda query,max_results=5:{"ok":True,"results":[{"title":query,"url":"https://example.test","snippet":"result"}]})


def test_calendar_crud_and_filters(tmp_path):
    store,t=toolset(tmp_path)
    a=t["calendar_create_event"](title="Coffee Priya",date="2026-12-10",start_time="09:00",location="Indiranagar")
    t["calendar_create_event"](title="Dentist",date="2026-12-13",start_time="14:00")
    assert a["ok"]
    assert len(t["calendar_get_events"](start_date="2026-12-09",end_date="2026-12-11",keyword="coffee")["events"])==1
    assert t["calendar_delete_event"](event_id=a["item"]["id"])["ok"]
    assert not t["calendar_delete_event"](event_id="missing")["ok"]


def test_messages_send_and_combined_filters(tmp_path):
    _,t=toolset(tmp_path)
    a=t["messages_send"](to="Rohan",body="Goa booking ready")
    t["messages_send"](to="Priya",body="Goa maybe",)
    t["messages_send"](to="Rohan",body="other")
    start=a["item"]["timestamp"][:10]
    result=t["messages_get"](contact="Rohan",start_date=start,end_date=start,keyword="booking",direction="outgoing")
    assert len(result["messages"])==1


def test_note_alarm_reminder_crud(tmp_path):
    _,t=toolset(tmp_path)
    note=t["notes_create"](title="Books",body="Read Water book")
    assert t["notes_get"](keyword="water")["notes"]
    assert t["notes_get"](note_id=note["item"]["id"])["notes"]
    assert t["notes_delete"](note_id=note["item"]["id"])["ok"]
    alarm=t["alarm_create"](time="06:15",label="Run",repeat="weekdays")
    assert t["alarm_get"]()["alarms"]
    assert t["alarm_delete"](alarm_id=alarm["item"]["id"])["ok"]
    reminder=t["reminder_create"](text="Call Mom",due_datetime="2026-12-10T18:00")
    assert t["reminder_get"](keyword="mom",status="open")["reminders"]
    assert t["reminder_delete"](reminder_id=reminder["item"]["id"])["ok"]


def test_bad_arguments_return_errors(tmp_path):
    _,t=toolset(tmp_path)
    assert not t["calendar_create_event"](title="",date="bad",start_time="bad")["ok"]
    assert not t["messages_send"](to="",body="hi")["ok"]
    assert not t["calendar_get_events"](start_date="bad")["ok"]
    assert not t["messages_get"](direction="sideways")["ok"]
    assert not t["notes_delete"](note_id="")["ok"]
    assert not t["alarm_create"](time="25:99")["ok"]
    assert not t["reminder_create"](text="test",due_datetime="soon")["ok"]


def test_web_tool_and_registry_safe_failures(tmp_path):
    _,t=toolset(tmp_path)
    assert t["web_search"](query="Bengaluru")["results"][0]["title"]=="Bengaluru"
    broken=make_tools(PhoneStore(tmp_path/"other.db"),lambda **kw:(_ for _ in ()).throw(RuntimeError("offline")))
    assert broken["web_search"](query="test")["ok"] is False
