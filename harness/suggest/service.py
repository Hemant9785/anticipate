"""Failure-isolated, suggest-only sidecar for live chat turns."""
import asyncio
import logging
import uuid
from pathlib import Path
from threading import Event, RLock

from harness.clock import phone_clock
from .catalog import assemble_message, combo_key, load_catalog
from .embed import make_embed_fn
from .judge import Judge
from .retrieval import CapabilityIndex
from .state import SuggestState
from .topics import TopicCounter

logger = logging.getLogger(__name__)
DEFAULTS = dict(suggest_topic_returns=2, suggest_top_k=4, suggest_recent_messages=6,
                suggest_cooldown_messages=10)


class SuggestService:
    def __init__(self, store, get_settings, llm=None, index=None, state=None,
                 topics=None, get_context=None, embed_fn=None, catalog=None):
        self.get_settings = get_settings
        self.llm = llm
        self.get_context = get_context or (lambda topic: {})
        embed_fn = embed_fn or make_embed_fn(get_settings)
        self.catalog = catalog if catalog is not None else index.catalog if index is not None else load_catalog()
        self.index = index if index is not None else CapabilityIndex(embed_fn, self.catalog,
            Path(__file__).resolve().parents[1] / "data" / "suggest_index.json",
            get_settings().get("embedding_model", "nomic-embed-text"))
        self.topics = topics if topics is not None else TopicCounter(store, embed_fn)
        self.state = state if state is not None else SuggestState(store)
        self.judge = Judge(llm)
        self._shown = {}
        self._generation = 0
        self._lock = RLock()

    async def warm(self):
        try:
            await asyncio.to_thread(self.index.build_index)
        except Exception:
            logger.exception("Suggestion index warm-up failed")

    async def on_topic(self, topic_result, query, turn_id, emit, current_topic_name=None):
        generation = self._generation
        cancelled = Event()
        def before_call():
            if cancelled.is_set() or generation != self._generation:
                raise RuntimeError("Suggestion turn has ended")
        try:
            settings = {**DEFAULTS, **self.get_settings()}
            if not settings.get("suggest_enabled", True):
                return
            def observe():
                with self._lock:
                    if generation != self._generation:
                        return None
                    self.state.tick()
                    result = self.topics.observe(topic_result, current_topic_name)
                    if result["returning"] and result["count"] >= settings["suggest_topic_returns"]:
                        self.topics.reset(result["topic"])
                        return result
            observed = await asyncio.to_thread(observe)
            if observed is None or generation != self._generation:
                return
            topic = observed["topic"]
            def prepare():
                # Rebuild when the configured model changes; the cache is model-specific.
                model = self.get_settings().get("embedding_model", self.index.model_name)
                if model != self.index.model_name:
                    self.index = CapabilityIndex(self.index.embed_fn, self.catalog, self.index.cache_path, model)
                cards = self.index.top(query + "\n" + topic, settings["suggest_top_k"])
                context = self.get_context(topic) or {}
                return {"topic": topic, "returns": observed["count"], "user_query": query,
                        "capabilities": cards, "user_profile": context.get("user_profile", ""),
                        "recent": context.get("recent", [])[-settings["suggest_recent_messages"]:],
                        "now": phone_clock.iso(), "declined": [m["key"] for m in self.muted()],
                        "settings": settings}
            inputs = await asyncio.to_thread(prepare)
            inputs["before_call"] = before_call
            verdict = await asyncio.to_thread(self.judge.run, inputs)
            with self._lock:
                if generation != self._generation:
                    return
                if verdict is None:
                    self.state.note_invalid(topic)
                    return
                if not verdict["suggest"]:
                    return
                ids = verdict["capabilities"]
                key = combo_key(ids)
                if not self.state.allowed(key):
                    return
                by_id = {c["id"]: c for c in self.catalog}
                suggestion = {"id": uuid.uuid4().hex, "key": key, "title": verdict["user_msg"],
                    "reason": verdict["pattern"], "capabilities": ids,
                    "capability_names": [by_id[i]["name"] for i in ids],
                    "agent_prompt": verdict["agent_prompt"], "source": "topic", "topic": topic}
                self.state.note_shown({**suggestion, "cooldown_messages": settings["suggest_cooldown_messages"]})
                self._shown[turn_id] = suggestion
            await emit({"type": "suggestion", "suggestion": suggestion})
        except Exception:
            logger.exception("Suggestion sidecar failed; chat is unaffected")
        finally:
            cancelled.set()

    async def on_turn_finished(self, turn_id, tools_used, emit):
        try:
            suggestion = self._shown.pop(turn_id, None)
            used = {c["id"] for c in self.catalog if set(c["tools"]).intersection(tools_used)}
            if suggestion and used.intersection(suggestion["capabilities"]):
                await emit({"type": "suggestion_withdraw", "id": suggestion["id"]})
        except Exception:
            logger.exception("Suggestion turn completion failed")

    def _resolve(self, id, suggestion=None):
        saved = next((s for s in self.log()["suggestions"] if s["id"] == id and not s.get("invalid")), None)
        suggestion = saved or suggestion
        if not isinstance(suggestion, dict) or suggestion.get("id") != id:
            raise ValueError("Unknown suggestion")
        ids = suggestion.get("capabilities")
        known = {c["id"] for c in self.catalog}
        if (not isinstance(ids, list) or not ids or any(not isinstance(i, str) for i in ids)
                or not set(ids).issubset(known) or suggestion.get("key") != combo_key(ids)):
            raise ValueError("Invalid suggestion key")
        return suggestion

    def accept(self, id, suggestion=None):
        suggestion = self._resolve(id, suggestion)
        task = suggestion.get("agent_prompt")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("Invalid suggestion task")
        result = assemble_message(self.catalog, suggestion["capabilities"], task)
        self.state.record_feedback(suggestion, "like")
        return {"ok": True, **result, "note": None if result["executable"] else "This capability is not set up yet. Copy this specification to use it later."}

    def feedback(self, id, value, suggestion=None):
        if value not in ("like", "dislike"):
            raise ValueError("Feedback must be like or dislike")
        return self.state.record_feedback(self._resolve(id, suggestion), value)

    def muted(self):
        return self.state.list_muted()

    def unmute(self, key):
        return self.state.unmute(key)

    def log(self):
        return self.state.recent_log()

    def clear(self):
        with self._lock:
            self._generation += 1
            self._shown.clear()
            return {**self.state.clear(), "suggest_topics": self.topics.clear()}
