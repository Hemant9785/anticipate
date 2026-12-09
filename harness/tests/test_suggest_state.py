import json
import math

import pytest

from harness.apps.store import PhoneStore
from harness.clock import phone_clock
from harness.suggest.state import SuggestState, TABLES


@pytest.fixture(autouse=True)
def mock_clock():
    phone_clock.set("2026-01-01T12:00:00+05:30")
    yield
    phone_clock.reset()


@pytest.fixture
def store(tmp_path):
    return PhoneStore(tmp_path / "phone.db")


@pytest.fixture
def state(store):
    return SuggestState(store)


class FakeLLM:
    def __init__(self, response=None):
        self.calls = []
        self.response = response if response is not None else {"same": True, "label": "Check my schedule"}

    def chat_json(self, messages):
        self.calls.append(messages)
        return self.response


def suggestion(key="calendar+cron", ident="s1"):
    return {"id": ident, "key": key, "capabilities": key.split("+"),
            "title": "Daily schedule briefing", "reason": "You asked twice.",
            "confidence": 0.9, "source": "repeat", "turn_id": "t1",
            "created_at": phone_clock.iso()}


def clusters(state):
    return state.recent_log()["clusters"]


def test_second_read_fires_and_resets_even_in_a_short_span(state):
    assert state.observe([1, 0], "calendar", True, "What is on today?") is None
    ident = clusters(state)[0]["id"]
    fired = state.observe([0.99, 0.01], "calendar", True, "Check today's schedule")
    assert fired == {"cluster_id": ident, "capability_id": "calendar", "count": 2}
    assert clusters(state)[0]["count"] == 0
    from datetime import datetime  # tolerance: two clock reads can straddle a second boundary
    assert abs((phone_clock.now() - datetime.fromisoformat(clusters(state)[0]["created_at"])).total_seconds()) < 5
    assert state.observe([1, 0], "calendar", True, "What is on now?") is None
    assert state.observe([1, 0], "calendar", True, "Check again")["count"] == 2
    assert clusters(state)[0]["examples"] == ["Check today's schedule", "What is on now?", "Check again"]


def test_writes_never_fire_and_do_not_contribute_to_reads(state):
    for _ in range(4):
        assert state.observe([1, 0], "calendar", False, "Add an event") is None
    assert state.observe([1, 0], "calendar", True, "Read events") is None
    assert sorted(c["count"] for c in clusters(state)) == [1, 4]
    assert state.observe([1, 0], "calendar", True, "Read events")["count"] == 2


def test_missing_read_capability_never_fires(state):
    for _ in range(3):
        assert state.observe([1, 0], None, True, "Unknown check") is None


def test_unrelated_messages_and_different_capabilities_stay_separate(state):
    state.observe([1, 0], "calendar", True, "Check today")
    state.observe([0, 1], "calendar", True, "Find dentist")
    state.observe([1, 0], "messages", True, "Check messages")
    assert len(clusters(state)) == 3
    assert all(c["count"] == 1 for c in clusters(state))


def test_centroid_is_running_mean_across_repeat_resets(state):
    vectors = [[1, 0], [0.8, 0.2], [0.9, 0.1], [0.7, 0.3]]
    for vector in vectors:
        state.observe(vector, "calendar", True, "Check calendar")
    cluster = clusters(state)[0]
    assert cluster["centroid"] == pytest.approx([0.85, 0.15])
    assert cluster["samples"] == 4 and cluster["count"] == 0


def test_twenty_cluster_cap_evicts_lowest_count_then_oldest(state):
    vectors = [[float(i == j) for i in range(22)] for j in range(22)]
    for i in range(20):
        state.observe(vectors[i], "notes", False, f"Intent {i}")
        phone_clock.advance(seconds=1)
    # Protect the oldest cluster by raising its count.
    state.observe(vectors[0], "notes", False, "Intent 0 again")
    state.observe(vectors[20], "notes", False, "Intent 20")
    assert len(clusters(state)) == 20
    assert "Intent 1" not in {c["label"] for c in clusters(state)}
    assert "Intent 0" in {c["label"] for c in clusters(state)}
    state.observe(vectors[21], "notes", False, "Intent 21")
    assert "Intent 2" not in {c["label"] for c in clusters(state)}


def test_eviction_breaks_same_timestamp_ties_by_insertion_age(store):
    state = SuggestState(store, {"max_clusters": 2})
    state.observe([1, 0, 0], "notes", False, "First")
    state.observe([0, 1, 0], "notes", False, "Second")
    state.observe([0, 0, 1], "notes", False, "Third")
    assert {c["label"] for c in clusters(state)} == {"Second", "Third"}


@pytest.mark.parametrize("vector", [[], [0, 0], [math.nan, 1], [math.inf, 0]])
def test_invalid_embeddings_do_not_create_clusters(state, vector):
    assert state.observe(vector, "calendar", True) is None
    assert clusters(state) == []


def test_familiarity_curve_saturates_and_expires_using_mock_days(state):
    assert state.familiarity("calendar") == 0.0
    for n in range(1, 10):
        state.record_usage("calendar")
        assert state.familiarity("calendar") == min(1.0, n / 8)
    assert state.familiarity("messages") == 0.0
    phone_clock.advance(days=6)
    assert state.familiarity("calendar") == 1.0
    state.record_usage("messages")
    phone_clock.advance(days=2)
    assert state.familiarity("calendar") == 0.0
    assert state.familiarity("messages") == 0.125
    state.record_usage("calendar")
    assert state.familiarity("calendar") == 0.125


def test_dislike_mutes_only_combination_and_calls_callback(store):
    called = []
    state = SuggestState(store, on_dislike=lambda key, title: called.append((key, title)))
    item = suggestion("cron+calendar")
    feedback = state.record_feedback(item, "dislike")
    assert feedback["value"] == "dislike" and feedback["suggestion_id"] == "s1"
    assert called == [("calendar+cron", item["title"])]
    assert state.list_muted() == [{"key": "calendar+cron", "title": item["title"], "muted_at": phone_clock.iso()}]
    assert not state.allowed("calendar+cron") and not state.allowed("cron+calendar")
    assert state.allowed("calendar") and state.allowed("cron+messages")
    phone_clock.advance(days=100)
    for _ in range(20):
        state.tick()
    assert not state.allowed("calendar+cron")
    assert state.unmute("cron+calendar") is True
    assert state.unmute("calendar+cron") is False
    assert state.allowed("calendar+cron") and state.list_muted() == []


def test_feedback_validation_and_like_does_not_unmute(state):
    with pytest.raises(ValueError):
        state.record_feedback(suggestion(), "unknown")
    assert state.recent_log()["feedback"] == []
    state.record_feedback(suggestion(), "dislike")
    state.record_feedback(suggestion(), "like")
    assert not state.allowed("calendar+cron")


def test_cooldown_counts_ticks_not_observations_or_time_and_like_halves(store):
    state = SuggestState(store, {"cooldown_messages": 6})
    item = suggestion()
    state.note_shown(item)
    assert not state.allowed(item["key"])
    phone_clock.advance(days=30)
    state.observe([1, 0], "calendar", True)
    assert not state.allowed(item["key"])
    state.tick()
    state.tick()
    state.record_feedback(item, "like")  # 4 messages remaining becomes 2.
    state.tick()
    assert not state.allowed(item["key"])
    state.tick()
    assert state.allowed(item["key"])
    state.note_shown(item)  # Future cooldowns are halved too.
    for _ in range(2):
        state.tick()
    assert not state.allowed(item["key"])
    state.tick()
    assert state.allowed(item["key"])


def test_cooldown_mapping_and_suggestion_override(store):
    state = SuggestState(store, {"cooldown_messages": {"calendar": 2, "cron": 4}})
    state.note_shown(suggestion())
    for _ in range(3):
        state.tick()
    assert not state.allowed("calendar+cron")
    state.tick()
    assert state.allowed("calendar+cron")
    state.note_shown({**suggestion(), "cooldown_messages": 1})
    state.tick()
    assert state.allowed("calendar+cron")


def duplicate_pair(state):
    # Similar enough for cleanup (0.70), below live joining (0.80).
    state.observe([1, 0], "calendar", True, "Check my schedule")
    state.observe([0.75, math.sqrt(1 - 0.75**2)], "calendar", True, "What is on my agenda?")
    assert len(clusters(state)) == 2


def test_cleanup_merges_counts_and_weighted_centroid_but_never_fires(state):
    duplicate_pair(state)
    # First cluster now has two centroid samples but zero repeat count.
    assert state.observe([1, 0], "calendar", True, "Read today's schedule")
    llm = FakeLLM()
    out = state.maybe_cleanup(llm, force=True)
    assert out == {"checked": 1, "merged": 1, "errors": 0, "skipped": False}
    merged = clusters(state)[0]
    assert merged["count"] == 1 and merged["samples"] == 3
    assert merged["centroid"] == pytest.approx([(2 + 0.75)/3, math.sqrt(1 - 0.75**2)/3])
    assert merged["label"] == "Check my schedule" and len(merged["examples"]) == 3
    assert state.recent_log()["suggestions"] == []
    assert len(llm.calls) == 1
    system, user = llm.calls[0]
    assert system["role"] == "system" and user["role"] == "user"
    assert '{"same": true' in system["content"]
    assert "What is on my agenda?" in user["content"]
    assert '"centroid"' not in user["content"]
    assert state.observe(merged["centroid"], "calendar", True)["count"] == 2


def test_cleanup_adds_counts_without_reset_and_only_next_live_message_fires(state):
    duplicate_pair(state)
    assert state.maybe_cleanup(FakeLLM(), force=True)["merged"] == 1
    cluster = clusters(state)[0]
    assert cluster["count"] == 2
    assert state.recent_log()["suggestions"] == []
    assert state.observe(cluster["centroid"], "calendar", True)["count"] == 3
    assert clusters(state)[0]["count"] == 0


def test_cleanup_skip_none_and_ten_message_trigger(state):
    duplicate_pair(state)
    assert state.maybe_cleanup(None, force=True)["reason"] == "no_llm"
    assert len(clusters(state)) == 2
    llm = FakeLLM({"same": False, "label": "Different requests"})
    assert state.maybe_cleanup(llm)["reason"] == "not_due"
    for _ in range(10):
        state.tick()
    assert state.maybe_cleanup(llm)["checked"] == 1
    assert state.maybe_cleanup(llm)["reason"] == "not_due"
    assert len(llm.calls) == 1 and len(clusters(state)) == 2


def test_cleanup_fifteen_clusters_trigger_and_unrelated_pairs_are_not_sent(state):
    for i in range(15):
        state.observe([float(i == j) for j in range(15)], "calendar", True, str(i))
    llm = FakeLLM()
    out = state.maybe_cleanup(llm)
    assert not out["skipped"] and out["checked"] == 0 and llm.calls == []


@pytest.mark.parametrize("response", [{"same": "true", "label": "bad"}, {"same": True}, None, []])
def test_cleanup_rejects_invalid_json_contract(state, response):
    duplicate_pair(state)
    llm = FakeLLM()
    llm.response = response
    out = state.maybe_cleanup(llm, force=True)
    assert out["merged"] == 0 and out["errors"] == 1
    assert len(clusters(state)) == 2


def test_cleanup_llm_failure_is_quiet(state):
    duplicate_pair(state)

    class BrokenLLM:
        def chat_json(self, messages):
            raise RuntimeError("offline")

    assert state.maybe_cleanup(BrokenLLM(), force=True)["errors"] == 1
    assert len(clusters(state)) == 2


def test_state_persists_and_recent_log_has_debug_shape(store, state):
    item = suggestion()
    state.note_shown(item)
    state.record_usage("calendar")
    state.record_feedback(item, "dislike")
    state.observe([1, 0], "calendar", True, "Check schedule")
    state.tick()
    restored = SuggestState(store)
    assert not restored.allowed(item["key"]) and restored.familiarity("calendar") == 0.125
    log = restored.recent_log()
    assert set(log) == {"suggestions", "clusters", "feedback"}
    assert log["suggestions"] == [{**item, "shown_at": phone_clock.iso()}]
    assert {"id", "label", "centroid", "count", "capability_id", "is_read", "examples", "created_at", "last_seen"} <= set(log["clusters"][0])
    assert log["feedback"][0]["value"] == "dislike"
    assert json.loads(json.dumps(log)) == log
    assert restored.recent_log(0) == {"suggestions": [], "clusters": [], "feedback": []}


def test_clear_empties_every_table_and_existing_instance_observes_reset(state):
    item = suggestion()
    state.note_shown(item)
    state.record_usage("calendar")
    state.record_feedback(item, "dislike")
    state.observe([1, 0], "calendar", True, "Check schedule")
    state.tick()
    removed = state.clear()
    assert set(removed) == set(TABLES) and all(count == 1 for count in removed.values())
    assert state.allowed(item["key"]) and state.familiarity("calendar") == 0.0
    assert state.list_muted() == [] and all(items == [] for items in state.recent_log().values())
    assert all(count == 0 for count in state.clear().values())
    assert state.maybe_cleanup(FakeLLM())["reason"] == "not_due"
