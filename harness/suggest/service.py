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
from harness.debug import recorder as debug

logger = logging.getLogger(__name__)
DEFAULTS = dict(suggest_topic_followups=2, suggest_top_k=4, suggest_recent_messages=6,
                suggest_cooldown_messages=10, suggest_reply_max_chars=4000)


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
        self._generation = 0
        self._lock = RLock()

    async def warm(self):
        try:
            await asyncio.to_thread(self.index.build_index)
        except Exception:
            logger.exception("Suggestion index warm-up failed")

    async def after_reply(self, topic_result, query, turn_id, emit, current_topic_name=None,
                          assistant_response="", tools_used=(), is_current=None):
        generation = self._generation
        cancelled = Event()
        def before_call():
            if cancelled.is_set() or generation != self._generation or (is_current and not is_current()):
                debug.note("Suggestion decision", {"decision":"dropped stale suggestion"})
                raise RuntimeError("Suggestion turn has ended")
        try:
            settings = {**DEFAULTS, **self.get_settings()}
            if not settings.get("suggest_enabled", True):
                debug.note("Suggestion decision", {"decision":"disabled"})
                return
            @debug.record_step("SuggesterTopic")
            def observe():
                with self._lock:
                    if generation != self._generation:
                        return None
                    self.state.tick()
                    result = self.topics.observe(topic_result, current_topic_name)
                    debug.handoff("TopicMonitor", "output", "SuggesterTopic", topic_result)
                    debug.note("Suggestion threshold", {"topic":result["topic"],"count":result["count"],"threshold":settings["suggest_topic_followups"],"reached":bool(result["topic"]) and result["count"]>=settings["suggest_topic_followups"]})
                    if result["topic"] and result["count"] >= settings["suggest_topic_followups"]:
                        self.topics.reset(result["topic"])
                        return result
            observed = await asyncio.to_thread(observe)
            if observed is None or generation != self._generation:
                return
            before_call()
            topic = observed["topic"]
            debug.handoff("Assistant", "output", "SuggesterRetrieval", assistant_response)
            @debug.record_step("SuggesterRetrieval")
            def prepare():
                # Rebuild when the configured model changes; the cache is model-specific.
                model = self.get_settings().get("embedding_model", self.index.model_name)
                if model != self.index.model_name:
                    self.index = CapabilityIndex(self.index.embed_fn, self.catalog, self.index.cache_path, model)
                cards = self.index.top(query + "\n" + topic, settings["suggest_top_k"], tools_used)
                context = self.get_context(topic) or {}
                recent = list(context.get("recent", []))
                # Conversation memory already contains this turn after the reply.
                if recent and recent[-1] == query:
                    recent.pop()
                return {"topic": topic, "followups": observed["count"], "user_query": query,
                        "assistant_response": debug.truncate(assistant_response, 'SuggestService.after_reply.prepare: assistant_response[:settings["suggest_reply_max_chars"]]', start=None, stop=settings["suggest_reply_max_chars"]),
                        "tools_used": list(tools_used),
                        "capabilities": cards, "user_profile": context.get("user_profile", ""),
                        "recent": debug.truncate(recent, 'SuggestService.after_reply.prepare: recent[-settings["suggest_recent_messages"]:]', start=-settings["suggest_recent_messages"], stop=None),
                        "now": phone_clock.label(), "declined": [m["key"] for m in self.muted()],
                        "settings": settings}
            inputs = await asyncio.to_thread(prepare)
            debug.handoff("store:profile", "profile", "SuggesterRetrieval", inputs["user_profile"])
            debug.handoff("SuggesterTopic", "output", "SuggesterRetrieval", observed)
            before_call()
            inputs["before_call"] = before_call
            verdict = await asyncio.to_thread(self.judge.run, inputs)
            with self._lock:
                before_call()
                if verdict is None:
                    debug.note("Suggestion decision", {"decision":"invalid judge output"})
                    self.state.note_invalid(topic)
                    return
                if not verdict["suggest"]:
                    debug.note("Suggestion decision", {"decision":"judge declined"})
                    return
                ids = verdict["capabilities"]
                key = combo_key(ids)
                if not self.state.allowed(key):
                    debug.note("Suggestion decision", {"decision":"muted or cooling down","key":key})
                    return
                by_id = {c["id"]: c for c in self.catalog}
                suggestion = {"id": uuid.uuid4().hex, "key": key, "title": verdict["user_msg"],
                    "reason": verdict["pattern"], "capabilities": ids,
                    "capability_names": [by_id[i]["name"] for i in ids],
                    "agent_prompt": verdict["agent_prompt"], "source": "topic", "topic": topic}
                self.state.note_shown({**suggestion, "cooldown_messages": settings["suggest_cooldown_messages"]})
                debug.handoff("SuggesterJudge", "output", "store:suggestions", suggestion)
            debug.handoff("SuggesterJudge", "output", "screen", suggestion)
            await emit({"type": "suggestion", "suggestion": suggestion})
        except Exception:
            logger.exception("Suggestion sidecar failed; chat is unaffected")
        finally:
            cancelled.set()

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

    @debug.record_run("suggestion accept")
    @debug.record_step("SuggestionAccept")
    def accept(self, id, suggestion=None):
        suggestion = self._resolve(id, suggestion)
        task = suggestion.get("agent_prompt")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("Invalid suggestion task")
        result = assemble_message(self.catalog, suggestion["capabilities"], task)
        debug.handoff("store:suggestions", "agent_prompt", "SuggestionAccept", task)
        debug.handoff("SuggestionAccept", "message", "screen", result["message"])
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
            return {**self.state.clear(), "suggest_topics": self.topics.clear()}
