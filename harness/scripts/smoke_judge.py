"""Manual live judge probes; never imported or run by pytest."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from harness.agent.llm import OllamaLLM
from harness.clock import phone_clock
from harness.suggest.catalog import load_catalog
from harness.suggest.judge import Judge


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default="http://localhost:11434")
    parser.add_argument("--model", default="gemma4:e4b")
    args = parser.parse_args()
    settings = {"endpoint": args.endpoint, "model": args.model}
    judge = Judge(OllamaLLM(lambda: settings))
    probes = [
        ("Repeated lookup", "Local weather", ["What is tomorrow's weather?", "What is tomorrow's weather?"], "What is tomorrow's weather?", True),
        ("Exploration", "Gardening", ["How do roots absorb water?", "Why do leaves change color?"], "What attracts pollinators?", False),
        ("Different writes", "Notes", ["Save a note about the book club", "Save a note about the plumber"], "Save a note about my packing list", False),
        ("Different requests", "Planning", ["When is my appointment?", "Find a soup recipe"], "How far is the museum?", False),
    ]
    for label, topic, recent, query, expected in probes:
        result = judge.run({"topic": topic, "returns": 2, "recent": recent, "user_query": query,
            "user_profile": "", "now": phone_clock.iso(), "capabilities": load_catalog(), "declined": []})
        print(json.dumps({"probe": label, "expected": expected, "result": result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
