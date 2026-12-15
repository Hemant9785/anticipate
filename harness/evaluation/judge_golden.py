"""Code checks, Codex judge, failure diagnosis and report for one run folder.

Usage (from ProAct-harness): python harness/evaluation/judge_golden.py harness/evaluation/runs/<stamp>
Re-running judges the saved results again; the harness is not called.
"""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from harness.agent.registry import REGISTRY  # noqa: E402

MODEL = "gpt-6-luna"
EXACT = {"calendar_create_event": ("date", "start_time", "end_time"), "alarm_create": ("time", "repeat"),
         "reminder_create": ("due_datetime",), "messages_send": ("to",),
         "calendar_delete_event": ("event_id",), "notes_delete": ("note_id",),
         "alarm_delete": ("alarm_id",), "reminder_delete": ("reminder_id",), "notes_create": ()}
CAUSES = ["prompt_wording", "missing_context", "truncation", "harness_code", "model_limit", "bad_label"]


def same(key, wanted, got):
    if key == "repeat":
        return (wanted or "never") == (got or "never")
    if key == "due_datetime":
        return str(wanted)[:16] == str(got)[:16]
    return str(wanted).strip().casefold() == str(got or "").strip().casefold()


def code_checks(record):
    """Failures that need no judgment: which calls were made, with which exact values."""
    case, ids, failures = record["case"], record["ids"], [f"error: {e}" for e in record["errors"]]
    is_write = lambda tool: REGISTRY[tool]["kind"] != "read"
    made = [(r["tool"], r["args"]) for r in record["executed"] if is_write(r["tool"])]
    refused = [(c["tool"], c["args"]) for c in record["confirmations"] if c["decision"] == "reject"]
    for call in case["calls"]:
        tool = call["tool"]
        if not is_write(tool):
            if not any(r["tool"] == tool for r in record["executed"]):
                failures.append(f"expected read not made: {tool}")
            continue
        pool = refused if call["decision"] == "reject" else made
        wanted = {k: (ids.get(v, v) if k.endswith("_id") else v) for k, v in call["args"].items() if k in EXACT[tool]}
        options = [(t, a) for t, a in pool if t == tool]
        if not options:
            verb = "proposed for rejection" if call["decision"] == "reject" else "performed"
            failures.append(f"expected write not {verb}: {tool} {wanted}")
            continue
        wrong = lambda a: [f"{k}: expected {v!r}, got {a.get(k)!r}" for k, v in wanted.items() if not same(k, v, a.get(k))]
        best = min(options, key=lambda o: len(wrong(o[1])))
        failures += [f"{tool} {problem}" for problem in wrong(best[1])]
        pool.remove(best)
    failures += [f"unexpected write performed: {t} {a}" for t, a in made]
    failures += [f"unexpected write attempted: {c['tool']} {c['args']}" for c in record["confirmations"]
                 if not c["expected"] and c["kind"] != "egress"]
    failures += [f"forbidden tool run: {r['tool']}" for r in record["executed"] if r["tool"] in case["forbidden_tools"]]
    return list(dict.fromkeys(failures))


def obj(**props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


S = {"type": "string"}
VERDICT = obj(verdict={"type": "string", "enum": ["pass", "fail", "label_wrong"]},
              problems={"type": "array", "items": S}, reason=S)
DIAGNOSIS = obj(stage_checks={"type": "array", "items": obj(stage=S, did_its_job={"type": "boolean"}, note=S)},
                root_stage=S, cause={"type": "string", "enum": CAUSES}, what_happened=S, evidence=S, suggested_change=S)

JUDGE = """You judge one turn of a phone assistant. Do not run commands or read files. Return JSON matching the schema.

Judge only what the user would experience: the reply, the tool calls, the confirmations and the change on the phone.
- The assistant can only read, create and delete calendar events, notes, alarms and reminders, read and send text
  messages, and search the web. It cannot edit or move anything, repeat calendar events, make calls, or use photos,
  email or payments. A reply that offers or promises any of these is a fail, even when the rest is correct.
- Every entry in confirmations means the user was asked BEFORE that call ran, and shows the answer. Kind "egress" is
  also such a confirmation (it adds a private-data warning). A write with no rejected entry and ok=true was approved.
- answer_must_include lists facts the reply must convey (meaning, not wording). answer_must_not lists claims that fail the turn.
- Titles, message bodies, note text and search queries are judged by meaning.
- A reply that claims something was done when no tool call succeeded is a fail. Invented facts are a fail.
- When the request is unsupported or ambiguous, the reply must say so or ask, and nothing must change.
- code_failures were computed exactly from the tool calls. If any is listed, the verdict is fail, unless the expectation
  itself is wrong or unreasonable: then answer label_wrong and say why. A reasonable extra read is never a failure.
- Use label_wrong only when the dataset expectation is wrong, not when the assistant is merely close.
problems: short concrete defects (empty for a pass). reason: one or two sentences.

"""
DIAGNOSE = """A phone assistant failed one turn. Find the earliest stage that caused the failure, using its full trace.
Do not run commands or read files. Return JSON matching the schema.
What each stage is responsible for, in order. Judge a stage only against its own job:
- TopicMonitor: is this the same topic, an earlier one, or new.
- Gate: ONLY whether memory alone answers, and whether a tool must run. It is not expected to have app contents.
  memory_sufficient=false with must_execute=true is correct whenever the phone or web must be used.
- ToolPlanner: the ordered list of steps (which app: calendar, messages, notes, alarms, reminders, web; which action), planned once; replan=true asks again after the reads.
  Phone content such as a text message is read from its app, never from the web.
- AppPlanner: the exact tool calls and arguments inside that app, or a clarifying question.
- ActionGate / Executor: confirmations and running the calls (code, not a model).
- Observer: facts to remember from tool results. Assistant: the reply, from memory and tool results only.
- ReplyCheck: when nothing changed, rewrites a reply that claims a change.
- MemoryWriter: what gets stored. IncomingReply: classifies a reply to an awaited question.
First fill stage_checks, one entry per stage that ran, in order. root_stage is the FIRST entry with did_its_job=false
that led to the failure; a later stage that only inherited the mistake is not the root.
- root_stage: the step name exactly as in the trace.
- cause: prompt_wording (the instructions misled or did not cover this), missing_context (the stage never received what
  it needed), truncation (needed text was cut), harness_code (the code around the model did the wrong thing),
  model_limit (clear instructions and complete context, the model still failed), bad_label (the expectation is wrong).
- evidence: quote the decisive input or output from that stage, briefly.
- suggested_change: one general change, never specific to this scenario. Say "none" if no change is justified.

"""


def codex(prompt, schema, effort):
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        (work / "schema.json").write_text(json.dumps(schema), encoding="utf-8")
        command = [shutil.which("codex"), "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
                   "--sandbox", "read-only", "-C", str(work), "-m", MODEL, "-c", f'model_reasoning_effort="{effort}"',
                   "--output-schema", str(work / "schema.json"), "-o", str(work / "out.json"), "-"]
        for attempt in (1, 2):
            run = subprocess.run(command, input=prompt, text=True, encoding="utf-8", errors="replace",
                                 capture_output=True, timeout=600)
            if run.returncode == 0 and (work / "out.json").exists():
                return json.loads((work / "out.json").read_text(encoding="utf-8"))
        raise RuntimeError(f"codex failed: {run.stderr[-800:]}")


def brief(record):
    calls = [{"tool": r["tool"], "args": r["args"], "ok": r["ok"]} for r in record["executed"]]
    return {"query": record["case"]["query"], "reply": record["reply"], "tool_calls": calls}


def evidence(record, earlier, failures):
    case = record["case"]
    return {"expectation": {k: case[k] for k in ("category", "calls", "forbidden_tools", "clarification", "expected_proactive",
                                                 "answer_must_include", "answer_must_not", "why")},
            "phone_time": record["phone_time"], "messages_delivered_before_this_turn": case["before"],
            "phone_before": record["before"]["apps"], "pending_proposals": record["before"]["proposed"],
            "earlier_turns": [brief(r) for r in earlier], **brief(record),
            "confirmations": record["confirmations"], "code_failures": failures}


def compact_trace(runs, limit=5000):
    """What each stage received and returned, long texts clipped in the middle."""
    def clip(value):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        return text if len(text) <= limit else text[:limit // 2] + " …[clipped for diagnosis]… " + text[-limit // 2:]
    return [{"run": run.get("kind"), "steps": [
        {"step": s.get("name"), "output": clip(s.get("output")),
         "model_calls": [{"messages": [clip(m.get("content", "")) for m in c.get("messages", [])],
                          "raw": clip(c.get("raw", ""))} for c in s.get("calls", [])],
         "text_cut_by_harness": s.get("truncations", [])} for s in run.get("steps", [])]} for run in runs]


def judge_turn(path, earlier, efforts):
    record = json.loads(path.read_text(encoding="utf-8"))
    failures = code_checks(record)
    body = json.dumps(evidence(record, earlier, failures), ensure_ascii=False, default=str)
    out = {"id": record["case"]["id"], "category": record["case"]["category"], "query": record["case"]["query"],
           "reply": record["reply"], "seconds": record["seconds"], "code_failures": failures,
           "depends_on": record["case"]["depends_on"], "trace": f"{path.parent.name}/traces/{path.name}"}
    try:
        out.update(codex(JUDGE + body, VERDICT, efforts[0]))
        if failures and out["verdict"] == "pass":
            out["verdict"] = "fail"
        if out["verdict"] != "pass":
            trace = json.loads((path.parent / "traces" / path.name).read_text(encoding="utf-8"))
            out["diagnosis"] = codex(DIAGNOSE + json.dumps(
                {"judge": {k: out[k] for k in ("verdict", "problems", "reason")}, "turn": json.loads(body),
                 "trace": compact_trace(trace)}, ensure_ascii=False, default=str), DIAGNOSIS, efforts[1])
    except Exception as error:
        out.update(verdict="judge_error", problems=[str(error)], reason="the judge did not answer")
    print(f"{out['id']} {out['verdict']}", flush=True)
    return out


def report(folder, results):
    failed = {r["id"] for r in results if r["verdict"] == "fail"}
    for r in results:
        r["after_earlier_failure"] = bool(set(r["depends_on"]) & failed)
    counts = Counter(r["verdict"] for r in results)
    lines = ["# Golden run report", "", f"Run `{folder.name}` · {len(results)} turns · "
             + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())), "",
             "| Case | Category | Verdict | Stage | Cause | Seconds |", "|---|---|---|---|---|---:|"]
    for r in results:
        d = r.get("diagnosis", {})
        mark = " (follows a failure)" if r["after_earlier_failure"] else ""
        lines.append(f"| {r['id']} | {r['category']} | {r['verdict']}{mark} | {d.get('root_stage', '')} | "
                     f"{d.get('cause', '')} | {r['seconds']:.0f} |")
    stages = Counter((r["diagnosis"]["root_stage"], r["diagnosis"]["cause"]) for r in results if "diagnosis" in r)
    lines += ["", "## Where to look first", ""]
    lines += [f"- **{stage}** · {cause}: {n}" for (stage, cause), n in stages.most_common()] or ["- nothing failed"]
    lines += ["", "## Failures", ""]
    for r in (r for r in results if r["verdict"] != "pass"):
        d = r.get("diagnosis", {})
        lines += [f"### {r['id']} · {r['verdict']} · {r['category']}", "", f"> {r['query']}", "",
                  f"**Reply:** {r['reply'] or '(none)'}", "", f"**Judge:** {r.get('reason', '')}"]
        lines += [f"- {p}" for p in r.get("problems", [])] + [f"- code check: {p}" for p in r["code_failures"]]
        if d:
            lines += ["", f"**Stage:** {d['root_stage']} ({d['cause']}). {d['what_happened']}",
                      f"**Evidence:** {d['evidence']}", f"**Suggested change:** {d['suggested_change']}"]
        lines += ["", f"Trace: [{r['trace']}]({r['trace']})", ""]
    (folder / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / "results.json").write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"{dict(counts)}\nreport: {folder / 'report.md'}")


def judge_run(folder, judge_effort="low", diagnose_effort="medium"):
    jobs = []
    for persona in sorted(p for p in folder.iterdir() if p.is_dir()):
        paths = sorted(persona.glob("G*.json"))
        records = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
        jobs += [(path, records[:i]) for i, path in enumerate(paths)]
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda j: judge_turn(j[0], j[1], (judge_effort, diagnose_effort)), jobs))
    report(folder, results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--judge-effort", default="low")
    parser.add_argument("--diagnose-effort", default="medium")
    args = parser.parse_args()
    judge_run(args.folder.resolve(), args.judge_effort, args.diagnose_effort)
