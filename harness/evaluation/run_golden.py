"""Drive the harness through golden personas, save everything, then judge.

Usage (from ProAct-harness):
    python harness/evaluation/run_golden.py P01 [P02 ...]     # or: all

Each persona gets its own harness server and data folder, so your own data is never touched.
Needs Ollama (harness) and the Codex CLI (judge).
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
EVAL = ROOT / "harness" / "evaluation"
GOLDEN = EVAL / "golden" / "golden_set.json"
APPS = ("calendar", "messages", "notes", "alarms", "reminders")
ZONE = "+05:30"


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1, ensure_ascii=False), encoding="utf-8")


class Harness:
    """One isolated harness server."""
    def __init__(self, data, log):
        self.data, self.log, self.process = data, log, None

    def start(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {**os.environ, "PROACT_DATA_DIR": str(self.data), "PYTHONIOENCODING": "utf-8"}
        self.output = open(self.log, "ab")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "harness.server:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=ROOT, env=env, stdout=self.output, stderr=subprocess.STDOUT)
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=httpx.Timeout(900, connect=5))
        for _ in range(120):
            if self.process.poll() is not None:
                break
            try:
                self.http.get("/api/clock", timeout=2)
                return
            except httpx.HTTPError:
                time.sleep(1)
        raise RuntimeError(f"harness did not start; see {self.log}")

    def stop(self):
        if self.process:
            self.process.terminate()
            self.process.wait(timeout=30)
            self.output.close()
            self.http.close()
            self.process = None

    def call(self, method, url, **kwargs):
        response = self.http.request(method, url, **kwargs)
        response.raise_for_status()
        return response.json()

    def snapshot(self):
        return {"apps": {a: self.call("GET", f"/api/apps/{a}")["items"] for a in APPS},
                "proposed": self.call("GET", "/api/proposed"),
                "open_loops": self.call("GET", "/api/open-loops")}

    def memory(self):
        found = {}
        for section in ("profile", "facts", "knowledge"):
            try:
                found[section] = self.call("GET", f"/api/memory/{section}")
            except httpx.HTTPError as error:
                found[section] = {"error": str(error)}
        return found

    def traces(self, seen):
        """Full debug traces of runs not exported yet (the harness keeps only the latest 200)."""
        for _ in range(60):
            runs = self.call("GET", "/api/debug/runs")
            runs = runs.get("runs", []) if isinstance(runs, dict) else runs
            fresh = [r for r in runs if r["id"] not in seen]
            if not any(r.get("status") == "running" for r in fresh):
                break
            time.sleep(1)
        seen.update(r["id"] for r in fresh)
        return [self.call("GET", f"/api/debug/runs/{r['id']}") for r in reversed(fresh)]


def choose(card, pending):
    """Answer a confirmation as the dataset says. A write the dataset does not expect is rejected."""
    for call in pending:
        if call["tool"] == card["tool"]:
            if call["decision"] == "not_needed":      # unexpected private-data warning on a search
                return "approve", True
            pending.remove(call)
            return call["decision"], True
    return "reject", False


def chat(harness, query, session, expected):
    """One user message. Returns reply, executed tool calls, confirmation cards, stage trace, errors."""
    result = {"reply": "", "executed": [], "confirmations": [], "stages": [], "errors": []}
    pending = list(expected)
    with harness.http.stream("POST", "/api/chat", json={"message": query, "session_id": session}) as response:
        if response.status_code != 200:
            response.read()
            result["errors"].append(f"HTTP {response.status_code}: {response.text}")
            return result
        for line in response.iter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            kind = event.get("type")
            if kind == "confirmation":
                decision, was_expected = choose(event["card"], pending)
                result["confirmations"].append({**event["card"], "decision": decision, "expected": was_expected})
                harness.call("POST", f"/api/confirm/{event['id']}", json={"decision": decision})
            elif kind == "trace":
                stage = event["trace"]
                result["stages"].append(stage)
                if stage.get("stage") == "Executor":
                    step, output = stage["input"]["step"], stage.get("output") or {}
                    result["executed"].append({"tool": step["tool"], "args": step.get("args", {}),
                                               "ok": output.get("ok"), "output": output})
            elif kind == "final":
                result["reply"] = event["answer"]
            elif kind == "error":
                result["errors"].append(event.get("error"))
    return result


def run_persona(dataset, persona, folder, settings):
    cases = [c for c in dataset["cases"] if c["persona_id"] == persona["id"]]
    data = folder / persona["id"] / "data"
    write_json(data / "settings.json", settings)
    harness = Harness(data, folder / persona["id"] / "server.log")
    seen, session, clock = set(), 0, cases[0]["phone_time"]

    def set_clock(value):
        harness.call("PUT", "/api/clock", json={"phone_time": value + ZONE})

    try:
        harness.start()
        set_clock(clock)
        harness.call("POST", "/api/data/clear", json={"scopes": ["phone_empty"]})
        probe = harness.call("GET", "/api/memory/profile")
        if not probe.get("ok"):
            raise RuntimeError(f"memory unavailable: {probe}")
        for app in APPS:
            for item in persona["fixtures"][app]:
                item = {k: v for k, v in item.items() if v != ""}
                if app == "messages":
                    item["timestamp"] += ZONE
                harness.call("POST", f"/api/apps/{app}", json=item)
        harness.traces(seen)
        ids = {}                                   # dataset id (new_4_0, in_4) -> real id
        for case in cases:
            started = time.time()
            if case["session"] == "restart":
                now = harness.call("GET", "/api/clock")["phone_time"][:16]
                harness.stop()
                harness.start()
                set_clock(now)
            if case["session"] != "continue":
                session += 1
            for hook in case["before"]:
                if hook["action"] == "advance_clock":
                    harness.call("POST", "/api/clock/advance", json={"days": hook["days"], "hours": hook["hours"]})
                else:
                    sent = harness.call("POST", "/api/phone/send-incoming-message",
                                        json={"contact": hook["contact"], "body": hook["body"]})
                    ids[f"in_{case['turn']}"] = sent["item"]["id"]
            before = harness.snapshot()
            expected = [c for c in case["calls"]]
            try:
                outcome = chat(harness, case["query"], f"{persona['id']}-s{session}", expected)
            except httpx.HTTPError as error:
                outcome = {"reply": "", "executed": [], "confirmations": [], "stages": [], "errors": [repr(error)]}
            after = harness.snapshot()
            # Match what the harness created to the dataset's ids, in expected order.
            used = set()
            for index, call in enumerate(case["calls"]):
                for done, run in enumerate(outcome["executed"]):
                    created = (run["output"].get("item") or {}).get("id")
                    if done not in used and run["tool"] == call["tool"] and run["ok"] and created:
                        ids[f"new_{case['turn']}_{index}"] = created
                        used.add(done)
                        break
            write_json(folder / persona["id"] / f"{case['id']}.json", {
                "case": case, "phone_time": harness.call("GET", "/api/clock")["phone_time"],
                "ids": dict(ids), "seconds": round(time.time() - started, 1),
                "before": before, "after": after, "memory_after": harness.memory(), **outcome})
            write_json(folder / persona["id"] / "traces" / f"{case['id']}.json", harness.traces(seen))
            print(f"{case['id']} {time.time() - started:6.1f}s calls={[r['tool'] for r in outcome['executed']]}"
                  f"{' ERROR' if outcome['errors'] else ''}", flush=True)
    finally:
        harness.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("personas", nargs="+", help="persona ids such as P01, or all")
    parser.add_argument("--no-judge", action="store_true")
    parser.add_argument("--judge-effort", default="low")
    parser.add_argument("--diagnose-effort", default="medium")
    args = parser.parse_args()
    dataset = json.loads(GOLDEN.read_text(encoding="utf-8"))
    wanted = [p for p in dataset["personas"] if "all" in args.personas or p["id"] in args.personas]
    if not wanted:
        parser.error("no matching persona")
    folder = EVAL / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    live = ROOT / "harness" / "data" / "settings.json"
    settings = json.loads(live.read_text(encoding="utf-8")) if live.exists() else {}
    settings.update(suggest_enabled=False, idle_auto=False, auto_approve_write_self=False, debug_trace=True)
    write_json(folder / "run.json", {"personas": [p["id"] for p in wanted], "settings": settings,
                                     "commit": subprocess.run(["git", "describe", "--always", "--dirty"], cwd=ROOT,
                                                              capture_output=True, text=True).stdout.strip()})
    print("run folder:", folder, flush=True)
    for persona in wanted:
        try:
            run_persona(dataset, persona, folder, settings)
        except Exception as error:
            print(f"{persona['id']} aborted: {error!r}", flush=True)
    if not args.no_judge:
        from judge_golden import judge_run
        judge_run(folder, args.judge_effort, args.diagnose_effort)


if __name__ == "__main__":
    main()
