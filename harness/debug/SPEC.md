# Debug view: see every prompt, input, output and who consumed it

Goal: for any run, the user can follow the real end-to-end flow. Everything shown is recorded at run time; nothing about a
run is hand-written. Build phase 1 (see everything) and phase 2 (follow the data).

## Hard rules
- **No behaviour change.** No new model calls. Prompts, options, ordering and results are byte-identical with recording on or off.
- **Recording must never break the app:** any recorder error is swallowed and logged once; no exception reaches the pipeline.
- **Untrusted text:** prompts and outputs contain web and message content. The UI renders all recorded values as text
  (`textContent` / escaped), never as HTML or markdown, and never makes recorded URLs clickable.
- Local only. Data lives under `harness/data/debug/` (already ignored by git; verify). Clearing app/all data clears it too.
- Follow the existing code style and keep it small. Standard library plus what the project already uses.

## Recording (`harness/debug/recorder.py`)
- SQLite store, bounded: keep the latest 200 runs, cap any single text field at 200 KB (mark it when capped).
- Setting `debug_trace` (boolean, default true) through the existing settings validation and Settings UI. Off = nothing written.
- Current run and current step travel in `contextvars`. Check every thread / executor hop actually carries them
  (`asyncio.to_thread` does, `run_in_executor` and bare threads do not). Concurrent runs must never mix.
- **Run** kinds: chat turn (including memory write and the suggester that follows it), idle research, incoming contact
  message, proposal accept / send-confirmed, suggestion accept. Run has id, kind, title (the trigger), status, times.
- **Step**: every existing `trace_stage` stage, each tool execution, confirmation card (decision and wait), memory
  retrieval, memory/profile/fact writes (what was stored where, or why rejected), suggester retrieval and judge, and
  code branch decisions (e.g. "must_execute=true, took tool path", "topic count 2 reached", "dropped stale suggestion").
- **Model call**, captured at the one client chokepoint (`OllamaLLM`): model, options, exact messages in order, raw
  reply (and `thinking` if returned), parsed JSON, JSON retry as its own call, error, duration, time waiting for the
  model lock. Original ProAct agents reaching the model through `_MemoryLLM` must be covered. A call made outside any
  step still gets recorded under an "unattributed" step so gaps are visible.
- **Embedding calls** (memory and suggester): model, number of texts, short previews, duration, error. No vectors.

## Lineage (phase 2)
- Declared at the call sites, one short line each: `handoff(source, field, target, value)`. Source and target are a step,
  a code decision, a store (profile, facts, knowledge, phone app, session) or the user's screen.
- Recorder marks a step-to-prompt handoff **verified** when the passed value is really found in the target's recorded
  prompt (compare the same serialization), else **declared**. The UI shows which.
- **Truncation:** every place that slices text before it enters a prompt goes through one helper that returns exactly the
  same slice and records label, original length and sent length. Find them all (e.g. `[:4500]`, `[-1500:]`, `[:6000]`).
- For each output field of a step with no declared consumer, show "no consumer".

## API
`GET /api/debug/runs` (newest first, light), `GET /api/debug/runs/{id}` (full), `DELETE /api/debug/runs`.

## UI: `/debug` page (`harness/ui/debug.html`, `debug.js`, `debug.css`), linked from the main UI
- Left: run list with kind, trigger text, time, duration, status; updates while a run is active (polling is fine).
- Middle: the run's flow, top to bottom, in execution order, each step showing its name, one-line result, model call
  count, duration, and labelled arrows saying which field went to whom. Branches taken are visible.
- Right (click a step): **Prompt** (every message, system and user separated, with passed-in values highlighted and cut
  text flagged), **Output** (raw, parsed, retries, thinking), **Came from**, **Used by** (clickable, jumps to that step),
  **Timing**. Copy button for prompt and output.
- The chat reply's existing "Agent trace" gets a link to that run in the debug page.
- Plain vanilla JS matching the existing UI's look; readable in a narrow window; works with keyboard.

## Tests
- Recorder on vs off: identical prompts and answers for a fake-LLM chat turn with tools.
- A fake-LLM chat turn: every model call attributed to a step; each handoff target exists; verified handoffs are really
  present; truncation recorded with right lengths.
- Concurrent runs do not mix. Recorder failure does not affect the turn. Retention and clearing. API shapes.
- UI: a recorded value containing HTML is shown as text (node test like the existing UI tests).
- Full suite passes; rebuild the flow explorer if referenced source moved.
