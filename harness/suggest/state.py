"""Persisted suggestion feedback, mute and cooldown gates."""
import json
import math
import uuid
from threading import RLock

from harness.agent.loops import put, rows
from harness.clock import phone_clock

DEFAULTS = dict(cooldown_messages=10)
TABLES = ("suggest_feedback", "suggest_keys", "suggest_log", "suggest_meta")


def _key(value):
    return "+".join(sorted(set(value.split("+"))))


class SuggestState:
    def __init__(self, store, config=None, on_dislike=None):
        self.store = store
        self.config = {**DEFAULTS, **{k.lower(): v for k, v in (config or {}).items()}}
        self.on_dislike = on_dislike
        self._lock = RLock()
        with store._conn() as db:
            for table in TABLES:
                db.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, data TEXT NOT NULL)")

    def _get(self, table, ident):
        with self.store._conn() as db:
            row = db.execute(f"SELECT data FROM {table} WHERE id=?", (ident,)).fetchone()
        return json.loads(row[0]) if row else None

    def _meta(self):
        return self._get("suggest_meta", "clock") or {
            "id": "clock", "messages": 0}

    def _gate(self, key):
        key = _key(key)
        return self._get("suggest_keys", key) or {
            "id": key, "key": key, "title": "", "muted_at": None,
            "remaining": 0, "liked": False}

    def record_feedback(self, suggestion, value):
        if value not in {"like", "dislike"}:
            raise ValueError("Feedback must be like or dislike")
        key = _key(suggestion["key"])
        title = suggestion.get("title", "")
        with self._lock:
            gate = self._gate(key)
            gate["title"] = title
            if value == "dislike":
                gate["muted_at"] = phone_clock.iso()
            else:
                gate["liked"] = True
                gate["remaining"] = math.ceil(gate["remaining"] / 2)
            put(self.store, "suggest_keys", gate)
            item = {"id": uuid.uuid4().hex, "suggestion_id": suggestion["id"],
                    "key": key, "title": title, "value": value, "created_at": phone_clock.iso()}
            put(self.store, "suggest_feedback", item)
        if value == "dislike" and self.on_dislike is not None:
            self.on_dislike(key, title)
        return item

    def allowed(self, key):
        gate = self._gate(key)
        return gate["muted_at"] is None and gate["remaining"] <= 0

    def note_shown(self, suggestion):
        """Cooldown config is an int or a mapping of combination/capability to turns.

        Mapping falls back to 'default' (10); combinations use the largest member
        cooldown. A per-suggestion cooldown_messages value can override the config.
        """
        with self._lock:
            gate = self._gate(suggestion["key"])
            cooldown = suggestion.get("cooldown_messages", self.config["cooldown_messages"])
            if isinstance(cooldown, dict):
                cooldown = cooldown.get(gate["key"], max(
                    (cooldown.get(cap, cooldown.get("default", DEFAULTS["cooldown_messages"])) for cap in gate["key"].split("+")), default=DEFAULTS["cooldown_messages"]))
            gate["remaining"] = math.ceil(max(0, int(cooldown)) / (2 if gate["liked"] else 1))
            gate["title"] = suggestion.get("title", "")
            put(self.store, "suggest_keys", gate)
            put(self.store, "suggest_log", {**suggestion, "key": gate["key"], "shown_at": phone_clock.iso()})

    def tick(self):
        with self._lock:
            for gate in rows(self.store, "suggest_keys"):
                if gate["remaining"] > 0:
                    gate["remaining"] -= 1
                    put(self.store, "suggest_keys", gate)
            meta = self._meta()
            meta["messages"] += 1
            put(self.store, "suggest_meta", meta)

    def list_muted(self):
        return [{k: gate[k] for k in ("key", "title", "muted_at")}
                for gate in rows(self.store, "suggest_keys") if gate["muted_at"] is not None]

    def unmute(self, key):
        with self._lock:
            gate = self._gate(key)
            if gate["muted_at"] is None:
                return False
            gate["muted_at"] = None
            put(self.store, "suggest_keys", gate)
            return True

    def recent_log(self, limit=50):
        limit = max(0, int(limit))
        return {"clusters": [], **{name: rows(self.store, table)[:limit] for name, table in (
            ("suggestions", "suggest_log"), ("feedback", "suggest_feedback"))}}

    def note_invalid(self, topic):
        put(self.store, "suggest_log", {"id": uuid.uuid4().hex, "topic": topic,
            "invalid": True, "created_at": phone_clock.iso()})

    def clear(self):
        with self._lock, self.store._conn() as db:
            return {table: db.execute(f"DELETE FROM {table}").rowcount for table in TABLES}
