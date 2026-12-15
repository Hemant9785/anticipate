# Running the golden set against the harness

From `ProAct-harness`, with Ollama running and the Codex CLI signed in:

```powershell
python harness/evaluation/run_golden.py P01
```

`all` runs every persona. Each persona gets its own server and data folder (`PROACT_DATA_DIR`), so your own data is
untouched. Capability suggestions and idle work are off. Unexpected writes are rejected.

Output, in `harness/evaluation/runs/<time>/` (ignored by git):

- `report.md`: verdict per case, failing stage and cause, evidence, suggested change
- `results.json`: the same, for comparing runs
- `P01/G001.json`: reply, tool calls, confirmations, phone before and after, memory
- `P01/traces/G001.json`: every stage with its exact prompts and raw model output
- `P01/server.log`, `P01/data/`

Judge again without running the harness (verdicts overwrite the old report):

```powershell
python harness/evaluation/judge_golden.py harness/evaluation/runs/<time>
```

Verdicts: code checks compare tools and exact values; `gpt-6-luna` (low) judges meaning; `gpt-6-luna` (medium)
diagnoses failures. Change with `--judge-effort` and `--diagnose-effort`. Borderline verdicts and root causes can
differ between judgings, so read the evidence before editing a prompt.
