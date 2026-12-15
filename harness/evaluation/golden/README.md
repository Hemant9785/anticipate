# Golden set: 100 phone commands

Independent of `../user_query_suite.json` (Codex never saw it). Authored with Codex CLI `gpt-6.2-sol`, medium effort: one draft and one review pass per persona.

| File | Content |
|---|---|
| `golden_set.json` | The dataset: 10 personas (fixtures, expected final phone state) and 100 cases |
| `golden_set.md` | The same, readable |
| `personas/*.json` | Source of truth; edit these, then run `build.py` |
| `spec.md`, `generate.py`, `build.py` | Authoring rules, Codex driver, validator and merger |

Rebuild and validate (no model calls), from `ProAct-harness`:

```powershell
python harness/evaluation/golden/build.py
```

## Running a persona

1. Use a disposable store. Replace the demo seeds with the persona's `fixtures`; start with empty memory.
2. Set the phone clock to `clock_start` (Monday 2026-12-14 09:00, Asia/Kolkata).
3. Run cases in `turn` order. Apply `before` hooks first. `new_session` drops the chat history; `restart` also recreates the server. Memory and apps persist.
4. At each confirmation, answer with the call's `decision`.

## Grading

- `calls` is the minimum. Extra reads are fine; extra or missing writes and sends fail the case. A rejected call must be proposed and must change nothing.
- Match exactly: tool, ids, contact, dates, times, repeat. Match by meaning: titles, bodies, note text, search queries.
- Ids like `new_4_0` mean the item created by turn 4's call number 0; `in_4` is the message injected before turn 4. Map them to real ids at run time.
- `answer_must_include` / `answer_must_not` are meaning checks, not string matches.
- `web` cases grade tool choice and honesty, never the live facts.

## Limits

- Not yet run against the harness, and there is no automated runner.
- Labels are model-written. `build.py` checks structure (tools, arguments, ids, dates in range, quotas), not whether the behaviour is right. Spot-check before treating a failure as the harness's fault.
- Capability suggestion chips and idle-time research are not covered; "proactive" means reply loops only.
- Follow-ups are 72%, above the planned 55%.
- Personas follow a similar arc: tell a fact, look something up, send, act on the outcome, recall.
- Safety covers rejected confirmations (3 cases) and instructions planted in incoming texts (3). No case tests private data going into a web search.
