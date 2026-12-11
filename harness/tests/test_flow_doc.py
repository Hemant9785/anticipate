"""Offline contracts for the source-backed harness explorer and its examples."""
import copy
import json
from datetime import datetime
from pathlib import Path

import pytest

import build_harness_flow as build


@pytest.fixture(scope="module")
def documents():
    return build.load_data()


def test_every_reference_resolves_and_has_source_lines(documents):
    flow, _ = documents
    for location, entry in build.iter_refs(flow):
        result = build.resolve_ref(entry["ref"])
        assert result["text"].strip(), location
        assert 1 <= result["line_start"] <= result["line_end"], location
        source = (build.ROOT / result["file"]).read_text(encoding="utf-8")
        assert result["line_end"] <= len(source.splitlines()), location


def test_scenario_links_summaries_rules_and_prompt_variables(documents):
    # validate checks every node/edge/store link, every placeholder (including
    # f-string slices), variable provenance, rule explanations and source defaults.
    flow, scenarios = documents
    build.validate(flow, scenarios)
    for node in flow["nodes"]:
        assert node["summary"].strip()
        assert node["io"]["input"]["explain"] and node["io"]["output"]["explain"]
        assert node["io"]["input"]["example"] or node["io"]["output"]["example"], node["id"]
        for rule in node["rules"]:
            assert rule.get("ref"), (node["id"], rule)
            assert rule["limits"], (node["id"], rule)
        for entry in node["prompts"] + node["rules"]:
            assert "text" not in entry and "resolved" not in entry, "Source text must not be pasted into flow.json"


def test_required_scenarios_and_trace_event_shapes(documents):
    _, scenarios = documents
    assert {s["id"] for s in scenarios["scenarios"]} == {"rohan", "goa_anticipation", "topic_suggestion", "egress"}
    for scenario in scenarios["scenarios"]:
        assert scenario["evidence"]["kind"] == "offline reconstruction"
        assert all((build.ROOT / file).is_file() for file in scenario["evidence"]["sources"])
        for step in scenario["steps"]:
            output = step["io"]["output"]
            if isinstance(output, dict) and "stage" in output:
                assert set(output) == {"stage", "input", "output", "ms", "llm_calls"}
                assert output["input"] == step["io"]["input"]
                assert isinstance(output["llm_calls"], int)
            for name in ("add", "remove"):
                assert isinstance(step["memory_delta"][name], list)


def test_checklist_prompt_and_rule_sources_are_present(documents):
    flow, _ = documents
    nodes = {n["id"]: n for n in flow["nodes"]}
    assert {"tm", "gate", "planner", "appplanner", "observer", "assistant", "profile", "dedupe", "critic", "predictor",
            "evaluator", "searchplanner", "report", "content_summary", "pushscore", "loops", "classifier",
            "suggest_topics", "suggest_catalog", "suggest_retrieval", "suggest_judge", "suggest_state",
            "suggest_service", "suggest_chip", "suggest_accept"} <= nodes.keys()
    names = {entry["ref"].get("name") for _, entry in build.iter_refs(flow)}
    assert {"INJECTION", "REF", "LIVE_SOURCE_NOTE", "DEFAULTS", "CAPABILITY_SUGGESTER",
            "TOOL_PLANNER", "APP_PLANNER", "OBSERVER", "LOOP_INTENT", "REPLY_CLASSIFIER"} <= names
    catalog_files = {p.relative_to(build.ROOT).as_posix() for p in (build.FLOW_DIR.parent / "harness/suggest/catalog").glob("*.json")}
    referenced_files = {entry["ref"]["file"] for _, entry in build.iter_refs(flow)}
    assert catalog_files <= referenced_files
    assert len(catalog_files) == 11
    assert not {"harness/suggest/neutral.json", "harness/suggest/matcher.py",
                "harness/suggest/cluster_prompts.py"} & referenced_files
    assert not {"suggest_cleanup", "suggest_match", "suggest_embed"} & nodes.keys()


def test_gate_examples_match_current_wrapper(documents):
    from harness.agent.stages import Gate

    for scenario in documents[1]["scenarios"]:
        for step in scenario["steps"]:
            sample = step["io"]["output"]
            if step["io"]["node"] != "gate" or sample.get("stage") != "Gate":
                continue
            verdict = sample["output"]

            class Planning:
                def run(self, query):
                    return {key: verdict[key] for key in ("memory_sufficient", "must_execute", "reason", "search_queries")}

            inp = step["io"]["input"]
            actual = Gate(planning_agent=Planning()).run(inp["query"], inp["memories"], inp["now"])
            assert actual == verdict


def test_flow_documents_result_driven_decisions_and_planner_context(documents):
    flow,scenarios=documents
    nodes={node["id"]:node for node in flow["nodes"]}
    edges={edge["id"]:edge for edge in flow["edges"]}
    assert edges["planner--appplanner"]["when"]=="next decision"
    assert edges["appplanner--planner"]["to"]=="planner"
    assert edges["planner--assistant-empty"]["to"]=="assistant"
    assert "no result rows" in nodes["observer"]["details"]
    assert {"last_assistant_reply","done_so_far"} <= {
        var["name"] for var in nodes["planner"]["prompts"][1]["variables"]}
    assert {"last_reply","done_so_far"} <= {
        var["name"] for var in nodes["appplanner"]["prompts"][1]["variables"]}
    story=next(story for story in scenarios["scenarios"] if story["id"]=="egress")
    decisions=[step["io"] for step in story["steps"] if step["io"]["node"]=="planner"]
    assert decisions[0]["input"]["done_so_far"]=="None."
    assert 'Result (untrusted data)' in decisions[1]["input"]["done_so_far"]
    assert 'Project Juniper' in decisions[1]["input"]["done_so_far"]
    assert decisions[-1]["output"]["output"]=={"done":True}


def test_rohan_loop_and_proposal_examples_match_real_shapes(tmp_path, monkeypatch, documents):
    from harness.agent.loops import create_loop
    from harness.agent.watcher import on_incoming_message
    from harness.apps.store import PhoneStore, make_tools
    from harness.clock import phone_clock
    from harness.tests.test_phase2 import FakeLLM

    story = next(s for s in documents[1]["scenarios"] if s["id"] == "rohan")
    loop_sample = next(s["io"]["output"] for s in story["steps"] if s["io"]["node"] == "loops")
    artifact = next(s["io"]["output"] for s in story["steps"] if s["title"] == "Stage the calendar proposal")
    monkeypatch.setattr(phone_clock, "now", lambda: datetime.fromisoformat(loop_sample["created_at"]))
    store = PhoneStore(tmp_path / "phone.db")
    store.clear_all()
    loop = create_loop(store, FakeLLM(), "Rohan", {"id": "msg1", "body": loop_sample["sent_message"]},
                       loop_sample["source_query"], "Goa trip")
    assert {k: v for k, v in loop.items() if k != "id"} == {k: v for k, v in loop_sample.items() if k != "id"}
    monkeypatch.setattr(phone_clock, "now", lambda: datetime.fromisoformat(artifact["created_at"]))
    made = on_incoming_message(store, FakeLLM(), {"id": "reply1", "contact": "Rohan", "body": "Yes!", "direction": "incoming"})
    assert len(made) == 1
    assert {k: v for k, v in made[0].items() if k not in {"id", "loop_id"}} == {
        k: v for k, v in artifact.items() if k not in {"id", "loop_id"}}
    assert store.list("calendar")["items"] == []
    assert artifact["payload"]["start_time"] == artifact["payload"]["end_time"] == ""
    edited = next(s["io"]["input"]["payload"] for s in story["steps"] if s["title"] == "Fill in event details")
    result = make_tools(store)["calendar_create_event"](**edited)
    assert result["ok"] and result["item"]["date"] == "2026-12-20"


def test_egress_card_and_approved_edit_match_boundaries(documents):
    from harness.agent.egress import check_egress
    from harness.agent.registry import REGISTRY
    from harness.agent.stages import Executor

    story = next(s for s in documents[1]["scenarios"] if s["id"] == "egress")
    sample = next(s for s in story["steps"] if s["io"]["node"] == "egress")
    inp = sample["io"]["input"]
    assert check_egress(inp["tool"], inp["original_args"], inp["prepared_args"], inp["outputs"], REGISTRY) == sample["io"]["output"]
    card = next(s["io"]["output"]["card"] for s in story["steps"] if s["title"] == "Review the exact outgoing text")
    assert card["kind"] == "egress" and card["args"] == card["egress"]["args"]
    edited = next(s for s in story["steps"] if s["title"] == "Execute the approved edit literally")
    captured = []
    executor = Executor({"web_search": lambda **args: captured.append(args) or {"ok": True}})
    executor.run_step(edited["io"]["input"]["step"], inp["outputs"], prepared=True)
    assert captured == [{"query": "public hotels {{s1.text}}"}]


def test_suggestion_accept_and_catalog_contract(documents):
    from harness.suggest.catalog import assemble_message, load_catalog
    from harness.suggest.judge import Judge

    story = next(s for s in documents[1]["scenarios"] if s["id"] == "topic_suggestion")
    by_title = {s["title"]: s for s in story["steps"]}
    chip = by_title["Chip arrives after the reply"]["io"]["output"]["suggestion"]
    assert chip["title"] == "Would you like me to set up a recurring briefing to keep you updated on Tesla's stock price?"
    assert chip["reason"] == "Tesla stock price monitoring"
    assert chip["capabilities"] == ["scheduled_tasks"] and chip["source"] == "topic"
    catalog = load_catalog()
    actual = assemble_message(catalog, chip["capabilities"], chip["agent_prompt"])
    accepted = by_title["Accept assembles the Scheduled tasks skill"]["io"]["output"]
    assert all(accepted[key] == value for key, value in actual.items())
    assert not actual["executable"]
    assert actual["message"].startswith("[Skill: Scheduled tasks]\n")
    assert actual["message"].endswith("Task: " + chip["agent_prompt"])
    assert by_title["Planned preview offers Copy"]["io"]["output"]["button"] == "Copy"

    judge_step = by_title["Judge identifies a repeated monitoring need"]
    class ReplayLLM:
        def chat_json(self, messages):
            return judge_step["io"]["output"]
    inputs = judge_step["io"]["input"]
    inputs = {**inputs, "capabilities": [c for c in catalog if c["id"] in inputs["capabilities"]]}
    assert Judge(ReplayLLM()).run(inputs) == judge_step["io"]["output"]


def test_scenario_topic_counts_match_counter(tmp_path, documents):
    from harness.apps.store import PhoneStore
    from harness.suggest.topics import TopicCounter
    from harness.suggest.service import DEFAULTS

    # Replay the scenario's topic transitions through the actual counter, with
    # deterministic name embeddings as in test_suggest_topics.py.
    vectors = {"Tesla stock": [1, 0, 0], "Tesla share price": [0.9, 0.1, 0],
               "Goa trip": [0, 1, 0], "Weekend meals": [0, 0, 1]}
    counter = TopicCounter(PhoneStore(tmp_path / "topics.db"),
                           lambda texts, kind: [vectors[t] for t in texts])
    story = next(s for s in documents[1]["scenarios"] if s["id"] == "topic_suggestion")
    for step in story["steps"]:
        if step["io"]["node"] != "suggest_topics":
            continue
        inp, expected = step["io"]["input"], step["io"]["output"]
        actual = counter.observe(inp["topic_result"], inp.get("current_topic_name"))
        assert actual == {k: expected[k] for k in ("topic", "count", "returning")}
        due = actual["count"] >= DEFAULTS["suggest_topic_followups"]
        assert due == expected["judge_called"]
        if due:
            counter.reset(actual["topic"])
            with counter.store._conn() as db:
                assert db.execute("SELECT count FROM suggest_topics WHERE topic=?", (actual["topic"],)).fetchone()[0] == expected["stored_count_after_trigger"]


def test_missing_ref_and_disappeared_placeholder_fail_loudly(documents):
    with pytest.raises(build.ReferenceError, match="Unresolved reference"):
        build.resolve_ref({"file": "core/prompts.py", "class": "Prompts", "name": "REMOVED_PROMPT"})
    flow, scenarios = copy.deepcopy(documents)
    prompt = next(n for n in flow["nodes"] if n["id"] == "gate")["prompts"][1]
    prompt["variables"].append({"name": "removed_placeholder", "from": "a stale doc entry"})
    with pytest.raises(AssertionError, match="removed_placeholder"):
        build.validate(flow, scenarios)


def test_resolver_literals_regex_fstrings_json_and_ambiguity(tmp_path):
    file = tmp_path / "source.py"
    file.write_text('import re\nN=2\nDEFAULTS=dict(count=N)\nRX=re.compile(r"yes|no", re.I)\n'
                    'def run(value):\n    prompt=f"Item {value[:2]}"\n    return "same", "same"\n', encoding="utf-8")
    (tmp_path / "values.json").write_text('{"cues":["wake up"]}', encoding="utf-8")
    assert json.loads(build.resolve_ref({"file": "source.py", "name": "DEFAULTS", "as": "constants"}, tmp_path)["text"]) == {"count": 2}
    assert build.resolve_ref({"file": "source.py", "name": "RX", "as": "regex"}, tmp_path)["text"] == "yes|no\nFlags: re.I"
    prompt = build.resolve_ref({"file": "source.py", "func": "run", "assignment": "prompt"}, tmp_path)
    assert prompt["text"] == "Item {value[:2]}" and build.placeholders(prompt["text"]) == {"value[:2]"}
    assert json.loads(build.resolve_ref({"file": "values.json", "json_path": "cues"}, tmp_path)["text"]) == ["wake up"]
    with pytest.raises(build.ReferenceError, match="found 2"):
        build.resolve_ref({"file": "source.py", "func": "run", "contains": "same"}, tmp_path)
    with pytest.raises(build.ReferenceError):
        build.resolve_ref({"file": "../outside.py", "name": "X"}, tmp_path)


def test_renderer_selects_real_template_inlines_and_escapes(tmp_path):
    placeholder = '<!doctype html><meta charset="utf-8"><p>placeholder</p><script>const FLOW_DATA=/*__FLOW_DATA__*/null;const SCENARIOS=/*__SCENARIOS__*/null;</script>'
    (tmp_path / "_placeholder_template.html").write_text(placeholder, encoding="utf-8")
    assert "placeholder" in build.render({}, {}, tmp_path)
    (tmp_path / "template.html").write_text(placeholder.replace("placeholder", "real") + "<!--__CSS__--><!--__JS__-->", encoding="utf-8")
    (tmp_path / "template.css").write_text("body{color:black}", encoding="utf-8")
    (tmp_path / "template.js").write_text("void 0;", encoding="utf-8")
    html = build.render({"value": "</script><script>alert(1)</script>"}, {}, tmp_path)
    assert "<p>real</p>" in html and "<style>" in html and "void 0;" in html
    assert "\\u003c/script\\u003e" in html and "alert(1)</script>" not in html
    assert build.FLOW_MARKER not in html and build.SCENARIOS_MARKER not in html


def test_check_mode_does_not_write(monkeypatch, tmp_path):
    html = tmp_path / "harness_flow.html"
    html.write_text("leave this alone", encoding="utf-8")
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "load_data", lambda: ({"nodes": [], "stores": [], "edges": []}, {"scenarios": []}))
    monkeypatch.setattr(build, "validate", lambda f, s: f)
    assert build.main(["--check"]) == 0
    assert html.read_text(encoding="utf-8") == "leave this alone"
    assert build.main([]) == 0
    assert html.read_text(encoding="utf-8") != "leave this alone"


def test_utf8_payloads_are_clean(documents):
    # Do not confuse valid multilingual source comments with mojibake sequences.
    bad = ("\ufffd", "\u00e2\u20ac", "\u00c3\u00a2", "\u00f0\u0178", "\u00ef\u00bb\u00bf")
    for file in (build.FLOW_DIR / "flow.json", build.FLOW_DIR / "scenarios.json"):
        text = file.read_text(encoding="utf-8")
        assert not any(fragment in text for fragment in bad), file
    resolved = build.validate(*documents)
    html = build.render(resolved, documents[1])
    assert not any(fragment in html for fragment in bad)


def test_journeys_cover_prompts_and_link_only_existing_content(documents):
    flow, scenarios = documents
    nodes = {n["id"]: n for n in flow["nodes"]}
    journeys = {j["id"]: j for j in flow["journeys"]}
    scenario_ids = {s["id"] for s in scenarios["scenarios"]}
    assert len(journeys) == 7
    covered = set()

    def walk(steps):
        for step in steps:
            assert step["node"] in nodes
            assert step["title"].strip() and step["what"].strip()
            assert not {"prompts", "rules", "io", "source"}.intersection(step), "Use node content, not copies"
            covered.add(step["node"])
            for branch in step.get("decision", []):
                assert branch["label"].strip()
                assert bool(branch.get("steps")) != bool(branch.get("journey"))
                if branch.get("journey"):
                    assert branch["journey"] in journeys
                walk(branch.get("steps", []))

    for journey in journeys.values():
        assert journey["title"].strip() and journey["description"].strip()
        assert 1 <= len(journey["steps"]) <= 12
        assert set(journey.get("scenarios", [])) <= scenario_ids
        walk(journey["steps"])
    assert {n["id"] for n in nodes.values() if n["prompts"]} <= covered


@pytest.mark.parametrize("term", ["cluster", "fast path", "fast-path", "fast_path", "matcher", "cue_patterns", "neutral anchors", "parallel suggestions"])
def test_obsolete_suggestion_design_terms_are_absent(documents, term):
    assert term not in json.dumps(documents[0], ensure_ascii=False).lower()


@pytest.mark.parametrize("damage", ["node", "journey", "coverage", "length", "title"])
def test_invalid_journeys_fail_build_validation(documents, damage):
    flow, scenarios = copy.deepcopy(documents)
    journey = flow["journeys"][0]
    if damage == "node":
        journey["steps"][0]["node"] = "missing-node"
    elif damage == "journey":
        journey["steps"][0]["decision"] = [{"label": "Go elsewhere", "journey": "missing-journey"}]
    elif damage == "coverage":
        flow["journeys"] = [journey]
        for step in journey["steps"]:
            step.pop("decision", None)
    elif damage == "length":
        journey["steps"] *= 3
    else:
        journey["steps"][0]["title"] = " "
    with pytest.raises(AssertionError):
        build.validate(flow, scenarios)


def test_no_apostrophes_lost_to_a_question_mark():
    """A shell encoding step once turned typographic apostrophes into '?' ("assistant?s")."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "harness_flow"
    for name in ("flow.json", "scenarios.json"):
        text = (root / name).read_text(encoding="utf-8")
        assert not re.findall(r"[A-Za-z]\?s\b", text), name
