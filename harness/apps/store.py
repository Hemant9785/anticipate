"""SQLite-backed mock phone applications and their agent-facing tools."""
import json
import logging
import sqlite3
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from harness.clock import phone_clock


def _id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _validate_item(app, item):
    """Shared rules for the UI forms and the agent tools. Returns an error string or None; fills defaults."""
    req = {"calendar": ["title", "date", "start_time"], "notes": ["title"], "alarms": ["time"],
           "reminders": ["text", "due_datetime"], "messages": ["contact", "body"]}
    for k in req.get(app, []):
        if not str(item.get(k) or "").strip():
            return f"'{k}' is required"
    try:
        if app == "calendar":
            datetime.strptime(item["date"], "%Y-%m-%d"); datetime.strptime(item["start_time"], "%H:%M")
            if item.get("end_time"):
                datetime.strptime(item["end_time"], "%H:%M")
        if app == "alarms":
            datetime.strptime(item["time"], "%H:%M"); item.setdefault("enabled", True)
        if app == "reminders":
            datetime.fromisoformat(item["due_datetime"]); item.setdefault("status", "open")
        if app == "messages":
            item.setdefault("direction", "outgoing")
    except ValueError as e:
        return f"invalid date/time format: {e}"
    return None


class PhoneStore:
    APPS = ("messages", "calendar", "notes", "alarms", "reminders")

    def __init__(self, db_path=None):
        self.memory_provider = lambda: None
        self.path = Path(db_path or Path(__file__).resolve().parents[1] / "data" / "phone.db")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='items'").fetchone()
            conn.execute("CREATE TABLE IF NOT EXISTS items (app TEXT NOT NULL, id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            for table in ("idle_queue", "prediction_report", "idle_delivery", "open_loops", "proposed_artifacts"):
                conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            if existing:
                # A legacy database may have been deliberately emptied. Never infer
                # initialization from its contents.
                conn.execute("INSERT OR IGNORE INTO meta VALUES('phone_seeded','1')")
            else:
                self.seed_if_empty(conn=conn)

    def _conn(self):
        conn = sqlite3.connect(str(self.path), timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def list(self, app):
        if app not in self.APPS:
            return {"ok": False, "error": "Unknown app"}
        with self._conn() as c:
            rows = c.execute("SELECT data FROM items WHERE app=? ORDER BY rowid", (app,)).fetchall()
        return {"ok": True, "items": [json.loads(r[0]) for r in rows]}

    def get(self, app, item_id):
        with self._conn() as c:
            row = c.execute("SELECT data FROM items WHERE app=? AND id=?", (app, item_id)).fetchone()
        return json.loads(row[0]) if row else None

    def _mutation_result(self, app, result, source_id=None):
        """Retire old snapshots at the shared, post-commit mutation boundary.

        All tool callers and UI/incoming-message routes use these store methods.
        Retirement precedes any observer writes, so this turn's new facts survive.
        """
        memory = self.memory_provider() if result.get("ok") is True else None
        if memory is not None:
            from harness.agent.registry import REGISTRY
            from memory.lifecycle import retire_volatile

            mutable_apps = {spec["app"] for spec in REGISTRY.values()
                            if spec["kind"] in {"write_self", "outward"}}
            for changed_app in sorted(mutable_apps if app is None else mutable_apps & {app}):
                try:
                    retire_volatile(memory, app=changed_app, source_id=source_id)
                except Exception:
                    # A committed phone write must never be reported as failed
                    # (and retried) because the memory backend is unavailable.
                    logging.getLogger(__name__).exception("Snapshot retirement failed for %s", changed_app)
        return result

    def create(self, app, data):
        try:
            if app not in self.APPS or not isinstance(data, dict):
                return {"ok": False, "error": "Invalid app or item"}
            item = dict(data)
            bad = _validate_item(app, item)
            if bad:
                return {"ok": False, "error": bad}
            if app == "alarms":item["schedule_updated_at"] = phone_clock.now().isoformat()
            item["id"] = item.get("id") or _id(app[:-1] if app.endswith("s") else app)
            with self._conn() as c:
                c.execute("INSERT INTO items(app,id,data) VALUES(?,?,?)", (app, item["id"], json.dumps(item, ensure_ascii=False)))
            return self._mutation_result(app, {"ok": True, "item": item}, item["id"])
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def update(self, app, item_id, data):
        try:
            item = self.get(app, item_id)
            if not item:
                return {"ok": False, "error": "Item not found"}
            schedule_changed = app == "alarms" and any(key in data and data[key] != item.get(key) for key in ("time", "repeat", "enabled"))
            item.update(data)
            bad = _validate_item(app, item)
            if bad:
                return {"ok": False, "error": bad}
            if schedule_changed:item["schedule_updated_at"] = phone_clock.now().isoformat()
            item["id"] = item_id
            with self._conn() as c:
                c.execute("UPDATE items SET data=? WHERE app=? AND id=?", (json.dumps(item, ensure_ascii=False), app, item_id))
            return self._mutation_result(app, {"ok": True, "item": item}, item_id)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def delete(self, app, item_id):
        try:
            with self._conn() as c:
                cur = c.execute("DELETE FROM items WHERE app=? AND id=?", (app, item_id))
            return self._mutation_result(app, {"ok": cur.rowcount > 0, **({} if cur.rowcount else {"error": "Item not found"})}, item_id)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def reset(self):
        self.clear_all()
        self.seed_if_empty(force=True)
        return {"ok": True}

    def clear_all(self, app=None):
        """Delete every item (optionally of one app) without re-seeding."""
        with self._conn() as c:
            n = (c.execute("DELETE FROM items WHERE app=?", (app,)) if app else c.execute("DELETE FROM items")).rowcount
        return self._mutation_result(app, {"ok": True, "deleted": n})

    def seed_if_empty(self, force=False, conn=None):
        if conn is None:
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                return self.seed_if_empty(force=force, conn=conn)
        if not force and conn.execute("SELECT 1 FROM meta WHERE key='phone_seeded'").fetchone():return
        today = phone_clock.now().date()
        contacts = ["Rohan", "Mom", "Priya", "Meera", "Dev", "Neha"]
        seeds = {
            "messages": [
                {"contact": "Rohan", "body": "Shall we plan that Goa weekend?", "direction": "incoming", "timestamp": (phone_clock.now()-timedelta(hours=3)).isoformat()},
                {"contact": "Rohan", "body": "Yes! I will check my dates tonight.", "direction": "outgoing", "timestamp": (phone_clock.now()-timedelta(hours=2)).isoformat()},
                {"contact": "Mom", "body": "Don't forget to call your aunt this weekend.", "direction": "incoming", "timestamp": (phone_clock.now()-timedelta(days=1)).isoformat()},
                {"contact": "Priya", "body": "Coffee at Third Wave on Saturday?", "direction": "incoming", "timestamp": (phone_clock.now()-timedelta(days=2)).isoformat()},
                {"contact": "Meera", "body": "Sent you the book recommendations!", "direction": "incoming", "timestamp": (phone_clock.now()-timedelta(days=3)).isoformat()},
                {"contact": "Dev", "body": "The gym class is full this evening.", "direction": "incoming", "timestamp": (phone_clock.now()-timedelta(days=4)).isoformat()},
                {"contact": "Neha", "body": "Thanks for the dinner invite 😊", "direction": "outgoing", "timestamp": (phone_clock.now()-timedelta(days=5)).isoformat()},
            ],
            "calendar": [
                {"title": "Yoga at Cubbon Park", "date": str(today+timedelta(days=1)), "start_time": "07:00", "end_time": "08:00", "location": "Cubbon Park", "notes": "Bring a mat"},
                {"title": "Lunch with Priya", "date": str(today+timedelta(days=3)), "start_time": "13:00", "end_time": "14:00", "location": "Indiranagar", "notes": ""},
                {"title": "Quarterly planning", "date": str(today+timedelta(days=6)), "start_time": "10:00", "end_time": "11:30", "location": "Office", "notes": ""},
                {"title": "Dentist appointment", "date": str(today+timedelta(days=9)), "start_time": "16:30", "end_time": "17:30", "location": "Koramangala", "notes": "Dr Rao"},
                {"title": "Dinner with Rohan", "date": str(today+timedelta(days=13)), "start_time": "19:00", "end_time": "21:00", "location": "Church Street", "notes": ""},
                {"title": "Book club", "date": str(today+timedelta(days=19)), "start_time": "17:00", "end_time": "18:30", "location": "Indiranagar", "notes": ""},
            ],
            "notes": [
                {"title": "Goa packing list", "body": "Sunscreen, swimwear, sandals, charger, book, reusable water bottle."},
                {"title": "Books to read", "body": "The Covenant of Water; Tomorrow, and Tomorrow, and Tomorrow; Sea of Tranquility."},
                {"title": "Gym plan", "body": "Monday: legs. Wednesday: upper body. Friday: full body. Walk on Sundays."},
                {"title": "Wifi passwords", "body": "Example Wi-Fi: DemoNetwork-5G. Guest network: DemoGuest."},
            ],
            "alarms": [{"time": "06:30", "label": "Morning run", "repeat": "weekdays", "enabled": True}, {"time": "07:15", "label": "Weekend wake-up", "repeat": "weekends", "enabled": True}],
            "reminders": [{"text": "Pick up groceries", "due_datetime": (phone_clock.now()+timedelta(hours=5)).isoformat(timespec="minutes"), "status": "open"}, {"text": "Call Mom", "due_datetime": (phone_clock.now()+timedelta(days=2)).isoformat(timespec="minutes"), "status": "open"}, {"text": "Renew metro card", "due_datetime": (phone_clock.now()+timedelta(days=6)).isoformat(timespec="minutes"), "status": "open"}],
        }
        for app, items in seeds.items():
            for item in items:
                _validate_item(app, item)
                item['id'] = _id(app)
                conn.execute("INSERT INTO items VALUES(?,?,?)", (app,item['id'],json.dumps(item,ensure_ascii=False)))
        conn.execute("INSERT OR REPLACE INTO meta VALUES('phone_seeded','1')")


def _ok_required(**kwargs):
    if any(not isinstance(v, str) or not v.strip() for v in kwargs.values()):
        raise ValueError("Required values must be non-empty strings")


def make_tools(store, web_search=None):
    """Return exact, exception-safe agent tool functions."""
    def safe(fn):
        def call(**kwargs):
            try:
                result = fn(**kwargs)
                return result if isinstance(result, dict) and "ok" in result else {"ok": True, "data": result}
            except Exception as e:
                return {"ok": False, "error": str(e)}
        return call

    def calendar_get_events(date=None, start_date=None, end_date=None, keyword=None):
        for value in (date, start_date, end_date):
            if value: datetime.strptime(value, "%Y-%m-%d")
        if start_date and end_date and start_date > end_date: raise ValueError("start_date must be on or before end_date")
        lo = date or start_date
        hi = date or end_date
        items = store.list("calendar")["items"]
        if lo: items = [x for x in items if x.get("date", "") >= lo]
        if hi: items = [x for x in items if x.get("date", "") <= hi]
        if keyword: items = [x for x in items if keyword.lower() in json.dumps(x, ensure_ascii=False).lower()]
        items = [{**x, "weekday": datetime.strptime(x["date"], "%Y-%m-%d").strftime("%A")} if x.get("date") else x for x in items]
        return {"ok": True, "events": items}

    def calendar_create_event(title, date, start_time, end_time=None, location=None, notes=None):
        _ok_required(title=title, date=date, start_time=start_time)
        datetime.strptime(date, "%Y-%m-%d"); datetime.strptime(start_time, "%H:%M")
        if end_time:
            datetime.strptime(end_time, "%H:%M")
            if end_time < start_time: raise ValueError("end_time must not be before start_time")
        return store.create("calendar", dict(title=title, date=date, start_time=start_time, end_time=end_time, location=location or "", notes=notes or ""))

    def calendar_delete_event(event_id):
        _ok_required(event_id=event_id); return store.delete("calendar", event_id)

    def messages_send(to, body):
        _ok_required(to=to, body=body)
        return store.create("messages", dict(contact=to, body=body, direction="outgoing", source="agent", timestamp=phone_clock.iso()))

    def messages_get(contact=None, start_date=None, end_date=None, keyword=None, direction=None):
        for value in (start_date, end_date):
            if value: datetime.strptime(value, "%Y-%m-%d")
        if start_date and end_date and start_date > end_date: raise ValueError("start_date must be on or before end_date")
        if direction and direction not in {"incoming", "outgoing"}: raise ValueError("direction must be incoming or outgoing")
        items = store.list("messages")["items"]
        if contact: items = [x for x in items if x.get("contact", "").lower() == contact.lower()]
        if start_date: items = [x for x in items if x.get("timestamp", "")[:10] >= start_date]
        if end_date: items = [x for x in items if x.get("timestamp", "")[:10] <= end_date]
        if keyword: items = [x for x in items if keyword.lower() in x.get("body", "").lower()]
        if direction: items = [x for x in items if x.get("direction") == direction]
        return {"ok": True, "messages": items}

    def notes_create(title, body):
        _ok_required(title=title, body=body); return store.create("notes", {"title": title, "body": body})

    def notes_get(keyword=None, note_id=None):
        items = store.list("notes")["items"]
        if note_id: items = [x for x in items if x["id"] == note_id]
        if keyword: items = [x for x in items if keyword.lower() in (x.get("title", "") + " " + x.get("body", "")).lower()]
        return {"ok": True, "notes": items}

    def notes_delete(note_id):
        _ok_required(note_id=note_id); return store.delete("notes", note_id)

    def alarm_create(time, label=None, repeat=None):
        _ok_required(time=time); datetime.strptime(time, "%H:%M")
        if repeat and repeat not in {"never","weekdays","weekends","daily"}: raise ValueError("repeat must be never, weekdays, weekends, or daily")
        return store.create("alarms", {"time": time, "label": label or "Alarm", "repeat": repeat or "never", "enabled": True})

    def alarm_get(): return {"ok": True, "alarms": store.list("alarms")["items"]}
    def alarm_delete(alarm_id): _ok_required(alarm_id=alarm_id); return store.delete("alarms", alarm_id)

    def reminder_create(text, due_datetime):
        _ok_required(text=text, due_datetime=due_datetime); datetime.fromisoformat(due_datetime)
        return store.create("reminders", {"text": text, "due_datetime": due_datetime, "status": "open"})

    def reminder_get(keyword=None, status=None):
        if status and status not in {"open","done"}: raise ValueError("status must be open or done")
        items = store.list("reminders")["items"]
        if keyword: items = [x for x in items if keyword.lower() in x.get("text", "").lower()]
        if status: items = [x for x in items if x.get("status") == status]
        return {"ok": True, "reminders": items}
    def reminder_delete(reminder_id): _ok_required(reminder_id=reminder_id); return store.delete("reminders", reminder_id)

    funcs = {"calendar_get_events":calendar_get_events,"calendar_create_event":calendar_create_event,"calendar_delete_event":calendar_delete_event,"messages_send":messages_send,"messages_get":messages_get,"notes_create":notes_create,"notes_get":notes_get,"notes_delete":notes_delete,"alarm_create":alarm_create,"alarm_get":alarm_get,"alarm_delete":alarm_delete,"reminder_create":reminder_create,"reminder_get":reminder_get,"reminder_delete":reminder_delete}
    if web_search: funcs["web_search"] = web_search
    return {name: safe(fn) for name, fn in funcs.items()}
