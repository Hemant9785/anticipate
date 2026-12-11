"""Runtime evidence and declared data lineage. Nothing here may affect execution.

Contexts carry only immutable identifiers; each SQLite operation owns its connection.
Names in handoffs resolve to the nearest actual step in this run, never another run.
"""
import asyncio
import contextvars
import functools
import inspect
import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, is_dataclass
from enum import Enum
from pathlib import Path

MAX_TEXT = 200 * 1024
MAX_RUNS = 200
PATH = Path(__file__).resolve().parents[1] / "data" / "debug" / "trace.db"
current_run = contextvars.ContextVar("debug_run", default=None)
current_step = contextvars.ContextVar("debug_step", default=None)
_disabled = contextvars.ContextVar("debug_disabled", default=False)
_steps = contextvars.ContextVar("debug_steps", default=None)
_outcome = contextvars.ContextVar("debug_outcome", default=None)
_warned = False
_warning_lock = threading.Lock()


def _warn():
    global _warned
    with _warning_lock:
        if not _warned:
            _warned = True
            try: logging.getLogger(__name__).warning("Debug recording failed; execution continues", exc_info=True)
            except Exception: pass


def safe(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            try: _warn()
            except Exception: pass
            return None
    return wrapped


def _plain(value):
    if isinstance(value, Enum): return value.value
    if is_dataclass(value): return asdict(value)
    if hasattr(value, "to_dict"): return value.to_dict()
    if callable(value): return "<callback>"
    return str(value)


def serialize(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=_plain)


def _bounded(value):
    # Cap UTF-8 bytes (rather than characters), retaining an explicit marker.
    if isinstance(value, str):
        raw = value.encode("utf-8")
        if len(raw) > MAX_TEXT:
            marker = "\n[recording capped at 200 KB; original bytes: %d]" % len(raw)
            return raw[:MAX_TEXT-len(marker.encode("utf-8"))].decode("utf-8", "ignore") + marker
        return value
    if isinstance(value, dict): return {_bounded(str(k)): _bounded(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)): return [_bounded(v) for v in value]
    if value is None or isinstance(value, (int, float, bool)): return value
    return _bounded(_plain(value))


class Recorder:
    def __init__(self, path=PATH): self.path = Path(path)

    @contextmanager
    def connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, kind TEXT, title TEXT, status TEXT, started REAL, ended REAL)")
            db.execute("CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, run_id TEXT REFERENCES runs(id) ON DELETE CASCADE, step_id TEXT, kind TEXT, data TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS events_run ON events(run_id,seq)")
            yield db

    def start(self, kind, title):
        rid = uuid.uuid4().hex
        with self.connection() as db:
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,NULL)", (rid, kind, _bounded(str(title)), "running", time.time()))
            db.execute("DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY started DESC, rowid DESC LIMIT ?)", (MAX_RUNS,))
        return rid

    def finish(self, rid, status):
        with self.connection() as db: db.execute("UPDATE runs SET status=?, ended=? WHERE id=?", (status, time.time(), rid))

    def event(self, rid, sid, kind, data, eid=None):
        eid = eid or uuid.uuid4().hex
        with self.connection() as db:
            # A clear or retention sweep can remove a live run. Never resurrect it.
            if not db.execute("SELECT 1 FROM runs WHERE id=?", (rid,)).fetchone(): return None
            db.execute("INSERT INTO events(id,run_id,step_id,kind,data) VALUES(?,?,?,?,?)", (eid, rid, sid, kind, json.dumps(_bounded(data), ensure_ascii=False)))
        return eid

    def update(self, eid, data):
        with self.connection() as db:
            row = db.execute("SELECT data FROM events WHERE id=?", (eid,)).fetchone()
            if row:
                merged = {**json.loads(row[0]), **_bounded(data)}
                db.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(merged, ensure_ascii=False), eid))

    def runs(self):
        if not self.path.exists(): return []
        with self.connection() as db:
            return [self._run(row) for row in db.execute("SELECT * FROM runs ORDER BY started DESC, rowid DESC")]

    @staticmethod
    def _run(row):
        item = dict(row)
        item["duration_ms"] = round(((item["ended"] or time.time())-item["started"])*1000, 2)
        return item

    def full(self, rid):
        if not self.path.exists(): return None
        with self.connection() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
            if not row: return None
            result = self._run(row)
            events = [{**dict(r), "data": json.loads(r["data"])} for r in db.execute("SELECT * FROM events WHERE run_id=? ORDER BY seq", (rid,))]
        steps = [{"id": e["id"], "seq": e["seq"], **e["data"], "calls": [], "embeddings": [], "truncations": []} for e in events if e["kind"] == "step"]
        by_id = {s["id"]: s for s in steps}
        # Text cut between two stages is not a missing step: show it on the stage that follows.
        def cut_only(item):
            owned = [e for e in events if e["step_id"] == item["id"] and e["kind"] != "step"]
            return item.get("kind") == "gap" and owned and all(e["kind"] == "truncation" for e in owned)
        moved = {}
        for item in [s for s in steps if cut_only(s)]:
            after = next((s for s in steps if s["seq"] > item["seq"] and s.get("kind") != "gap"), None)
            if after: moved[item["id"]] = after["id"]
        for event in events:
            event["step_id"] = moved.get(event["step_id"], event["step_id"])
        steps = [s for s in steps if s["id"] not in moved]
        by_id = {s["id"]: s for s in steps}
        endpoints = {}
        def resolve(name, seq, target=False, owner=None):
            if name in by_id: return name
            # A child can hand data back to its currently executing parent. A
            # later parent with the same name must not steal that edge.
            while target and owner in by_id:
                if by_id[owner]["name"] == name: return owner
                owner = by_id[owner].get("parent")
            matches = [s for s in steps if s["name"] == name]
            if matches:
                ahead = [s for s in matches if s["seq"] >= seq]
                behind = [s for s in matches if s["seq"] <= seq]
                return ((ahead[0] if ahead else matches[-1]) if target else (behind[-1] if behind else matches[0]))["id"]
            eid = "endpoint:" + str(name)
            endpoints[eid] = {"id": eid, "name": name, "kind": "screen" if name == "screen" else "store" if str(name).startswith("store:") else "unresolved"}
            return eid
        handoffs = []
        for event in events:
            kind, data, sid = event["kind"], event["data"], event["step_id"]
            if kind in {"model", "embedding", "truncation"} and sid in by_id:
                by_id[sid][{"model": "calls", "embedding": "embeddings", "truncation": "truncations"}[kind]].append({"id": event["id"], **data})
            if kind == "handoff":
                source = resolve(data["source"], event["seq"])
                target = resolve(data["target"], event["seq"], True, sid)
                # Verify after all calls have been collected, including later ones.
                handoffs.append({"id": event["id"], **data, "source": source, "target": target, "status": "declared"})
        for h in handoffs:
            target = by_id.get(h["target"])
            if target and h["serialized"] and "[recording capped" not in h["serialized"] and any(h["serialized"] in str(m.get("content", "")) for c in target["calls"] for m in c.get("messages", [])):
                h["status"] = "verified"
        for s in steps:
            output = s.get("output")
            fields = list(output) if isinstance(output, dict) else ["output"]
            consumed = {h["field"] for h in handoffs if h["source"] == s["id"]}
            s["no_consumer"] = [] if consumed & {"*", "output"} else [f for f in fields if f not in consumed]
            s["model_call_count"] = len(s["calls"])
            s["duration_ms"] = round(((s.get("ended") or time.time())-s["started"])*1000, 2)
        return {**result, "steps": steps, "handoffs": handoffs, "endpoints": list(endpoints.values())}

    def clear(self):
        if self.path.exists():
            with self.connection() as db: db.execute("DELETE FROM runs")
        return {"ok": True}


recorder = Recorder()


@safe
def _start(kind, title): return recorder.start(kind, title)


@safe
def _finish(rid, status): recorder.finish(rid, status)


@safe
def event(kind, data, sid=None, eid=None):
    if current_run.get() and not _disabled.get():
        sid = sid or current_step.get()
        if not sid and kind in {"model", "embedding", "truncation"}:
            sid = recorder.event(current_run.get(), None, "step", {"name":"unattributed", "kind":"gap", "input":None, "started":time.time(), "ended":time.time(), "status":"complete"})
        return recorder.event(current_run.get(), sid, kind, data, eid)


@safe
def update(eid, data):
    if eid: recorder.update(eid, data)


@contextmanager
def run(kind, title, enabled=True):
    if current_run.get() or _disabled.get():
        yield current_run.get()
        return
    disabled = _disabled.set(not enabled)
    rid = _start(kind, title) if enabled else None
    token = current_run.set(rid)
    step_token = current_step.set(None)
    steps_token = _steps.set({})
    outcome_token = _outcome.set(None)
    status = "complete"
    try:
        yield rid
    except BaseException as exc:
        status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
        raise
    finally:
        if rid: _finish(rid, _outcome.get() or status)
        _outcome.reset(outcome_token)
        _steps.reset(steps_token)
        current_step.reset(step_token)
        current_run.reset(token)
        _disabled.reset(disabled)


@contextmanager
def step(name, inputs=None, kind="stage"):
    sid = event("step", {"name": name, "kind": kind, "input": inputs, "started": time.time(), "status": "running", "parent": current_step.get()})
    token = current_step.set(sid)
    _steps.set({**(_steps.get() or {}), name: sid})
    status = "complete"
    try:
        yield sid
    except BaseException as exc:
        status = "error"
        update(sid, {"error": str(exc), "status": "error"})
        raise
    finally:
        update(sid, {"ended": time.time(), "status": status})
        current_step.reset(token)


def output(sid, value): update(sid, {"output": value, "status": "complete"})


def ref(name): return (_steps.get() or {}).get(name) or name


def outcome(status): _outcome.set(status)


def note(name, value, kind="decision"):
    with step(name, kind=kind) as sid: output(sid, value)
    return sid


@safe
def handoff(source, field, target, value):
    if not current_run.get() or _disabled.get(): return
    if source is None and current_step.get() is None:
        source = note("unattributed", {"handoff":field}, kind="gap")
    event("handoff", {"source": source or current_step.get(), "field": field, "target": target or current_step.get(), "value": value, "serialized": serialize(value)})


def truncate(value, label, start=None, stop=None, stride=None):
    """Identical Python slice, including negative bounds and list slices."""
    sent = value[start:stop:stride]
    event("truncation", {"label": label, "original_length": len(value), "sent_length": len(sent), "start": start, "stop": stop, "sent": sent, "unit":"characters" if isinstance(value,str) else "items"})
    return sent


@contextmanager
def embedding(model, texts, kind="memory"):
    # Never record vectors, even indirectly as a step output.
    started = time.perf_counter()
    eid = event("embedding", {"model": model, "count": len(texts), "previews": [t[:160] for t in texts], "kind": kind})
    try:
        yield
    except BaseException as exc:
        update(eid, {"error": str(exc)})
        raise
    finally: update(eid, {"duration_ms": round((time.perf_counter()-started)*1000, 2)})


def record_run(kind, settings=None, trigger=None):
    def decorate(fn):
        signature = inspect.signature(fn)
        @functools.wraps(fn)
        def context(args, kwargs):
            if current_run.get() or _disabled.get(): return nullcontext(current_run.get())
            binding = signature.bind(*args, **kwargs)
            binding.apply_defaults()
            bound = binding.arguments
            owner = bound.get("self")
            provider = settings or getattr(owner, "settings_provider", None) or getattr(owner, "get_settings", None)
            enabled = True
            try: enabled = provider().get("debug_trace", True) if provider else True
            except Exception: _warn(); enabled = False
            title = bound.get(trigger) if trigger else next((bound[k] for k in ("query", "message", "body", "artifact_id", "id") if k in bound), kind)
            return run(kind, safe(serialize)(title) or kind, enabled)
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def wrapped(*args, **kwargs):
                with context(args, kwargs): return await fn(*args, **kwargs)
        else:
            @functools.wraps(fn)
            def wrapped(*args, **kwargs):
                with context(args, kwargs): return fn(*args, **kwargs)
        return wrapped
    return decorate


def record_step(name, store=None, skip=()):
    def decorate(fn):
        signature = inspect.signature(fn)
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            if not current_run.get() or _disabled.get(): return fn(*args, **kwargs)
            inputs = {k: v for k, v in signature.bind(*args, **kwargs).arguments.items() if k not in {"self", *skip}}
            with step(name, inputs) as sid:
                result = fn(*args, **kwargs)
                output(sid, result)
                if store: handoff(sid, "output", "store:" + store, {"input": inputs, "result": result})
                return result
        return wrapped
    return decorate
