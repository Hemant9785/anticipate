from harness.apps.store import PhoneStore
from harness.suggest.topics import TopicCounter


def test_counts_returns_resolves_free_name_and_persists(tmp_path):
    store = PhoneStore(tmp_path / "phone.db")
    vectors = {"First": [1, 0], "Second": [0, 1], "Other spelling": [0.9, 0.1]}
    embed = lambda texts, kind: [vectors[t] for t in texts]
    topics = TopicCounter(store, embed)
    assert topics.observe({"new_topic": "First"}) == {"topic": "First", "count": 0, "returning": False}
    topics.observe({"new_topic": "Second"})
    assert topics.observe({"is_same_topic": True}, "First")["count"] == 0
    result = topics.observe({"is_returning_topic": True, "returning_topic_name": "Other spelling"})
    assert result == {"topic": "First", "count": 1, "returning": True}
    topics = TopicCounter(store, embed)
    assert topics.observe({"is_returning_topic": True, "returning_topic_name": "First"})["count"] == 2
    topics.reset("First")
    assert topics.observe({"is_same_topic": True}, "First")["count"] == 0
    topics.forget("First")
    assert topics.clear() == 1
    assert topics.observe({})["topic"] is None
