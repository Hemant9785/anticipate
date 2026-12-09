"""Persisted, suggest-only repeat detection, familiarity and feedback gates."""
import json
import math
import uuid
from datetime import datetime, timedelta
from threading import RLock

from harness.agent.loops import put, rows
from harness.clock import phone_clock
from harness.suggest.cluster_prompts import CLEANUP_SYSTEM, CLEANUP_USER

REPEAT_SIM = 0.80
REPEAT_COUNT = 2
MAX_CLUSTERS = 20
CLEANUP_PAIR_SIM = 0.70
CLEANUP_EVERY_MESSAGES = 10
CLEANUP_MIN_CLUSTERS = 15
DEFAULTS = dict(repeat_sim=REPEAT_SIM, repeat_count=REPEAT_COUNT,
                max_clusters=MAX_CLUSTERS, cleanup_pair_sim=CLEANUP_PAIR_SIM,
                cleanup_every_messages=CLEANUP_EVERY_MESSAGES,
                cleanup_min_clusters=CLEANUP_MIN_CLUSTERS,
                cooldown_messages=10, familiarity_uses=8, familiarity_days=7)
TABLES = ("suggest_clusters", "suggest_usage", "suggest_feedback",
          "suggest_keys", "suggest_log", "suggest_meta")


def _cosine(a, b):
    if len(a) != len(b):
        return 0.0
    norm = math.sqrt(sum(x*x for x in a)) * math.sqrt(sum(x*x for x in b))
    return sum(x*y for x, y in zip(a, b)) / norm if norm else 0.0


def _mean(a, na, b, nb):
    return [(x*na + y*nb)/(na+nb) for x, y in zip(a, b)]


def _examples(*groups):
    return list(dict.fromkeys(x for group in groups for x in group if x))[-3:]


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
            "id": "clock", "messages": 0, "last_cleanup_message": 0}

    def observe(self, vector, capability_id, is_read, label=""):
        """Observe one embedded ask. Caller supplies the matcher's read-type gate.

        Tick is separate: the service calls it once even for messages without a match.
        Samples tracks centroid weight independently of the resettable repeat count.
        """
        vector = [float(x) for x in vector]
        if not vector or not all(math.isfinite(x) for x in vector) or not any(vector):
            return None
        with self._lock:
            clusters = rows(self.store, "suggest_clusters")
            compatible = [c for c in clusters if c["capability_id"] == capability_id
                          and c["is_read"] == bool(is_read)
                          and len(c["centroid"]) == len(vector)]
            cluster = max(compatible, key=lambda c: _cosine(c["centroid"], vector), default=None)
            now = phone_clock.iso()
            if cluster is not None and _cosine(cluster["centroid"], vector) >= self.config["repeat_sim"]:
                samples = cluster.get("samples", max(1, cluster["count"]))
                cluster["centroid"] = _mean(cluster["centroid"], samples, vector, 1)
                cluster["samples"] = samples + 1
                cluster["count"] += 1
                cluster["last_seen"] = now
                cluster["examples"] = _examples(cluster["examples"], [label])
            else:
                if len(clusters) >= self.config["max_clusters"]:
                    oldest = min(reversed(clusters), key=lambda c: (c["count"], c["created_at"]))
                    with self.store._conn() as db:
                        db.execute("DELETE FROM suggest_clusters WHERE id=?", (oldest["id"],))
                cluster = {"id": uuid.uuid4().hex, "label": label, "centroid": vector,
                           "count": 1, "samples": 1, "capability_id": capability_id,
                           "is_read": bool(is_read), "examples": _examples([label]),
                           "created_at": now, "last_seen": now}
            fire = None
            if cluster["count"] >= self.config["repeat_count"] and cluster["is_read"] and capability_id:
                fire = {"cluster_id": cluster["id"], "capability_id": capability_id, "count": cluster["count"]}
                cluster["count"] = 0
            put(self.store, "suggest_clusters", cluster)
            return fire

    def record_usage(self, capability_id):
        with self._lock:
            cutoff = phone_clock.now() - timedelta(days=self.config["familiarity_days"])
            with self.store._conn() as db:
                for item in rows(self.store, "suggest_usage"):
                    if datetime.fromisoformat(item["created_at"]) < cutoff:
                        db.execute("DELETE FROM suggest_usage WHERE id=?", (item["id"],))
            put(self.store, "suggest_usage", {"id": uuid.uuid4().hex,
                "capability_id": capability_id, "created_at": phone_clock.iso()})

    def familiarity(self, capability_id):
        now = phone_clock.now()
        window = timedelta(days=self.config["familiarity_days"])
        count = sum(1 for item in rows(self.store, "suggest_usage")
                    if item["capability_id"] == capability_id
                    and timedelta(0) <= now - datetime.fromisoformat(item["created_at"]) <= window)
        return min(1.0, count / self.config["familiarity_uses"])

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
                    (cooldown.get(cap, cooldown.get("default", 10)) for cap in gate["key"].split("+")), default=10))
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
        return {name: rows(self.store, table)[:limit] for name, table in (
            ("suggestions", "suggest_log"), ("clusters", "suggest_clusters"), ("feedback", "suggest_feedback"))}

    def clear(self):
        with self._lock, self.store._conn() as db:
            return {table: db.execute(f"DELETE FROM {table}").rowcount for table in TABLES}

    def maybe_cleanup(self, llm, force=False):
        """Background only: caller must schedule this through llm_coordinator.idle_stage.

        This synchronous helper never emits suggestions. Model calls happen outside
        the state lock; a pair changed by a live observation is left for a later pass.
        """
        result = {"checked": 0, "merged": 0, "errors": 0, "skipped": False}
        if llm is None:
            return {**result, "skipped": True, "reason": "no_llm"}
        with self._lock:
            clusters = rows(self.store, "suggest_clusters")
            meta = self._meta()
            if not force and len(clusters) < self.config["cleanup_min_clusters"] and (
                    meta["messages"] - meta["last_cleanup_message"] < self.config["cleanup_every_messages"]):
                return {**result, "skipped": True, "reason": "not_due"}
        pairs = [(a, b) for i, a in enumerate(clusters) for b in clusters[i+1:]
                 if a["capability_id"] == b["capability_id"] and a["is_read"] == b["is_read"]
                 and len(a["centroid"]) == len(b["centroid"])
                 and _cosine(a["centroid"], b["centroid"]) >= self.config["cleanup_pair_sim"]]
        for a, b in pairs:
            with self._lock:
                if self._get("suggest_clusters", a["id"]) != a or self._get("suggest_clusters", b["id"]) != b:
                    continue
            try:
                # The model needs intent wording, not hundreds of embedding floats.
                first, second = ({k: c[k] for k in ("label", "examples", "capability_id", "is_read")}
                                 for c in (a, b))
                verdict = llm.chat_json([
                    {"role": "system", "content": CLEANUP_SYSTEM.format()},
                    {"role": "user", "content": CLEANUP_USER.format(
                        first=json.dumps(first, ensure_ascii=False), second=json.dumps(second, ensure_ascii=False))}])
                result["checked"] += 1
                if not isinstance(verdict, dict) or type(verdict.get("same")) is not bool or not isinstance(verdict.get("label"), str):
                    raise ValueError("Invalid cleanup JSON")
            except Exception:
                result["errors"] += 1
                continue
            if not verdict["same"]:
                continue
            with self._lock:
                if self._get("suggest_clusters", a["id"]) != a or self._get("suggest_clusters", b["id"]) != b:
                    continue
                na, nb = a.get("samples", max(1, a["count"])), b.get("samples", max(1, b["count"]))
                merged = {**a, "label": verdict["label"], "count": a["count"] + b["count"],
                          "samples": na+nb, "centroid": _mean(a["centroid"], na, b["centroid"], nb),
                          "examples": _examples(a["examples"], b["examples"]),
                          "created_at": min(a["created_at"], b["created_at"]),
                          "last_seen": max(a["last_seen"], b["last_seen"])}
                with self.store._conn() as db:
                    db.execute("UPDATE suggest_clusters SET data=? WHERE id=?", (json.dumps(merged, ensure_ascii=False), a["id"]))
                    db.execute("DELETE FROM suggest_clusters WHERE id=?", (b["id"],))
                result["merged"] += 1
        with self._lock:
            current = self._meta()
            current["last_cleanup_message"] = meta["messages"]
            put(self.store, "suggest_meta", current)
        return result
