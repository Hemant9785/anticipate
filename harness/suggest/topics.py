"""Persist topic return counts independently of conversation memory."""
import json
from threading import RLock

from harness.clock import phone_clock
from .embed import cosine


class TopicCounter:
    def __init__(self, store, embed_fn):
        self.store, self.embed_fn = store, embed_fn
        self._lock = RLock()
        with store._conn() as db:
            db.execute("CREATE TABLE IF NOT EXISTS suggest_topics (topic TEXT PRIMARY KEY, count INTEGER, vector TEXT, created_at TEXT, updated_at TEXT)")

    def observe(self, topic_result, current_topic_name=None):
        with self._lock:
            returning = topic_result.get("is_returning_topic") is True
            same = topic_result.get("is_same_topic") is True
            name = (topic_result.get("returning_topic_name") if returning else
                    current_topic_name if same else topic_result.get("new_topic"))
            if not isinstance(name, str) or not name.strip():
                return {"topic": None, "count": 0, "returning": False}
            name = name.strip()
            with self.store._conn() as db:
                stored = db.execute("SELECT topic, count, vector FROM suggest_topics ORDER BY topic").fetchall()
            vector = None
            if returning and not same and stored:
                vector = self.embed_fn([name], "query")[0]
                name, count, _ = max(stored, key=lambda row: cosine(vector, json.loads(row[2])))
            else:
                count = next((row[1] for row in stored if row[0] == name), 0)
            returning = returning and not same
            count += int(returning)
            now = phone_clock.iso()
            if not any(row[0] == name for row in stored):
                vector = self.embed_fn([name], "document")[0]
                count = 0
                with self.store._conn() as db:
                    db.execute("INSERT INTO suggest_topics VALUES (?,?,?,?,?)", (name, count, json.dumps(vector), now, now))
            else:
                with self.store._conn() as db:
                    db.execute("UPDATE suggest_topics SET count=?, updated_at=? WHERE topic=?", (count, now, name))
            return {"topic": name, "count": count, "returning": returning}

    def reset(self, topic):
        with self._lock, self.store._conn() as db:
            db.execute("UPDATE suggest_topics SET count=0, updated_at=? WHERE topic=?", (phone_clock.iso(), topic))

    def forget(self, topic):
        with self._lock, self.store._conn() as db:
            db.execute("DELETE FROM suggest_topics WHERE topic=?", (topic,))

    def clear(self):
        with self._lock, self.store._conn() as db:
            return db.execute("DELETE FROM suggest_topics").rowcount
