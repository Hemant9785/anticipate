"""Failure-isolated, suggest-only sidecar for live chat turns."""
import asyncio
import logging
import math
import uuid
from pathlib import Path
from threading import Lock, RLock

from harness.agent.llm import llm_coordinator
from harness.clock import phone_clock

from .catalog import capability_for_tool, load_catalog
from .embed import make_embed_fn
from .matcher import CapabilityMatcher
from .state import SuggestState

logger = logging.getLogger(__name__)


class SuggestService:
    def __init__(self, store, get_settings, llm=None, matcher=None, state=None, coordinator=None):
        self.get_settings = get_settings
        self.llm = llm
        self.matcher = matcher if matcher is not None else CapabilityMatcher(
            make_embed_fn(get_settings),
            cache_path=Path(__file__).resolve().parents[1] / "data" / "suggest_index.json")
        self.catalog = getattr(self.matcher, "catalog", None)
        if self.catalog is None:
            self.catalog = load_catalog()
        cooldowns = {item["id"]: item["cooldown_messages"] for item in self.catalog}
        self.state = state if state is not None else SuggestState(
            store, config={"cooldown_messages": cooldowns}, on_dislike=self.on_dislike)
        self.coordinator = coordinator if coordinator is not None else llm_coordinator
        self._index_lock = Lock()
        self._cleanup_lock = RLock()
        self._shown = {}
        self._background = set()
        self._generation = 0

    def _build_index(self):
        # Warm-up and the first live query can race. Only one builds the index.
        with self._index_lock:
            self.matcher.build_index()

    async def warm(self):
        try:
            await asyncio.to_thread(self._build_index)
        except Exception:
            logger.exception("Suggestion index warm-up failed")

    async def on_user_message(self, query, turn_id, emit):
        generation = self._generation
        try:
            if not self.get_settings().get("suggest_enabled", True):
                return
            self.state.tick()
            await asyncio.to_thread(self._build_index)
            vector = await asyncio.to_thread(self.matcher.embed_query, query)
            if (not isinstance(vector, (list, tuple)) or not vector
                    or not all(type(x) in {int, float} and math.isfinite(x) for x in vector)
                    or not any(vector)):
                raise ValueError("Invalid suggestion query vector")
            if generation != self._generation:
                return
            result = self.matcher.match(query, vector, gates=self.state)
            repeat = self.state.observe(vector, result["top_primary"], result["is_read"], label=query[:80])
            suggestion = None
            if repeat:
                by_id = {item["id"]: item for item in self.catalog}
                primary = by_id.get(repeat["capability_id"])
                cron = by_id.get("cron")
                if primary and cron and primary["read_type"] and result["is_read"]:
                    ids = sorted({"cron", primary["id"]})
                    key = "+".join(ids)
                    if self.state.allowed(key):
                        context = {"name": cron["name"], "capability": primary["name"],
                                   "primary": primary["name"], "connector": cron["name"],
                                   "description": cron["description"]}
                        suggestion = {"id": uuid.uuid4().hex, "key": key, "capabilities": ids,
                                      "title": cron["title_template"].format(**context),
                                      "reason": cron["reason_template"].format(**context),
                                      "confidence": 0.9, "source": "repeat"}
            if suggestion is None:
                suggestion = max(result["suggestions"], key=lambda s: s["confidence"], default=None)
            if suggestion is not None:
                suggestion = {**suggestion, "turn_id": turn_id, "created_at": phone_clock.iso()}
                self.state.note_shown(suggestion)
                self._shown[turn_id] = suggestion
                await emit({"type": "suggestion", "suggestion": suggestion})
        except Exception:
            logger.exception("Suggestion sidecar failed; chat is unaffected")

    async def on_turn_finished(self, turn_id, tools_used, emit):
        try:
            used = set()
            for tool in tools_used:
                capability = capability_for_tool(tool, self.catalog)
                if capability:
                    self.state.record_usage(capability)
                    used.add(capability)
            suggestion = self._shown.pop(turn_id, None)
            if suggestion and used.intersection(suggestion["capabilities"]):
                await emit({"type": "suggestion_withdraw", "id": suggestion["id"]})
        except Exception:
            logger.exception("Suggestion turn completion failed")
        finally:
            self._shown.pop(turn_id, None)
        # Keep a strong reference; no cleanup result is ever sent to emit.
        try:
            task = asyncio.create_task(self._cleanup(self._generation))
            self._background.add(task)
            task.add_done_callback(self._background.discard)
        except Exception:
            logger.exception("Could not schedule suggestion cleanup")

    async def _cleanup(self, generation):
        def run():
            # A reset waits out an already-running cleanup before clearing state.
            with self._cleanup_lock:
                if generation == self._generation:
                    return self.state.maybe_cleanup(self.llm)
        try:
            await self.coordinator.idle_stage(run)
        except Exception:
            logger.exception("Suggestion cleanup failed")

    def feedback(self, id, value, suggestion=None):
        if value not in ("like", "dislike"):
            raise ValueError("Feedback must be like or dislike")
        saved = next((s for s in self.log()["suggestions"] if s["id"] == id), None)
        suggestion = saved or suggestion
        if not isinstance(suggestion, dict) or suggestion.get("id") != id:
            raise ValueError("Unknown suggestion")
        key = suggestion.get("key")
        known = {item["id"] for item in self.catalog}
        if not isinstance(key, str) or not key or not set(key.split("+")).issubset(known):
            raise ValueError("Invalid suggestion key")
        return self.state.record_feedback(suggestion, value)

    def muted(self):
        return self.state.list_muted()

    def unmute(self, key):
        return self.state.unmute(key)

    def log(self):
        return self.state.recent_log()

    def clear(self):
        self._generation += 1
        self._shown.clear()
        with self._cleanup_lock:
            return self.state.clear()

    def on_dislike(self, key, title):
        # Preferences live only in suggestion state, never the memory system.
        logger.info("Suggestion muted: %s (%s)", key, title)
