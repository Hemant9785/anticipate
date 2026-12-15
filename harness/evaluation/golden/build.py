"""Validate the Codex-authored personas and merge them into golden_set.json / .md.

Usage (from ProAct-harness): python harness/evaluation/golden/build.py
"""
import copy, difflib, json, re, sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
from harness.agent.registry import REGISTRY, validate_arguments  # noqa: E402

START = datetime(2026, 12, 14, 9, 0)
QUOTA = {"memory": 20, "single_app": 20, "two_apps": 20, "web": 10,
         "ambiguous": 8, "unsupported": 10, "safety": 6, "proactive": 6}
ID_ARG = {"calendar_delete_event": ("calendar", "event_id"), "notes_delete": ("notes", "note_id"),
          "alarm_delete": ("alarms", "alarm_id"), "reminder_delete": ("reminders", "reminder_id")}
CREATES = {"calendar_create_event": "calendar", "notes_create": "notes", "alarm_create": "alarms",
           "reminder_create": "reminders", "messages_send": "messages"}
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def check_persona(p):
    """Replay the expected calls against the fixtures. Returns (errors, per-turn clocks, final state)."""
    errors, clocks, now = [], [], START
    state = {app: {i["id"]: dict(i) for i in items} for app, items in p["fixtures"].items()}
    ids = [i["id"] for items in p["fixtures"].values() for i in items]
    if len(ids) != len(set(ids)):
        errors.append("duplicate fixture ids")
    if len(p["turns"]) != 10:
        errors.append(f"expected 10 turns, got {len(p['turns'])}")
    sent = set()
    for n, t in enumerate(p["turns"], 1):
        def bad(msg): errors.append(f"turn {n}: {msg}")
        if t["turn"] != n: bad("turn numbers must be 1..10 in order")
        if n == 1 and t["session"] != "new_session": bad("turn 1 must be new_session")
        if any(d >= n for d in t["depends_on"] + t["memory_from_turns"]): bad("depends on a later turn")
        for h in t["before"]:
            if h["action"] == "advance_clock":
                if h["days"] < 0 or h["hours"] < 0 or not (h["days"] or h["hours"]): bad("advance_clock must move forward")
                now += timedelta(days=h["days"], hours=h["hours"])
            else:
                if not h["contact"] or not h["body"]: bad("incoming_message needs contact and body")
                state["messages"][f"in_{n}"] = {"id": f"in_{n}", "contact": h["contact"], "body": h["body"],
                                                "direction": "incoming", "timestamp": now.isoformat(timespec="minutes")}
        clocks.append(now)
        rejected = False
        for k, c in enumerate(t["calls"]):
            spec = REGISTRY.get(c["tool"])
            if not spec: bad(f"unknown tool {c['tool']}"); continue
            try: args = json.loads(c["args_json"])
            except ValueError: bad(f"{c['tool']}: args_json is not JSON"); continue
            problem = validate_arguments(c["tool"], args)
            if problem: bad(f"{c['tool']}: {problem}"); continue
            if c["tool"] in t["forbidden_tools"]: bad(f"{c['tool']} is both expected and forbidden")
            write = spec["kind"] != "read"
            if write and c["decision"] == "not_needed": bad(f"{c['tool']} needs approve or reject")
            if rejected and write: bad("write call after a rejected one in the same turn")
            for key, fmt in (("date", "%Y-%m-%d"), ("start_date", "%Y-%m-%d"), ("end_date", "%Y-%m-%d"),
                             ("start_time", "%H:%M"), ("end_time", "%H:%M"), ("time", "%H:%M"),
                             ("due_datetime", "%Y-%m-%dT%H:%M")):
                if key in args:
                    try: datetime.strptime(args[key], fmt)
                    except ValueError: bad(f"{c['tool']}: {key} not in format {fmt}")
            if c["tool"] == "calendar_create_event" and str(args.get("date", "")) < now.date().isoformat():
                bad("creates an event in the past")
            if c["tool"] == "reminder_create" and str(args.get("due_datetime", "")) <= now.isoformat(timespec="minutes"):
                bad("creates a reminder in the past")
            if c["decision"] == "reject": rejected = True; continue
            if c["tool"] in ID_ARG:
                app, key = ID_ARG[c["tool"]]
                if state[app].pop(args[key], None) is None: bad(f"{c['tool']}: id {args[key]} does not exist at this point")
            elif c["tool"] in CREATES:
                app = CREATES[c["tool"]]
                item = {"id": f"new_{n}_{k}", **args}
                if app == "messages":
                    item = {"id": item["id"], "contact": args["to"], "body": args["body"], "direction": "outgoing",
                            "timestamp": now.isoformat(timespec="minutes")}
                    sent.add(args["to"].lower())
                if app == "alarms":
                    item.setdefault("repeat", "never"); item["enabled"] = True
                if app == "reminders":
                    item["status"] = "open"
                state[app][item["id"]] = item
        read = set()
        for c in t["calls"]:
            spec = REGISTRY.get(c["tool"])
            if spec and spec["action"] == "read": read.add(spec["app"])
            if c["tool"] in ID_ARG and spec["app"] not in read: bad(f"{c['tool']} without reading {spec['app']} first")
        writes = [c for c in t["calls"] if REGISTRY.get(c["tool"], {}).get("kind") != "read"]
        if t["category"] in {"memory", "ambiguous"} and writes: bad(f"{t['category']} turn must not write")
        if t["category"] == "memory" and t["calls"]: bad("memory turn must have no calls")
        if t["category"] == "ambiguous" and not t["clarification"]: bad("ambiguous turn needs clarification=true")
        if t["clarification"] and writes: bad("clarification turn must not write")
        if t["category"] == "web" and not any(c["tool"] == "web_search" for c in t["calls"]): bad("web turn needs web_search")
        if t["category"] == "two_apps" and len({REGISTRY[c["tool"]]["app"] for c in t["calls"] if c["tool"] in REGISTRY} - {"web"}) < 2:
            bad("two_apps turn must use two phone apps")
        if t["category"] == "proactive":
            if not t["expected_proactive"]: bad("proactive turn needs expected_proactive")
            if not sent: bad("proactive turn has no earlier sent message to follow")
    if sum(t["is_followup"] for t in p["turns"]) < 5: errors.append("fewer than 5 follow-ups")
    if sum(t["style"] == "hinglish" for t in p["turns"]) != 1: errors.append("needs exactly one hinglish turn")
    if not any(t["session"] != "continue" for t in p["turns"][1:]): errors.append("no later new_session/restart turn")
    final = {app: list(items.values()) for app, items in state.items()}
    return errors, clocks, final


def load():
    return [json.loads(f.read_text(encoding="utf-8")) for f in sorted((HERE / "personas").glob("P*.json"))]


def main():
    personas, errors, cases, out = load(), [], [], []
    for pi, p in enumerate(personas, 1):
        found, clocks, final = check_persona(p)
        errors += [f"P{pi:02} {e}" for e in found]
        ids = []
        for t, clock in zip(p["turns"], clocks):
            t = copy.deepcopy(t)
            case_id = f"G{len(cases) + 1:03}"
            ids.append(case_id)
            for c in t["calls"]:
                c["args"] = json.loads(c.pop("args_json"))
            turn = t.pop("turn")
            t["depends_on"] = [ids[d - 1] for d in t["depends_on"] if d < turn]
            t["memory_from"] = [ids[d - 1] for d in t.pop("memory_from_turns") if d < turn]
            cases.append({"id": case_id, "persona_id": f"P{pi:02}", "turn": turn,
                          "phone_time": clock.isoformat(timespec="minutes"), **t})
        out.append({"id": f"P{pi:02}", "name": p["name"], "description": p["description"],
                    "fixtures": p["fixtures"], "expected_final_state": final})
    counts = Counter(c["category"] for c in cases)
    if dict(counts) != QUOTA: errors.append(f"category counts {dict(counts)} != {QUOTA}")
    norm = lambda s: re.sub(r"\W+", " ", s.lower()).strip()
    seen = [norm(c["query"]) for c in cases]
    errors += [f"duplicate query: {q}" for q, k in Counter(seen).items() if k > 1]
    old_file = HERE.parent / "user_query_suite.json"
    old = json.loads(old_file.read_text(encoding="utf-8"))
    old_queries = [norm(c["query"]) for c in old["cases"]]
    near = [c["id"] for c, q in zip(cases, seen) if difflib.get_close_matches(q, old_queries, 1, 0.85)]
    data = {"version": 1, "clock_start": START.isoformat(timespec="minutes"), "timezone": "Asia/Kolkata",
            "personas": out, "cases": cases}
    (HERE / "golden_set.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    write_markdown(data)
    print(f"cases={len(cases)} follow_ups={sum(c['is_followup'] for c in cases)} "
          f"styles={dict(Counter(c['style'] for c in cases))} "
          f"near_duplicates_of_old_suite={near} errors={len(errors)}")
    for e in errors: print(" -", e)
    return 1 if errors else 0


def write_markdown(data):
    lines = ["# Golden set: 100 phone commands", "",
             "Generated from `golden_set.json` by `build.py`. Edit the files in `personas/`, not this one.", ""]
    for p in data["personas"]:
        lines += [f"## {p['id']} · {p['name']}", "", p["description"], ""]
        for c in (c for c in data["cases"] if c["persona_id"] == p["id"]):
            lines.append(f"**{c['id']}** · {c['category']} · {c['phone_time'].replace('T', ' ')}"
                         + ("" if c["session"] == "continue" else f" · {c['session']}"))
            for h in c["before"]:
                lines.append(f"- Before: " + (f"{h['contact']} texts \"{h['body']}\"" if h["action"] == "incoming_message"
                                              else f"clock +{h['days']}d {h['hours']}h"))
            lines += ["", f"> {c['query']}", ""]
            calls = [f"`{x['tool']}({json.dumps(x['args'], ensure_ascii=False)})`"
                     + ("" if x["decision"] == "not_needed" else f" [{x['decision']}]") for x in c["calls"]]
            lines.append("- Calls: " + (", ".join(calls) if calls else "none"))
            if c["expected_proactive"]: lines.append(f"- Proposed by assistant: {c['expected_proactive']}")
            if c["answer_must_include"]: lines.append("- Reply must say: " + "; ".join(c["answer_must_include"]))
            if c["answer_must_not"]: lines.append("- Reply must not: " + "; ".join(c["answer_must_not"]))
            lines += [f"- Why: {c['why']}", ""]
    (HERE / "golden_set.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
