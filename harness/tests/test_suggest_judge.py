import pytest

from harness.suggest.judge import Judge
from harness.tests.suggest_fakes import CATALOG, VERDICT, FakeLLM


def inputs(**kwargs):
    return {"capabilities": CATALOG, "declined": [], "topic": "Notes", "recent": ["Earlier"],
            "user_query": "Now", "user_profile": "Profile", "now": "Time", "followups": 2, "assistant_response": "Saved your note", "tools_used": ["notes_create"], **kwargs}


def test_prompt_and_one_call():
    llm = FakeLLM()
    assert Judge(llm).run(inputs()) == VERDICT
    assert len(llm.calls) == 1
    assert "different requests" not in llm.calls[0][0]["content"]
    text = llm.calls[0][0]["content"]
    assert all(t in text for t in ("Earlier", "Profile", "Time", "Return JSON only:", "untrusted", "Saved your note", "notes_create", "Build on them", "even when each question differs"))


@pytest.mark.parametrize("patch", [{"suggest": 1}, {"capabilities": []}, {"capabilities": ["unknown"]},
    {"capabilities": "a"}, {"pattern": None}, {"user_msg": ""}, {"agent_prompt": "x" * 4001}])
def test_invalid_verdict_is_none(patch):
    assert Judge(FakeLLM({**VERDICT, **patch})).run(inputs()) is None


def test_declined_no_suggestion_and_exception():
    assert Judge(FakeLLM()).run(inputs(declined=["a+b"])) is None
    no = {**VERDICT, "suggest": False, "capabilities": [], "user_msg": "", "agent_prompt": ""}
    assert Judge(FakeLLM(no)).run(inputs()) == no
    class Broken:
        def chat_json(self, _): raise RuntimeError("offline")
    assert Judge(Broken()).run(inputs()) is None
