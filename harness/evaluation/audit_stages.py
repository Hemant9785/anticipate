"""Audit every model stage's input and output, for every case of a run, passes included.

Usage (from ProAct-harness): python harness/evaluation/audit_stages.py harness/evaluation/runs/<stamp>
Writes audit.json (every stage call) and audit.md (per component) into the run folder.
"""
import argparse
import json
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from judge_golden import S, codex, obj  # noqa: E402

FAULTS = ["none", "prompt_gap", "model_limit", "missing_input", "harness_code", "inherited", "bad_label"]
AUDIT = obj(entries={"type": "array", "items": obj(
    n={"type": "integer"}, input_ok={"type": "boolean"}, output_ok={"type": "boolean"},
    fault={"type": "string", "enum": FAULTS}, hurt_user={"type": "boolean"}, note=S)})
SUMMARY = obj(patterns={"type": "array", "items": obj(
    pattern=S, count={"type": "integer"}, cases={"type": "array", "items": S},
    fix_type={"type": "string", "enum": ["system_prompt", "architecture", "model", "test_data"]}, fix=S)},
    verdict=S)

ROLES = """- TopicMonitor: is the message the same topic, an earlier topic, or new.
- Gate: ONLY whether memory alone answers, and whether a tool must run. It is not expected to see app contents.
- ToolPlanner: the ordered list of steps (app: calendar, messages, notes, alarms, reminders, web; plus an action), planned once; replan=true asks to be called again after the reads. An empty list means nothing to do.
- AppPlanner: the exact tool calls and arguments inside that app, or a clarifying question.
- Observer: facts worth remembering, taken from tool results only.
- Assistant: the reply, from memory and tool results only. The phone cannot edit or move items, repeat events,
  make calls, or use photos, email or payments.
- ReplyCheck: when nothing changed, rewrite a reply that claims a change.
- MemoryWriter: what gets stored from this turn.
- ReplyLoop: what answer a sent message is waiting for. IncomingReply: classify an incoming reply to it."""

PROMPT = """You audit each model call inside one turn of a phone assistant. Do not run commands or read files.
Return JSON matching the schema, with one entry for EVERY call listed in "calls", using its n.
Component jobs:
""" + ROLES + """
Judge each call only against its own job and only on what it was given.
- input_ok: false when the call lacked something its job needed (missing, cut, stale or wrong). Say what in note.
- output_ok: false when the output is wrong for its job, even if the turn still ended well.
- fault (why output or input is bad): prompt_gap = its instructions are silent, unclear or misleading on this;
  model_limit = instructions clear and input complete, the model still got it wrong; missing_input = the harness never
  gave it what it needed; harness_code = the code around the model misused a good output or built a bad input;
  inherited = it only repeats an earlier call's mistake; bad_label = the expected result is wrong. Use none when both are ok.
- hurt_user: true only if this problem changed what the user saw or what happened on the phone.
note: one concrete sentence naming the defect, empty when both are ok. Do not invent defects.

"""


def clip(value, limit):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit * 2 // 3] + " …[clipped for audit]… " + text[-limit // 3:]


def calls_of(runs):
    """Every model call of a turn in order, plus the decisions the code made between them."""
    calls, system, code = [], {}, []
    for run in runs:
        for step in run.get("steps", []):
            name = step.get("name")
            for call in step.get("calls", []):
                messages = call.get("messages", [])
                if len(messages) > 1:
                    system.setdefault(name, clip(messages[0].get("content", ""), 2500))
                    messages = messages[1:]
                calls.append({"n": len(calls) + 1, "stage": name,
                              "input": clip("\n".join(m.get("content", "") for m in messages), 5000),
                              "output": clip(call.get("raw", ""), 2000)})
            if name in ("MemoryRetrieval", "ActionGate", "Executor", "Repeated step treated as done",
                        "Repeated read sent back to the planner", "Inline delivery decision"):
                code.append({"after_call": len(calls), "step": name, "output": clip(step.get("output"), 900)})
    return calls, system, code


def audit_case(folder, result):
    persona = f"P{(int(result['id'][1:]) - 1) // 10 + 1:02d}"
    record = json.loads((folder / persona / f"{result['id']}.json").read_text(encoding="utf-8"))
    runs = json.loads((folder / persona / "traces" / f"{result['id']}.json").read_text(encoding="utf-8"))
    calls, system, code = calls_of(runs)
    case = record["case"]
    body = {"turn": {"query": case["query"], "expected": {k: case[k] for k in (
                "category", "calls", "forbidden_tools", "clarification", "answer_must_include",
                "answer_must_not", "expected_proactive", "why")},
                     "reply": record["reply"], "verdict": result["verdict"]},
            "system_prompts": system, "calls": calls, "code_steps": code}
    try:
        entries = codex(PROMPT + json.dumps(body, ensure_ascii=False, default=str), AUDIT, "medium")["entries"]
    except Exception as error:
        print(f"{result['id']} audit failed: {error}", flush=True)
        return {"id": result["id"], "error": str(error), "entries": []}
    stages = {c["n"]: c["stage"] for c in calls}
    entries = [{**e, "stage": stages[e["n"]], "case": result["id"]} for e in entries if e["n"] in stages]
    print(f"{result['id']} {len(entries)}/{len(calls)} calls, "
          f"{sum(not e['output_ok'] for e in entries)} wrong", flush=True)
    return {"id": result["id"], "verdict": result["verdict"], "calls": len(calls), "entries": entries}


def own_fault(entry):
    return not entry["output_ok"] and entry["fault"] not in ("inherited", "none", "bad_label")


def summarize(stage, entries):
    notes = [{k: e[k] for k in ("case", "input_ok", "output_ok", "fault", "hurt_user", "note")}
             for e in entries if e["note"] and e["fault"] not in ("none", "bad_label")]
    if not notes:
        return stage, {"patterns": [], "verdict": "No defects found."}
    prompt = (f"Defects found in the {stage} component of a phone assistant, one per line of an audit.\n"
              f"Component jobs:\n{ROLES}\nDo not run commands or read files. Group them into at most 5 recurring "
              "patterns, most frequent first. count = number of distinct cases. fix_type: system_prompt = clearer "
              "instructions would plausibly fix it; architecture = needs a change in code, data flow, checks or "
              "the split between components; model = only a stronger model; test_data = the test is wrong. Prefer "
              "a code check over a prompt where the rule can be checked exactly. fix: one general change, never "
              "specific to these scenarios. verdict: two sentences on this component.\n\n"
              + json.dumps(notes, ensure_ascii=False))
    return stage, codex(prompt, SUMMARY, "medium")


def report(folder, audits, summaries):
    by_stage = defaultdict(list)
    for audit in audits:
        for entry in audit["entries"]:
            by_stage[entry["stage"]].append(entry)
    order = sorted(by_stage, key=lambda s: -len({e["case"] for e in by_stage[s] if own_fault(e) and e["hurt_user"]}))
    lines = ["# Component audit", "", f"Run `{folder.name}` · {len(audits)} cases · "
             f"{sum(len(v) for v in by_stage.values())} model calls audited", "",
             "Cases are counted once per component. \"Own error\" excludes errors inherited from an earlier call.", "",
             "| Component | Calls | Cases | Bad input | Own error | Hurt the user | First to hurt | Main cause |",
             "|---|---:|---:|---:|---:|---:|---:|---|"]
    first = Counter()
    for audit in audits:
        for entry in audit["entries"]:
            if own_fault(entry) and entry["hurt_user"] and audit["verdict"] == "fail":
                first[entry["stage"]] += 1
                break
    for stage in order:
        items = by_stage[stage]
        cases = lambda test: len({e["case"] for e in items if test(e)})
        causes = Counter(e["fault"] for e in items if own_fault(e))
        lines.append(f"| {stage} | {len(items)} | {cases(lambda e: True)} | {cases(lambda e: not e['input_ok'])} | "
                     f"{cases(own_fault)} | {cases(lambda e: own_fault(e) and e['hurt_user'])} | {first[stage]} | "
                     f"{', '.join(f'{k} {v}' for k, v in causes.most_common(3))} |")
    for stage in order:
        summary = summaries.get(stage, {})
        lines += ["", f"## {stage}", "", summary.get("verdict", "")]
        for p in summary.get("patterns", []):
            lines += ["", f"- **{p['pattern']}** ({p['count']} cases: {', '.join(p['cases'][:8])})",
                      f"  - Fix ({p['fix_type']}): {p['fix']}"]
    (folder / "audit.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / "audit.json").write_text(json.dumps({"cases": audits, "summaries": summaries}, indent=1,
                                                  ensure_ascii=False), encoding="utf-8")
    print("\n".join(lines[:8 + len(order)]) + f"\nreport: {folder / 'audit.md'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--report-only", action="store_true", help="rebuild audit.md from audit.json")
    args = parser.parse_args()
    folder = args.folder.resolve()
    if args.report_only:
        saved = json.loads((folder / "audit.json").read_text(encoding="utf-8"))
        return report(folder, saved["cases"], saved["summaries"])
    results = json.loads((folder / "results.json").read_text(encoding="utf-8"))
    with ThreadPoolExecutor(4) as pool:
        audits = list(pool.map(lambda r: audit_case(folder, r), results))
        by_stage = defaultdict(list)
        for audit in audits:
            for entry in audit["entries"]:
                by_stage[entry["stage"]].append(entry)
        summaries = dict(pool.map(lambda item: summarize(*item), by_stage.items()))
    report(folder, audits, summaries)


if __name__ == "__main__":
    main()
