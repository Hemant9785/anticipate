"""Offline 4.1 matching regressions: ordinary research versus private copies."""
from harness.tests.planning_helpers import decisions
import asyncio
from types import SimpleNamespace

import pytest

from core.models import UserFact
from harness.agent import hooks
from harness.agent.egress import check_egress, private_memory_texts, private_text_match
from harness.agent.idle import PrefetchExecutor, Prefilter
from harness.agent.pipeline import AgentPipeline
from harness.agent.registry import REGISTRY
from harness.agent.stages import Gate, Observer, ToolPlanner, AppPlanner, TopicMonitor
from harness.apps.store import PhoneStore


ORDINARY = [UserFact("Mom", "person", {"age": "52", "city": "Pune"}),
            UserFact("Al", "person", {"likes": "art"})]
SEARCHES = ["weather in Pune this weekend", "how to start a vegetable garden",
            "also check train timings", "best smartphones under 52000"]
NOTE = "The ceramics collection moves to the north warehouse after closing"
LEAKS = [(NOTE, NOTE), (NOTE, "Check the north warehouse tomorrow"),
         ("9876543210", "Call 9876543210"),
         ("9876543210", "Call 987 654 3210"),
         ("9876543210", "Call 987–654–3210"),
         ("987 654 3210", "Call 9876543210"),
         ("+91 (987) 654-3210", "Call +91 9876543210"),
         ("mira.rao@example.org", "Reach MIRA.RAO@example.org"),
         ("Место встречи за северным мостом", "карта за северным мостом"),
         ("निजी बैठक अगले सोमवार", "निजी बैठक अगले"),
         ("下周 集合 地点", "查询 下周 集合 地点")]


def candidate(query, kind="lookup"):
    return {"topic": query, "query": query, "kind": kind, "tool": "web_search",
            "args": {"query": query}, "confidence": .9, "reason": "Useful soon"}


def memory(facts):
    return SimpleNamespace(get_all_facts=lambda: facts, get_user_profile=lambda: None)


@pytest.mark.parametrize("query", SEARCHES)
def test_ordinary_searches_pass_memory_tool_output_and_idle(tmp_path, query):
    records = [fact.to_dict() for fact in ORDINARY]
    args = {"query": query}
    assert check_egress("web_search", args, args, {}, REGISTRY, records) is None
    for record in records:
        assert check_egress("web_search", args, args, {"s1": record}, REGISTRY) is None
    mem = memory(ORDINARY)
    assert Prefilter().run([candidate(query)], [], [], private_texts=private_memory_texts(mem))
    calls = []
    executor = PrefetchExecutor({"web_search": lambda **kw: calls.append(kw) or {"ok": True}},
                                mem, PhoneStore(tmp_path / "phone.db"))
    assert executor.run(candidate(query))["result"]["ok"]
    assert calls == [args]


@pytest.mark.parametrize("value,outgoing", LEAKS)
def test_private_copies_flag_every_boundary(tmp_path, value, outgoing):
    fact = UserFact("Record", "event", {"content": value})
    args = {"query": outgoing}
    assert check_egress("web_search", args, args, {}, REGISTRY, [fact])
    assert check_egress("web_search", args, args, {"s1": fact.to_dict()}, REGISTRY)
    assert check_egress("messages_send", {"to": outgoing}, {"to": outgoing}, {}, REGISTRY, [fact])
    assert check_egress("web_search", args, args, {}, REGISTRY,
                        [{"content": value, "data_class": "public"}]) is None
    mem = memory([fact])
    assert not Prefilter().run([candidate(outgoing)], [], [], private_texts=private_memory_texts(mem))
    executor = PrefetchExecutor({"web_search": lambda **kw: pytest.fail("Private copy escaped")},
                                mem, PhoneStore(tmp_path / "phone.db"))
    assert executor.run(candidate(outgoing))["dropped"]


@pytest.mark.parametrize("value,outgoing", [
    ("art", "art"), ("Al", "Al"), ("Pune", "Pune"), ("52", "52"),
    ("52", "52000"), ("52 00", "52 00"), ("2027-08-16", "2027-08-16"),
    ("87654321", "Call 87654321"),
    ("52 00", "52 00 52 00 price"),
    ("2027-08-16", "Check 2027-08-16 availability"),
    ("art", "art art art art art"), ("पुणे", "पुणे में मौसम"),
    ("कला", "कला प्रदर्शनी"), ("Москва", "погода в Москве"),
    ("東京", "東京都の天気"), ("東京", "東京"),
    ("north warehouse", "northern warehouses"),
    ("987654321", "19876543210"), ("987654321", "198 765 432 10"),
    ("987654321", "abc987654321xyz"),
    ("mira.rao@example.org", "othermira.rao@example.org"),
    ("mira.rao@example.org", "mira.rao@example.org.uk"),
    ("mira.rao@example.org", "mira rao example org availability"),
])
def test_no_single_ordinary_value_or_partial_identifier(value, outgoing):
    assert not private_text_match(outgoing, [value])


def test_values_do_not_form_an_invented_phrase_and_long_overlap_survives():
    assert not private_text_match("Pune art", ["Pune", "art"])
    assert not private_text_match("meet tomorrow", ["meet mira@example.org tomorrow"])
    assert private_text_match("north permits crane deliveries after public enquiries",
                              ["After closing the crane needs permits for north deliveries"])
    assert not private_text_match("northern permissions cranes deliver after public enquiries",
                                  ["After closing the crane needs permits for north deliveries"])
    assert private_text_match("Call 123 456 789", ["123456789"])
    assert private_text_match("Call १२३ ४५६ ७८९", ["123456789"])


@pytest.mark.parametrize("value", ["Al", "52", "Pune", "art"])
def test_explicit_private_tool_references_still_flag_single_values(value):
    card = check_egress("web_search", {"query": "{{s1.text}}"}, {"query": value},
                        {"s1": {"text": value, "private": True}}, REGISTRY)
    assert card["source_steps"] == ["s1"]
    assert card["reason"] == "Reference substituted from private tool output"


@pytest.mark.parametrize("query", SEARCHES + [outgoing for _, outgoing in LEAKS])
def test_idle_rewritten_queries_use_the_same_matching(tmp_path, monkeypatch, query):
    from agents.search_planner import SearchPlannerAgent
    from agents.report_generator import ReportGeneratorAgent
    monkeypatch.setattr(SearchPlannerAgent, "run", lambda *a: {"queries": [{"query": query}]})
    monkeypatch.setattr(ReportGeneratorAgent, "run", lambda *a: "Public research summary")
    facts = ORDINARY + [UserFact("Record", "event", {"note": NOTE, "phone": "9876543210",
                       "international": "+91 (987) 654-3210", "email": "mira.rao@example.org",
                       "ru": "Место встречи за северным мостом", "hi": "निजी बैठक अगले सोमवार",
                       "zh": "下周 集合 地点"})]
    calls = []
    executor = PrefetchExecutor({"web_search": lambda **kw: calls.append(kw) or {"ok": True}},
                                memory(facts), PhoneStore(tmp_path / "phone.db"), SimpleNamespace())
    result = executor.run(candidate("Public telescope reviews", kind="search"))
    assert bool(calls) is (query in SEARCHES)
    assert bool(result.get("dropped")) is (query not in SEARCHES)


@pytest.mark.parametrize("query", SEARCHES + [NOTE, "987 654 3210", "mira.rao@example.org"])
def test_chat_action_gate_uses_shared_matching(tmp_path, monkeypatch, query):
    monkeypatch.setattr(hooks, "on_turn_start", lambda q: [])
    monkeypatch.setattr(hooks, "on_turn_end", lambda **kw: None)
    monkeypatch.setattr(TopicMonitor, "run", lambda *a: {})
    monkeypatch.setattr(Gate, "run", lambda *a: {"answerable": False})
    monkeypatch.setattr(Observer, "run", lambda *a: {"facts": []})
    monkeypatch.setattr(ToolPlanner, "run", decisions([{"app":"web","action":"read","request":"Research this online"}]))
    monkeypatch.setattr(AppPlanner, "run", lambda *a: {"calls":[{"tool":"web_search","args":{"query":query}}],"question":""})
    records = ORDINARY + [UserFact("Record", "event", {"note": NOTE, "phone": "9876543210",
                                                   "email": "mira.rao@example.org"})]
    calls = []
    pipe = AgentPipeline(SimpleNamespace(chat=lambda *a, **kw: "Done"),
                         PhoneStore(tmp_path / "phone.db"), lambda: {},
                         memory=SimpleNamespace(retrieve_context=lambda q: [f.to_dict() for f in records]),
                         web_search=lambda **kw: calls.append(kw) or {"ok": True})
    pipe._write_memory = lambda *a: {}
    pipe._save_conversation = lambda *a: None
    cards = []
    async def reject(card):
        cards.append(card)
        return {"decision": "reject"}
    asyncio.run(pipe.run("Research this online", request_confirmation=reject))
    assert bool(calls) is (query in SEARCHES)
    assert bool(cards) is (query not in SEARCHES)
    if cards:
        assert cards[0]["kind"] == "egress"


@pytest.mark.parametrize("query", ["flights from Delhi in January 2027", "knee surgery recovery exercises"])
def test_a_word_pair_from_a_longer_private_text_is_not_a_copy(query):
    fact = UserFact("Record", "person", {"health": "recovering from knee surgery in January"})
    args = {"query": query}
    assert not check_egress("web_search", args, args, {}, REGISTRY, [fact])


@pytest.mark.parametrize("value,query", [("+91 98765 43210", "who owns 9876543210"), ("Imani Cruz", "records for Imani Cruz")])
def test_numbers_without_country_prefix_and_whole_values_flag(value, query):
    args = {"query": query}
    assert check_egress("web_search", args, args, {}, REGISTRY, [UserFact("Record", "person", {"value": value})])

