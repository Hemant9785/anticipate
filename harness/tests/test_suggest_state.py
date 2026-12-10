import pytest

from harness.apps.store import PhoneStore
from harness.agent.loops import rows
from harness.suggest.state import SuggestState, TABLES


@pytest.fixture
def state(tmp_path):
    return SuggestState(PhoneStore(tmp_path / "phone.db"), {"cooldown_messages": 6})


def test_feedback_cooldown_mute_unmute_and_persistence(state):
    suggestion = {"id": "s", "key": "b+a", "title": "Offer"}
    state.note_shown(suggestion)
    assert not state.allowed("a+b")
    state.record_feedback(suggestion, "like")
    assert rows(state.store, "suggest_keys")[0]["remaining"] == 3
    for _ in range(3):
        state.tick()
    assert state.allowed("a+b")
    state.note_shown(suggestion)
    assert rows(state.store, "suggest_keys")[0]["remaining"] == 3
    state.record_feedback(suggestion, "dislike")
    restored = SuggestState(state.store)
    assert not restored.allowed("b+a") and restored.allowed("a")
    assert restored.list_muted()[0]["key"] == "a+b"
    assert restored.unmute("b+a") and not restored.unmute("b+a")
    assert len(restored.recent_log()["feedback"]) == 2


def test_clear_and_invalid_log(state):
    state.note_invalid("Topic")
    assert state.recent_log()["suggestions"][0]["invalid"]
    state.tick()
    state.clear()
    assert state.recent_log() == {"suggestions": [], "clusters": [], "feedback": []}
    assert all(not rows(state.store, table) for table in TABLES)


def test_dislike_callback_and_invalid_feedback(state):
    calls = []
    state.on_dislike = lambda *args: calls.append(args)
    state.record_feedback({"id": "s", "key": "a", "title": "Offer"}, "dislike")
    assert calls == [("a", "Offer")]
    with pytest.raises(ValueError):
        state.record_feedback({"id": "s", "key": "a"}, "invalid")
