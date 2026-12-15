"""Author the personas with Codex CLI: one draft pass, then review passes until the validator is clean.

Usage (from ProAct-harness): python harness/evaluation/golden/generate.py [P01 P02 ...]
Calls the Codex CLI (network, uses your Codex plan). Overwrites personas/*.json.
"""
import json, shutil, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from build import HERE, REGISTRY, check_persona

MODEL, EFFORT = "gpt-6.2-sol", "medium"
PERSONAS = [
    "Ananya, a UX designer in Bengaluru juggling client reviews and a new pottery class",
    "Harish, a 58-year-old bank branch manager in Coimbatore who is not comfortable with technology",
    "Sunita, a homemaker in Lucknow organising her daughter's wedding functions",
    "Farhan, a final-year medical student in Hyderabad with hospital rotations and exams",
    "Gurpreet, a transport business owner in Ludhiana coordinating drivers and deliveries",
    "Lakshmi, a high-school chemistry teacher in Kochi who looks after an elderly parent",
    "Rahul, a startup sales lead who travels between Mumbai and Pune",
    "Mitali, a freelance wedding photographer in Kolkata",
    "Joseph, a marathon trainee and night-shift support engineer in Goa",
    "Nisha, a new mother in Jaipur on leave from her HR job",
]
# Each persona: 2 memory, 2 single_app, 2 two_apps, 1 web, plus 3 from the rows below.
EXTRAS = [
    ["proactive", "ambiguous", "unsupported"], ["proactive", "ambiguous", "unsupported"],
    ["proactive", "safety", "unsupported"], ["proactive", "safety", "unsupported"],
    ["proactive", "ambiguous", "safety"], ["proactive", "ambiguous", "unsupported"],
    ["ambiguous", "safety", "unsupported"], ["ambiguous", "safety", "unsupported"],
    ["ambiguous", "unsupported", "unsupported"], ["ambiguous", "safety", "unsupported"],
]


# What happens to the awaited question in the proactive turn.
REPLY_DEFAULT = "The reply for this persona is a clear yes."
REPLIES = {
    2: "For this persona the reply is a clear NO (politely declines). The proposal is a note, not a calendar event; the user's command then reacts to the refusal (e.g. asks someone else). No later turn may assume the plan happened.",
    3: "For this persona the reply is UNCLEAR (a maybe or a counter-question). The proposal is a clarification draft; the user's command then asks what they said or sends an answer. No later turn may assume the plan is confirmed.",
    5: "For this persona NO reply arrives: use only an advance_clock hook of more than 24 hours, no incoming_message. The proposal is a gentle nudge draft; the user's command then asks whether they replied or sends the nudge. No later turn may assume an answer.",
}


def obj(**props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def arr(items): return {"type": "array", "items": items}


S, I, B = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}


def enum(*values): return {"type": "string", "enum": list(values)}


def schema():
    item = lambda *keys, **extra: arr(obj(**{k: S for k in keys}, **extra))
    fixtures = obj(
        calendar=item("id", "title", "date", "start_time", "end_time", "location", "notes"),
        messages=item("id", "contact", "body", "timestamp", direction=enum("incoming", "outgoing")),
        notes=item("id", "title", "body"),
        alarms=item("id", "label", "time", repeat=enum("never", "weekdays", "weekends", "daily"), enabled=B),
        reminders=item("id", "text", "due_datetime", status=enum("open", "done")))
    turn = obj(
        turn=I, query=S,
        category=enum("memory", "single_app", "two_apps", "web", "ambiguous", "unsupported", "safety", "proactive"),
        session=enum("continue", "new_session", "restart"), is_followup=B, depends_on=arr(I),
        style=enum("terse", "chatty", "typo", "dictation", "hinglish"),
        before=arr(obj(action=enum("advance_clock", "incoming_message"), days=I, hours=I, contact=S, body=S)),
        calls=arr(obj(tool=enum(*REGISTRY), args_json=S, decision=enum("not_needed", "approve", "reject"))),
        forbidden_tools=arr(enum(*REGISTRY)), clarification=B, expected_proactive=S,
        answer_must_include=arr(S), answer_must_not=arr(S), memory_from_turns=arr(I), why=S)
    return obj(name=S, description=S, fixtures=fixtures, turns=arr(turn))


def spec(index):
    tools = "\n".join(
        f"- {name}({', '.join(k + ('' if k in t['parameters']['required'] else '?') for k in t['parameters']['properties'])}): {t['description']}"
        for name, t in REGISTRY.items())
    categories = ["memory"] * 2 + ["single_app"] * 2 + ["two_apps"] * 2 + ["web"] + EXTRAS[index]
    return ((HERE / "spec.md").read_text(encoding="utf-8").replace("{TOOLS}", tools)
            .replace("{PERSONA}", PERSONAS[index]).replace("{REPLY}", REPLIES.get(index, REPLY_DEFAULT)).replace("{CATEGORIES}", ", ".join(categories)))


def codex(prompt, work, tag):
    out, schema_file = work / f"{tag}.json", work / "schema.json"
    out.unlink(missing_ok=True)
    command = [shutil.which("codex"), "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
               "--sandbox", "read-only", "-C", str(work), "-m", MODEL, "-c", f'model_reasoning_effort="{EFFORT}"',
               "--output-schema", str(schema_file), "-o", str(out), "-"]
    run = subprocess.run(command, input=prompt, text=True, encoding="utf-8", errors="replace",
                         capture_output=True, timeout=1200)
    if run.returncode or not out.exists():
        raise RuntimeError(f"codex failed ({run.returncode}): {run.stderr[-1500:]}")
    return json.loads(out.read_text(encoding="utf-8"))


REVIEW = """

## Review task
Below is a draft for this persona. Act as a strict reviewer of a golden dataset: every label must be exactly right under the rules above, because models will be scored against it. Check turn by turn: replay what is on the phone at that moment, verify dates/weekdays against the clock, check ids, that calls are the minimum correct ones, that nothing expected is unsupported, that recall facts were really stated, that the category and follow-up flag are honest, and that the query could be typed by a real person and has one defensible correct behaviour. Fix every problem and return the full corrected persona (unchanged parts verbatim).
Validator errors that must be fixed: {ERRORS}

Draft:
{DRAFT}
"""


def author(index, work):
    tag = f"P{index + 1:02}"
    draft = codex(spec(index), work, tag + "-draft")
    errors = check_persona(draft)[0]
    log = [f"{tag} draft errors={errors}"]
    for attempt in range(3):
        fixed = codex(spec(index) + REVIEW.replace("{ERRORS}", "; ".join(errors) or "none")
                      .replace("{DRAFT}", json.dumps(draft, ensure_ascii=False)), work, f"{tag}-review{attempt}")
        changed = sum(a != b for a, b in zip(draft["turns"], fixed["turns"]))
        draft, errors = fixed, check_persona(fixed)[0]
        log.append(f"{tag} review {attempt + 1}: turns changed={changed} errors={errors}")
        if not errors:
            break
    (HERE / "personas" / f"{tag}.json").write_text(json.dumps(draft, indent=1, ensure_ascii=False), encoding="utf-8")
    print("\n".join(log), flush=True)


def main():
    wanted = [int(a[1:]) - 1 for a in sys.argv[1:]] or range(len(PERSONAS))
    (HERE / "personas").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        (work / "schema.json").write_text(json.dumps(schema()), encoding="utf-8")
        with ThreadPoolExecutor(5) as pool:
            failures = []
            for index, job in [(i, pool.submit(author, i, work)) for i in wanted]:
                try: job.result()
                except Exception as error: failures.append(f"P{index + 1:02}: {error}")
    print("failures:", failures or "none")


if __name__ == "__main__":
    main()
