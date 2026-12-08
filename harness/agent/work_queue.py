"""Persisted idle work lifecycle; all times use the mock phone clock."""
import json
import uuid
from datetime import datetime, timedelta

from harness.clock import phone_clock


class Queue:
    def __init__(self, store):
        self.store = store
        with store._conn() as db:
            columns = {r[1] for r in db.execute("PRAGMA table_info(idle_queue)")}
            specs = {"status":"TEXT NOT NULL DEFAULT 'pending'", "score":"REAL NOT NULL DEFAULT 0",
                     "attempts":"INTEGER NOT NULL DEFAULT 0", "created_at":"TEXT", "finished_at":"TEXT"}
            for name, spec in specs.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE idle_queue ADD COLUMN {name} {spec}")
            # Backfill legacy JSON rows, leaving already migrated lifecycle values intact.
            for row in db.execute("SELECT id,data FROM idle_queue WHERE created_at IS NULL").fetchall():
                item = json.loads(row["data"])
                db.execute("UPDATE idle_queue SET status=?,score=?,attempts=?,created_at=?,finished_at=? WHERE id=?",
                           (item.get("status","pending"), float(item.get("score",0)), item.get("attempts",0),
                            item.get("created_at") or phone_clock.iso(), item.get("finished_at"), row["id"]))

    def recover(self):
        """Call once at pipeline startup, never during an active drain."""
        with self.store._conn() as db:
            db.execute("UPDATE idle_queue SET status='pending',finished_at=NULL WHERE status='running'")

    @staticmethod
    def _item(row):
        item = json.loads(row["data"])
        item.update({key:row[key] for key in ("status","score","attempts","created_at","finished_at")})
        return item

    def list(self):
        with self.store._conn() as db:
            return [self._item(r) for r in db.execute("SELECT * FROM idle_queue ORDER BY score DESC,created_at,rowid")]

    def expire(self):
        cutoff = (phone_clock.now() - timedelta(hours=24)).isoformat()
        with self.store._conn() as db:
            db.execute("UPDATE idle_queue SET status='dropped',finished_at=? WHERE status='pending' AND created_at<?",
                       (phone_clock.iso(), cutoff))

    def push(self, c, score):
        self.expire()
        normalized = " ".join(c["topic"].casefold().split())
        cutoff = phone_clock.now() - timedelta(hours=6)
        with self.store._conn() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT * FROM idle_queue WHERE status IN ('pending','done')"):
                item = self._item(row)
                if " ".join(item["candidate"]["topic"].casefold().split()) == normalized and datetime.fromisoformat(item["created_at"]) >= cutoff:
                    return {"enqueued":False,"reason":"Duplicate pending/done topic within 6 mock-hours","id":item["id"]}
            item = {"id":uuid.uuid4().hex,"candidate":c,"score":float(score),"created_at":phone_clock.iso(),
                    "status":"pending","attempts":0,"finished_at":None}
            db.execute("INSERT INTO idle_queue(id,data,status,score,attempts,created_at) VALUES(?,?,'pending',?,0,?)",
                       (item["id"],json.dumps(item),item["score"],item["created_at"]))
        return {**item,"enqueued":True}

    def pop(self):
        self.expire()
        with self.store._conn() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM idle_queue WHERE status='pending' ORDER BY score DESC,created_at,rowid LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute("UPDATE idle_queue SET status='running',attempts=attempts+1 WHERE id=?", (row["id"],))
            item = self._item(row)
            item.update(status="running",attempts=item["attempts"]+1)
            return item

    def finish(self, ident, status, **details):
        if status not in {"pending","done","failed","dropped"}:
            raise ValueError("Invalid queue status")
        with self.store._conn() as db:
            row = db.execute("SELECT data FROM idle_queue WHERE id=?", (ident,)).fetchone()
            item = json.loads(row[0]); item.update(details)
            db.execute("UPDATE idle_queue SET data=?,status=?,finished_at=? WHERE id=?",
                       (json.dumps(item),status,None if status=="pending" else phone_clock.iso(),ident))

    def save(self, ident, **details):
        with self.store._conn() as db:
            item = json.loads(db.execute("SELECT data FROM idle_queue WHERE id=?", (ident,)).fetchone()[0])
            item.update(details)
            db.execute("UPDATE idle_queue SET data=? WHERE id=?", (json.dumps(item),ident))
