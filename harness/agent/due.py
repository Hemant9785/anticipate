"""Local occurrence tracking. No model calls and no replay of missed repeat ticks."""
import json
from datetime import datetime, timedelta
from threading import RLock
from uuid import uuid4

from harness.clock import phone_clock


class DueScheduler:
    def __init__(self, store, notify):
        self.store, self.notify = store, notify
        self.lock = RLock()
        self.previous = phone_clock.now()
        # Establish next occurrences on startup, without notifying overdue items.
        self.check(initial=True)

    def rebase(self):
        with self.lock:
            self.previous = phone_clock.now()
            self.check(initial=True)

    def check(self, initial=False):
        with self.lock:
            now = phone_clock.now()
            start = self.previous
            notices = []
            with self.store._conn() as db:
                for row in db.execute("SELECT app,id,data FROM items WHERE app IN ('alarms','reminders')").fetchall():
                    app, ident, raw = row
                    key = 'due:' + ident
                    old = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                    try:
                        item = json.loads(raw)
                        state = json.loads(old[0]) if old else {}
                        if app == 'reminders':
                            due = datetime.fromisoformat(item['due_datetime'])
                            if due.tzinfo is None:due = due.astimezone()
                            signature = due.isoformat()
                            active = item.get('status', 'open') == 'open'
                        else:
                            hour, minute = map(int, item['time'].split(':'))
                            repeat = item.get('repeat') or 'never'
                            if repeat not in {'never','daily','weekdays','weekends'}:continue
                            active = item.get('enabled', True) is True
                            signature = json.dumps([item['time'], repeat, active, item.get('schedule_updated_at')])
                            if state.get('signature') != signature:
                                anchor = now if initial else start
                                if item.get('schedule_updated_at'):
                                    changed = datetime.fromisoformat(item['schedule_updated_at'])
                                    if changed.tzinfo is None:changed = changed.astimezone()
                                    anchor = max(anchor, changed)
                                due = anchor.replace(hour=hour, minute=minute, second=0, microsecond=0)
                                if due <= anchor:due += timedelta(days=1)
                                state = {'signature':signature, 'next':due.isoformat()}
                            due = datetime.fromisoformat(state['next'])
                            if repeat != 'never':
                                # Only the latest eligible occurrence matters after a jump.
                                due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                                for _ in range(7):
                                    allowed = repeat == 'daily' or (repeat == 'weekdays' and due.weekday() < 5) or (repeat == 'weekends' and due.weekday() >= 5)
                                    if due <= now and allowed:break
                                    due -= timedelta(days=1)
                                # Do not catch up an occurrence before a newly created
                                # or edited alarm's schedule became effective.
                                if item.get('schedule_updated_at'):
                                    changed = datetime.fromisoformat(item['schedule_updated_at'])
                                    if changed.tzinfo is None:changed = changed.astimezone()
                                    if due <= changed:continue
                        if state.get('signature') != signature:
                            state = {'signature':signature}
                        last = datetime.fromisoformat(state['last']) if state.get('last') else None
                        if not initial and active and start < due <= now and (last is None or due > last):
                            state['last'] = due.isoformat()
                            notices.append({'id':uuid4().hex, 'source_id':ident, 'text':item.get('text',item.get('label','Alarm')), 'app':app, 'due_at':due.isoformat(), 'fired_at':now.isoformat()})
                        encoded = json.dumps(state)
                        if old is None or encoded != old[0]:
                            db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key,encoded))
                    except (ValueError, TypeError, KeyError, AttributeError):
                        continue  # Old malformed items remain stored and editable.
            self.previous = now
            for notice in notices:self.notify(notice)
            return notices
