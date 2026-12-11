"""Compact context contracts with deterministic embeddings and no model/network calls."""
import asyncio
import json

import pytest

from core.models import Conversation, Message, UserFact, UserProfile
from harness.agent.stages import Gate
from harness.clock import phone_clock
from harness.tests.test_memory_integrity import context_memory, ranked_vector
from harness.tests.test_app_planner import pipeline, request, plan, call
from memory.context import (retrieve_context, render_context, MAX_RELATED_TOPICS,
                            MAX_RESEARCH, REPLY_CHARS, last_exchange)


def test_research_embedding_duplicates_collapse_and_keep_saved_time():
    query = "Explain the rehearsal space options"
    hits = [{"id": "a", "content": "The hall admits wheelchair users via its west entrance."},
            {"id": "b", "content": "Step-free access is provided at the western door."}]
    for hit in hits:
        hit["metadata"] = {"saved_at": "2026-12-09T12:00:00+05:30"}
    vector, inputs = ranked_vector([query] + [h["content"] for h in hits])
    memory = context_memory(hits=hits)
    memory._vector_store = vector
    result = retrieve_context(memory, query)
    assert len(result) == 1 and result[0]["id"] == "knowledge:a"
    assert "As of 9 December 2026" in render_context(result)
    assert len(inputs) == 1  # duplicate detection reuses the ranking embeddings


def test_relevant_research_has_a_small_cap():
    query = "Compare the available rehearsal venues"
    hits = [{"id": f"hall-{i}", "content": f"Venue report {i}"} for i in range(MAX_RESEARCH + 2)]
    # Each report is relevant to the query, but the reports are mutually distinct.
    dimensions = len(hits) + 1
    vectors = {query: [1.] + [0.] * len(hits)}
    for index, hit in enumerate(hits, 1):
        value = [0.] * dimensions
        value[0] = .8
        value[index] = 1.
        vectors[hit["content"]] = value
    vector, _ = ranked_vector()
    vector._knowledge._embedding_function = lambda input: [vectors[text] for text in input]
    memory = context_memory(hits=hits)
    memory._vector_store = vector
    assert len(retrieve_context(memory, query)) == MAX_RESEARCH


def test_other_topics_require_embedding_relevance_are_capped_and_summary_only(monkeypatch):
    query = "What are the ensemble constraints?"
    relevant = [Conversation(f"Ensemble {i}", summary=f"Constraint {i}",
                  messages=[Message("user", "Never repeat these older turns")],
                  key_info=["Never repeat structured details"], user_preferences=["Do not repeat this either"])
                for i in range(MAX_RELATED_TOPICS + 3)]
    unrelated = Conversation("Woodworking", summary="Saw maintenance")
    vector, _ = ranked_vector([query] + [c.summary for c in relevant])
    memory = context_memory(conversations=[unrelated] + relevant)
    memory._vector_store = vector
    notes = []
    monkeypatch.setattr("memory.context.debug.note", lambda name, data: notes.append((name, data)))
    result = retrieve_context(memory, query)
    text = render_context(result)
    assert len(result) == MAX_RELATED_TOPICS
    assert "Woodworking" not in text and "Never repeat" not in text and "Do not repeat" not in text
    assert text.count("Related earlier topic:") == MAX_RELATED_TOPICS
    decision = next(data for name, data in notes if name == "Memory budget decision")
    assert "Woodworking" in decision["topics_omitted"]
    assert decision["omitted_count"] == len(relevant) + 1 - MAX_RELATED_TOPICS


def test_facts_are_plain_and_profile_repeats_merge_without_changing_records():
    fact = UserFact("Reader", "person", {"instrument": "cello"}, "self", created_at="2026-12-09T12:00:00+05:30", updated_at="2026-12-09T12:00:00+05:30")
    empty = UserFact("Mina", "person", relationship="friend")
    memory = context_memory([fact, empty], UserProfile("reader", interests=["cello", "Instrument: cello"]))
    text = render_context(retrieve_context(memory, "Describe the player"))
    assert text.count("About the user:") == 1 and text.count("cello") == 1
    assert "Reader (self): instrument cello" in text and "Mina (friend)" in text
    assert all(field not in text for field in ("entity_type", "metadata", "attributes", "source_topic", "created_at", "updated_at", "data_class", "{}"))
    assert fact.attributes == {"instrument": "cello"}


@pytest.mark.parametrize("returning", [True, False])
def test_topic_decision_precedes_retrieval_and_uses_one_exchange(tmp_path, monkeypatch, returning):
    pipe, model, store = pipeline(tmp_path, monkeypatch, [request()], [plan(call())])
    earlier = Conversation("Ensemble", summary="Prepare the spring concert", messages=[
        Message("user", "An older user turn"), Message("assistant", "An older reply"),
        Message("user", "Can we rehearse outdoors?"), Message("assistant", "Only if the weather permits. " + "Additional details. " * 50)])
    memory = context_memory(conversations=[earlier])
    memory._conversations = {earlier.topic: earlier}
    memory.current_topic = "Woodworking"
    memory.current_messages = [Message("user", "Duplicated memory history"), Message("assistant", "Duplicated reply")]
    memory.get_current_messages_formatted = lambda: "TopicMonitor still gets its history"
    memory.get_all_topics = lambda: list(memory._conversations)
    memory._vector_store, _ = ranked_vector([earlier.summary])
    pipe.memory = memory
    with store._conn() as db:
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("INSERT INTO sessions VALUES (?,?)", ("default", json.dumps([
            {"role": "user", "content": "An old session turn"}, {"role": "assistant", "content": "An old session reply"},
            {"role": "user", "content": "Discuss the workbench"}, {"role": "assistant", "content": "Clamp the boards before cutting."}])))
    original = model.chat_json
    selected = "Ensemble" if returning else "New project"
    def decide(messages, **kwargs):
        if "Current topic:" in messages[0]["content"]:
            assert "TopicMonitor still gets its history" in messages[0]["content"]
            return {"is_same_topic": False, "is_returning_topic": returning,
                    "returning_topic_name": selected if returning else None, "new_topic": None if returning else selected}
        return original(messages, **kwargs)
    model.chat_json = decide
    result = asyncio.run(pipe.run("Read the details"))
    gate = next(s["output"] for s in result["trace"] if s["stage"] == "Gate")
    text = gate["memory_content"]
    assert memory.current_topic == selected
    assert "Current topic: " + selected in text
    if returning:
        assert last_exchange(earlier.messages) in text and text.count("Last exchange:") == 1
    else:
        # A new topic does not show the previous topic's exchange as its own.
        assert "Last exchange:" not in text and "Clamp the boards" not in text
    assert all(old not in text for old in ("An older", "An old session", "Duplicated", "TopicMonitor still"))
    assert model.decider_inputs[0]["memory"] == model.app_inputs[0]["memory"] == text == gate["assistant_memory_content"]
    assert text in model.messages[-1][-1]["content"]
    assert "recent_conversation" not in model.decider_inputs[0]
    if returning:
        reply = text.split("Assistant: ", 1)[1].split("\n", 1)[0]
        assert len(reply) <= REPLY_CHARS and reply.endswith(".")


@pytest.fixture
def realistic_compact_turn():
    """A small mixed store with a detailed recent reply and repeated indexed notes."""
    query = "Save the practice outline"
    reply = ("Start with open-string bowing for five minutes. "
             "Then practise slow scales, listening for even tone and relaxed shoulders. "
             "Work on the difficult passage in short sections and finish with a full run. "
             "Record one take to compare timing and articulation tomorrow. ") * 4
    conv = Conversation("Cello practice", summary="The user is preparing for an ensemble audition and wants a manageable evening practice outline.",
                        messages=[Message("user", "How should I organise my evening practice?"), Message("assistant", reply)],
                        key_info=[reply, reply], user_preferences=["Short evening sessions"])
    other = Conversation("Cabinet project", summary="Compare workshop tools and materials for a freestanding cabinet.",
                         key_info=["Check dimensions before ordering."] * 4)
    facts = [UserFact("Mina", "person", relationship="self"),
             UserFact("User", "person", {"instrument": "cello", "experience": "intermediate", "practice": "evenings"})]
    for fact in facts:
        fact.created_at = fact.updated_at = "2026-12-09T12:00:00+05:30"
    research = "Workshop buying guide. " + ("Compare cutting capacity, dust extraction and bench space before choosing equipment. " * 5)
    hits = [{"id": f"report-{i}", "content": research, "metadata": {"saved_at": "2026-12-09T12:00:00+05:30", "tier": "durable"}} for i in range(4)]
    memory = context_memory(facts, UserProfile("reader", interests=["cello", "Short evening sessions"]), hits, [conv, other])
    memory.current_topic = conv.topic
    memory._conversations = {c.topic: c for c in (conv, other)}
    memory.current_messages = conv.messages
    memory._vector_store, _ = ranked_vector([query, conv.summary])
    return memory, query


def test_realistic_gate_prompt_is_compact(realistic_compact_turn):
    memory, query = realistic_compact_turn
    class LLM:
        def chat_json(self, messages, **kwargs):
            self.prompt = messages[-1]["content"]
            return {"memory_sufficient": True, "must_execute": False}
    llm = LLM()
    gate = Gate(llm).run(query, retrieve_context(memory, query), phone_clock.iso())
    assert len(llm.prompt) < 2500
    assert "Workshop buying guide" not in llm.prompt and "Cabinet project" not in llm.prompt
    assert gate["memory_content"].count("Last exchange:") == 1
