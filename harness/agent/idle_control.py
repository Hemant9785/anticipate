"""Cancellation and actual LLM-call budget shared across an idle cycle."""
from .llm import OllamaLLM


class IdlePause(BaseException):
    """Control signal that legacy agents' broad exception fallbacks must not swallow."""


class CycleLLM:
    def __init__(self, llm, check, limit):
        self.llm, self.check, self.limit = llm, check, limit
        self.calls = 0

    def before_call(self):
        self.check()
        if self.calls >= self.limit:
            raise IdlePause("idle_max_llm_calls reached")
        self.calls += 1

    def _call(self, name, *args, **kwargs):
        if isinstance(self.llm, OllamaLLM):
            kwargs["before_call"] = self.before_call
        else:
            self.before_call()
        result = getattr(self.llm, name)(*args, **kwargs)
        self.check()
        return result

    def chat(self, *args, **kwargs):
        return self._call("chat", *args, **kwargs)

    def chat_json(self, *args, **kwargs):
        return self._call("chat_json", *args, **kwargs)
