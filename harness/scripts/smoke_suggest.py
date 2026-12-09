"""Live embedding-only accuracy probe. Run manually; never generates text."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from harness.suggest.embed import make_embed_fn
from harness.suggest.matcher import CapabilityMatcher


# Labels describe the desired chip, not merely the subject of the sentence.
# Repeat pairs intentionally have the same matcher label: repeat-to-Cron is
# state/service behavior, tested offline rather than mixed into this accuracy score.
# Questions about the user's own phone data are DIRECT USE of that tool, so the expected result is none.
CASES = [
    ("What appointments do I have tomorrow?", "none"),
    ("What appointments do I have tomorrow?", "none"),
    ("Am I free for lunch on Friday?", "none"),
    ("Add this event to my calendar.", "none"),
    ("Add this event to my calendar.", "none"),
    ("Please cancel tomorrow's dentist appointment in my calendar.", "none"),
    ("I need somewhere to keep my ideas for the kitchen renovation.", "notes"),
    ("Save a note called Shopping with milk and eggs.", "none"),
    ("What did Mom text me about dinner?", "none"),
    ("Send Mom a message saying I will be late.", "none"),
    ("Do I have any alarms enabled for tomorrow morning?", "none"),
    ("Set an alarm for 6:30 tomorrow morning.", "none"),
    ("I keep sleeping through my morning wake-up time.", "alarm"),
    ("Which reminders are still pending today?", "none"),
    ("Remind me to pick up the medicine at five.", "none"),
    ("I forget small errands once I leave the house.", "reminders"),
    ("Could I combine my holiday photos into one collage?", "collage"),
    ("My camera roll is a mess of duplicates and screenshots.", "photo_organizer"),
    ("Can you help me understand my sleep and step trends?", "health_analyzer"),
    ("Check my calendar every morning before work.", "calendar+cron"),
    ("I wish my appointments could be checked automatically each day.", "calendar+cron"),
    ("Whenever an email from my manager arrives, let me know.", "email_trigger"),
    ("When Rohan texts about the trip, let me know.", "message_trigger"),
    ("I would like a recurring check every week.", "none"),
    ("What's 15% of 2,400?", "none"),
    ("Thanks, that helped.", "none"),
    ("The sky looks blue today.", "none"),
    ("I ate toast for breakfast.", "none"),
    ("Explain why the moon has phases.", "none"),
    ("My meeting went well yesterday.", "none"),
    ("What does the word recurring mean?", "none"),
    ("Set a reminder to check my calendar every Monday.", "none"),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", help="Override the configured Ollama endpoint")
    parser.add_argument("--model", help="Override embedding_model (never a generation model)")
    args = parser.parse_args()
    settings = {"endpoint": "http://localhost:11434", "embedding_model": "nomic-embed-text"}
    settings_path = Path(__file__).resolve().parents[1] / "data" / "settings.json"
    try:
        settings.update(json.loads(settings_path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    if args.endpoint:
        settings["endpoint"] = args.endpoint
    if args.model:
        settings["embedding_model"] = args.model
    matcher = CapabilityMatcher(make_embed_fn(lambda: settings))
    print("Embedding model:", settings["embedding_model"], "at", settings["endpoint"])
    print("Matcher probe only; no usage/cooldown gates. Repeat pairs test matching stability.")
    print("{:<76} | {:<23} | {:<23} | {:>5} | {}".format("line", "expected", "got", "score", "result"))
    hits = false_suggestions = errors = positive_hits = 0
    positives = sum(expected != "none" for _, expected in CASES)
    negatives = len(CASES) - positives
    try:
        matcher.build_index()
    except Exception as exc:
        print("Index unavailable:", str(exc))
        errors = len(CASES)
    for line, expected in CASES:
        got, score = "error", 0.0
        if not errors or matcher.index is not None:
            try:
                vector = matcher.embed_query(line)
                result = matcher.match(line, vector)
                suggestion = max(result["suggestions"], key=lambda s: s["confidence"], default=None)
                got = suggestion["key"] if suggestion else "none"
                score = suggestion["confidence"] if suggestion else max(
                    (hit["score"] for hit in result["ranked"]), default=0.0)
            except Exception as exc:
                errors += 1
                print("Embedding failure:", str(exc))
        passed = got == expected
        hits += passed
        positive_hits += passed and expected != "none"
        false_suggestions += expected == "none" and got not in {"none", "error"}
        print("{:<76} | {:<23} | {:<23} | {:5.2f} | {}".format(
            line, expected, got, score, "PASS" if passed else "FAIL"))
    print("\nHit rate: {}/{} ({:.1%}); capability hits: {}/{}".format(hits, len(CASES), hits / len(CASES), positive_hits, positives))
    print("False suggestions on negative controls: {}/{}; embedding errors: {}".format(false_suggestions, negatives, errors))
    return 0


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        pass
    except Exception as exc:
        print("Probe unavailable:", str(exc))
    # Diagnostic only: a bad hit rate or an unavailable embedding server is not a CI failure.
    sys.exit(0)
