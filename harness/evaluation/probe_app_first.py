"""Check that app-dependent questions read the apps, and narrow ones stay narrow, with the real model.

Usage (from ProAct-harness): python harness/evaluation/probe_app_first.py [settings run folder] [repeats]
Needs Ollama. Prints per-query rates for the ToolPlanner and the Gate; exit code 1 if a rule fails.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")
from harness.agent.llm import OllamaLLM  # noqa: E402
from harness.agent.stages import Gate, ToolPlanner  # noqa: E402

BRIEF = {"calendar", "reminders", "alarms", "messages", "notes"}
# (query, apps the plan must read, apps it must not touch, writes allowed)
PLANNER = [
    ("prepare me for the week", BRIEF, {"web"}),
    ("help me get ready for today", BRIEF, {"web"}),
    ("anything important coming up this week?", BRIEF, {"web"}),
    ("what time is my client review tomorrow", {"calendar"}, {"web", "notes", "messages"}),
    ("text Ritu that I am running late", {"messages"}, {"web", "calendar"}),
    ("I like tea in the morning, remember that", set(), {"web", "calendar", "notes", "messages", "reminders", "alarms"}),
    ("what's the weather like in Pune this weekend", {"web"}, {"calendar", "notes", "messages"}),
]
OLD_MEETING = [{"facts": [{"entity": "Client review", "attributes": {"when": "Tuesday 3pm", "where": "Studio 3, Indiranagar"}}]}]
# (query, must run tools)
GATE = [("prepare me for the day", True), ("what's on my plate this week?", True),
        ("when is my client review?", True), ("I run a transport business in Ludhiana, remember that", False)]


def main():
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else sorted((ROOT / "harness/evaluation/runs").iterdir())[-1]
    repeats = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    settings = {**json.loads((folder / "run.json").read_text(encoding="utf-8"))["settings"], "debug_trace": False}
    llm = OllamaLLM(lambda: settings)
    now = "2026-12-15T09:00:00+05:30"
    failed = 0
    for query, need, avoid in PLANNER:
        good = 0
        for _ in range(repeats):
            steps = ToolPlanner(llm).run(query, OLD_MEETING, now).get("steps", [])
            apps = {s["app"] for s in steps}
            good += need <= apps and not (apps & avoid) and (query.startswith(("text", "I like")) or all(s["action"] == "read" for s in steps))
        print(f"planner {good}/{repeats}  {query!r}")
        failed += good < repeats
    for query, run_tools in GATE:
        good = sum(Gate(llm).run(query, OLD_MEETING, now)["answerable"] is not run_tools for _ in range(repeats))
        print(f"gate    {good}/{repeats}  {query!r} -> {'tools' if run_tools else 'memory'}")
        failed += good < repeats
    print("rules not met:", failed)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
