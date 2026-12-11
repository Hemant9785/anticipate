"""Small Ollama-native client and tolerant JSON extraction."""
import json
import re
import asyncio
import threading
import time
from contextlib import nullcontext
from contextvars import ContextVar
from harness.debug import recorder as debug

active_idle_llm = ContextVar("active_idle_llm", default=None)


async def finish_thread(fn):
    """Do not relinquish ownership while a cancelled await's thread can write."""
    worker = asyncio.create_task(asyncio.to_thread(fn))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await worker
        raise


class LLMCoordinator:
    """Process-wide priority gate: chat owns the model for a turn; idle yields per stage."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.chat_active = False
        self._chat_count = 0
        self.maintenance_active = False
        self.user_event = asyncio.Event()

    async def chat_begin(self):
        if self.maintenance_active:
            raise RuntimeError("Data maintenance in progress")
        self._chat_count += 1
        self.chat_active = True
        self.user_event.set()
        try:
            await self.lock.acquire()
        except BaseException:
            self._chat_count -= 1
            self.chat_active = self._chat_count > 0
            if not self.chat_active:self.user_event.clear()
            raise

    def chat_end(self):
        if self.lock.locked(): self.lock.release()
        self._chat_count = max(0, self._chat_count - 1)
        self.chat_active = self._chat_count > 0
        if not self.chat_active:self.user_event.clear()

    async def idle_stage(self, fn, check=None):
        if check: check()
        if self.maintenance_active or self.chat_active or self.user_event.is_set(): return None
        async with self.lock:
            if self.maintenance_active or self.chat_active or self.user_event.is_set(): return None
            if check: check()
            result = await finish_thread(fn)
            if check: check()
            return result


llm_coordinator = LLMCoordinator()
_process_model_lock = threading.RLock()


def extract_json(text):
    if not isinstance(text, str):
        raise ValueError("Expected text JSON response")
    cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.I)
    try:
        val = json.loads(cleaned)
        if isinstance(val, dict): return val
    except Exception:
        pass
    decoder = json.JSONDecoder()
    for i, char in enumerate(cleaned):
        if char == "{":
            try:
                val, _ = decoder.raw_decode(cleaned[i:])
                if isinstance(val, dict): return val
            except Exception:
                continue
    raise ValueError("No JSON object found")


class OllamaLLM:
    def __init__(self, settings_provider, client=None):
        self.settings_provider = settings_provider
        self.client = client
        self.calls = 0

    def _chat(self, messages, json_mode=False, temperature=None, max_tokens=None, before_call=None, _retry=False):
        # Standalone/legacy calls still expose an unattributed step. Normal turns
        # already own a run and stage; the adapter does not change the payload.
        enabled = True
        if not debug.current_run.get() and not debug._disabled.get():
            try: enabled = self.settings_provider().get("debug_trace", True)
            except Exception: enabled = False
        with debug.run("model", "Standalone model call", enabled):
            context = nullcontext(debug.current_step.get()) if debug.current_step.get() else debug.step("unattributed")
            with context:
                return self._recorded_chat(messages, json_mode, temperature, max_tokens, before_call, _retry)

    def _recorded_chat(self, messages, json_mode, temperature, max_tokens, before_call, retry):
        started = time.perf_counter()
        eid = None
        with _process_model_lock:
            waiting = (time.perf_counter()-started)*1000
            try:
                if before_call: before_call()
                s = self.settings_provider()
                payload = {"model": s["model"], "messages": messages, "stream": False,
                           "options": {"temperature": float(s.get("temperature", 0.3) if temperature is None else temperature), "num_ctx": int(s.get("num_ctx", 8192))}}
                limit = max_tokens if max_tokens is not None else s.get("max_tokens", s.get("num_predict"))
                if limit is not None: payload["options"]["num_predict"] = int(limit)
                if json_mode: payload["format"] = "json"
                eid = debug.event("model", {**payload, "retry": retry, "lock_wait_ms": round(waiting, 2), "started": time.time()})
                self.calls += 1
                if self.client is None:
                    import httpx
                    self.client=httpx.Client(timeout=100)
                response = self.client.post(s["endpoint"].rstrip("/") + "/api/chat", json=payload)
                try: response.raise_for_status()
                except Exception as e:
                    if response.status_code==404:
                        raise RuntimeError("Ollama model not found. Run: ollama pull "+s["model"]) from e
                    raise RuntimeError("Ollama chat failed: "+str(e)) from e
                message = response.json().get("message", {})
                raw = message.get("content", "")
                debug.update(eid, {"raw": raw, "thinking": message.get("thinking")})
                if json_mode:
                    try: debug.update(eid, {"parsed": extract_json(raw)})
                    except ValueError as exc: debug.update(eid, {"parse_error": str(exc)})
                return raw
            except BaseException as exc:
                if eid is None: eid = debug.event("model", {"messages": messages, "retry": retry, "lock_wait_ms": round(waiting, 2)})
                debug.update(eid, {"error": str(exc)})
                raise
            finally: debug.update(eid, {"duration_ms": round((time.perf_counter()-started)*1000, 2)})

    def chat(self, messages, **kwargs):
        return self._chat(messages, False, **{k:v for k,v in kwargs.items() if k in {"temperature","max_tokens","before_call"}})

    @debug.record_run("model")
    def chat_json(self, messages, **kwargs):
        options = {k:v for k,v in kwargs.items() if k in {"temperature","max_tokens","before_call"}}
        first = self._chat(messages, True, **options)
        try:
            return extract_json(first)
        except ValueError:
            retry = list(messages) + [{"role": "user", "content": "Return only one valid JSON object. Fix your previous response: " + debug.truncate(first, "JSON retry reply", stop=3000)}]
            return extract_json(self._chat(retry, True, _retry=True, **options))
