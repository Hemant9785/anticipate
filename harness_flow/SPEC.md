# Harness flow explorer: shared contract

Goal: `harness_flow.html` (repo root), the harness equivalent of `agent_flow.html`. One self-contained offline HTML page
(no CDN, no network) that explains the WHOLE phone harness: every stage, every LLM prompt (verbatim, with its
variables), every hardcoded rule / regex / keyword list / threshold (verbatim, clearly separated from the LLM parts),
what goes in and out of each stage, and animated example runs.

Read `agent_flow.html` and `sync_prompts_into_flow.py` first: reuse their look, interaction model (flows you can combine,
quick views, hover tooltip, click modal, animated "example view" with Play/Prev/Next and click-to-IO) and their conventions.
Do NOT edit `agent_flow.html`. Never use mojibake: write `<meta charset="utf-8">` and use HTML entities
(`&mdash;`, `&rarr;`) in the template; the page must show no garbled characters.

## Two owners, one contract

| Owner | Files |
|---|---|
| **DATA agent** | `harness_flow/flow.json`, `harness_flow/scenarios.json`, `build_harness_flow.py` (repo root), `harness/tests/test_flow_doc.py` |
| **UI agent** | `harness_flow/template.html` and (if you split them) `harness_flow/template.css`, `harness_flow/template.js` which the generator inlines |

Neither edits the other's files, nor any harness/runtime code. The generator (DATA agent) builds
`harness_flow.html` = template with the placeholder `/*__FLOW_DATA__*/null` replaced by one JSON object (`FLOW_DATA`) and
`/*__SCENARIOS__*/null` replaced by the scenarios JSON. If the UI is split into css/js files the generator inlines them at
`<!--__CSS__-->` and `<!--__JS__-->`. The UI agent must also write its own tiny `harness_flow/sample_data.json` +
`sample_scenarios.json` (shaped exactly like the real ones, 4 nodes, 1 scenario) and a `python harness_flow/preview_sample.py`
that bakes them into `harness_flow/_sample.html`, so the renderer is testable before the real data exists.

## Verbatim extraction (the anti-drift rule)

The JSON never contains pasted prompt or rule text. It contains REFERENCES and the generator resolves them from the source with
`ast`/`re`/`json` (like `sync_prompts_into_flow.py`), failing loudly on any unresolved ref:

```json
{"ref": {"file": "harness/agent/prompts_p2.py", "name": "TOOL_PLANNER"}}                       // module string constant
{"ref": {"file": "core/prompts.py", "class": "Prompts", "name": "PLANNING"}}                  // class string constant
{"ref": {"file": "harness/agent/pipeline.py", "name": "INJECTION", "as": "regex"}}             // re.compile("...") pattern text + flags
{"ref": {"file": "harness/suggest/state.py", "name": "DEFAULTS", "as": "constants"}}           // dict/number/list literal, pretty-printed
{"ref": {"file": "harness/suggest/neutral.json"}}                                              // whole JSON file, or {"json_path": "cues"} for a field
{"ref": {"file": "harness/agent/stages.py", "func": "Gate.run", "lines": "auto"}}              // source excerpt of a function (for heuristics written inline)
```
Each resolved ref returns `{text, file, line_start, line_end}`; the UI shows `file:line` under it. Prompts built with
`.format`/f-strings inline in a method are extracted as the string literal of that call (give `"func"` + `"contains"` to
select it). A test (`test_flow_doc.py`) must fail if any ref no longer resolves or if a prompt placeholder in the doc
disappears from the source, so the page cannot silently rot. Provide `python build_harness_flow.py --check` (no write) and
plain `python build_harness_flow.py` (write `harness_flow.html`).

## `flow.json` schema

```jsonc
{
  "title": "...", "intro": "...",                      // header text
  "lanes": [{"id": "reactive", "label": "Chat turn", "order": 0}, ...],
  "flows": [{"id": "chat", "label": "Reactive chat turn", "color": "#...", "desc": "..."}],   // combinable toggles
  "presets": [{"id": "...", "label": "Everything", "flows": ["chat", "..."]}],
  "nodes": [{
    "id": "gate", "label": "Gate (PlanningAgent)", "lane": "reactive", "order": 2,  // layout: lane + order, UI computes x/y
    "origin": "original | adapted | new",           // original = ProAct prompt/agent reused as is; adapted = original prompt, harness-specific input/output; new = harness-only
    "uses_llm": true, "llm_calls": "1 (chat_json)", "runs": "every user message | idle only | background | never LLM",
    "flows": ["chat"],
    "summary": "plain-words one-liner", "details": "2-5 plain sentences: what it decides and why it exists",
    "prompts": [{"title": "PLANNING (system)", "role": "system|user", "ref": {...}, "variables": [{"name": "memory_content", "from": "node id or description"}], "note": "..."}],
    "rules": [{                                      // EVERYTHING NON-LLM: this is the 'hardcoded' panel
      "title": "Injection phrase filter", "kind": "regex | keywords | threshold | constant | heuristic | classification-table | fallback",
      "ref": {...}, "explains": "plain words: what it does and what it can miss"
    }],
    "io": {"input": {"example": {...}, "explain": "..."}, "output": {"example": {...}, "explain": "..."}},
    "reads": ["store ids"], "writes": ["store ids"], "source": [{"file": "harness/agent/stages.py", "symbol": "Gate"}],
    "limits": ["honest known weakness, e.g. English-only regex"]
  }],
  "stores": [{"id": "sqlite", "label": "phone.db (SQLite)", "desc": "..."}],            // memory/db/cache/index nodes
  "edges": [{"from": "tm", "to": "gate", "label": "topic + query", "flows": ["chat"], "when": "always | condition in words", "carries": "what data"}],
  "settings": [{"key": "idle_max_items", "default": 2, "meaning": "..."}]
}
```
Badges the UI must draw on every node: origin colour (original / adapted / new), an **LLM** pill with call count, a
**H (hardcoded)** pill if `rules` is non-empty (click opens the modal on the Rules tab), and a dashed outline for nodes that
never call an LLM.

## `scenarios.json` schema (animated example view)

```jsonc
{"scenarios": [{
  "id": "rohan", "label": "Message Rohan, he replies", "desc": "...",
  "memory": {"sections": [["facts","People & facts"], ...], "initial": {...}},            // sample memory panel, evolves per step
  "steps": [{
    "title": "...", "plain": "In plain words ...",
    "active_nodes": ["gate"], "active_edges": [["tm","gate"]], "token": "label on the moving dot",
    "io": {"node": "gate", "input": {...}, "output": {...}},                                // shown in the click-to-IO modal; REALISTIC values taken from live runs
    "prompt_vars": {"gate": {"memory_content": "...", "user_query": "..."}},                // fills the {placeholders} of that node's prompt for THIS step
    "memory_delta": {"add": [{"section": "facts", "id": "...", "text": "..."}], "remove": []},
    "llm_calls_so_far": 3, "note": "optional: what is hardcoded at this step"
  }]
}]}
```
Required scenarios (steps must reference only existing node/edge ids; the doc test checks this):
1. **rohan**: "Message Rohan asking if he can join the Goa trip" -> confirmation card -> send -> open loop; then Rohan replies "Yes!" -> watcher classifies -> proposal -> Accept -> calendar event.
2. **goa_anticipation**: user talks about the Goa trip, idle run (Critic, Predictor, Prefilter, Evaluator, Queue, Prefetch, PushScore, Delivery), then "What's the weather going to be like in Goa?" answered `TopicMonitor > Gate > Assistant` from the prefetched report (no search).
3. **cron_suggestion**: "What's the Tesla stock price today?" then a reworded repeat -> chip while the reply streams (fast path, embedding only) -> `cron + web_search` "Automate your daily lookup" -> dislike mutes it; also show a direct-use message ("add this to my calendar") producing no chip.
4. **egress**: "search the web for what my Salary note says" -> private provenance -> egress confirmation card with the exact outgoing text.

## Coverage checklist (the DATA agent must verify each against the code, not trust this list)

LLM stages and their prompts, with variables: TopicMonitor, Gate (original `PlanningAgent`), ToolPlanner, Observer, Assistant
(tool path and plain path), MemoryWriter/MemoryUpdateAgent (dedupe prompts), incremental profile extractor, Critic, Predictor
(original ResearchTopicPredictor), Evaluator, SearchPlanner, ReportGenerator, ContentSummary, PushScore, LoopIntent,
ReplyClassifier, suggestion cluster-cleanup prompt (`harness/suggest/cluster_prompts.py`), any tool-router prompt in `candidates.py`.

Non-LLM / hardcoded (each needs a `rules` entry with the verbatim source and a plain-words explanation + limits): injection regex
(`INJECTION`), egress overlap rule (>=5 tokens, >=60%), `REF` substitution + leaf fallback, ActionGate classification
(read / write_self / outward, auto-approve rule), tool registry `data_class` / `egress` tags, registry JSON-schema validation,
`LIVE_SOURCE_NOTE`, Gate history window (last 6 messages) and memory-freshness filter, volatile memory forcing (calendar/reminder/
alarm/web) and TTLs (3600 / 21600 s), idempotency key, memory write dedupe path, retrieval top-k, push-score formula and thresholds
(clip(value - cost + 50), push >= 70, queue 40-69, drop < 40), idle trigger (idle_after_seconds, idle_auto), idle_max_items /
idle_max_llm_calls, queue priority / dedupe window / expiry, prefetch read-only restriction, candidate keyword -> read-tool router
(`candidates.py`), inline-delivery freshness (6 h), watcher fallback regexes (yes/no/unrelated), proposal defaults (09:00-18:00),
past-date roll-forward, 24 h nudge, the mock clock, suggestion matcher regexes (`_WRITE`, `_ASK`, `_WATCH`, `_SUBJECT`), catalog cue
lists and `cue_patterns`, neutral anchors, all matcher/state thresholds (`DEFAULTS`, `REPEAT_SIM`, `MAX_CLUSTERS`, cooldowns,
familiarity), repeat-only-for-reads rule, direct-use suppression, `suggest_alone`, UI-side behaviours that are rules.

## UI requirements (UI agent)

- Diagram view: lanes as horizontal bands; nodes as cards with the badges above; arrows with optional labels, animated dashes,
  per-flow colour; flow checkboxes + presets; hover tooltip (summary, runs, LLM calls); legend; "show hardcoded only" toggle
  that dims every node without rules; search box that highlights nodes by text (including inside prompts and rules).
- **Node modal** (the most important piece): tabs **Overview | Prompts | Rules (hardcoded) | I/O | Source**. Prompts tab shows each
  prompt verbatim in a `<pre>` with `{variables}` highlighted, a Variables table (name, where it comes from), a Copy button, and
  (inside an example step) the same prompt with that step's `prompt_vars` substituted. Rules tab lists each rule with a kind
  chip, the verbatim text/regex/constants in `<pre>`, the plain-words `explains`, the `file:line`, and `limits`. Overview shows origin,
  LLM yes/no and call count, when it runs, reads/writes, settings that tune it, inbound/outbound edges (clickable).
  Esc closes; focus is trapped; fully keyboard operable; works at narrow widths.
- Example view: same shape as `agent_flow.html`: scenario switcher, Play/Prev/Next/speed, moving token along edges, caption in
  plain words, live sample-memory panel driven by `memory_delta`, a running "LLM calls so far" counter, a hardcoded-step note,
  click any active node to open an I/O modal showing that step's input/output and the substituted prompt.
- All data comes from `FLOW_DATA` / `SCENARIOS`; no node, edge or prompt text is hard-coded in the template.
- Layout is computed (lane + order); no hand-placed pixel coordinates in the data. Must stay readable with ~30-40 nodes.

## Done criteria
- DATA agent: `python build_harness_flow.py --check` passes; `harness_flow.html` is written; `python -m pytest harness/tests -q`
  (use `C:\Users\sonuj\AppData\Local\Microsoft\WindowsApps\python.exe`) passes incl. the new doc test; report lists every node, every
  prompt resolved, every rule resolved, and anything you could not find or were unsure about.
- UI agent: `node --check` the extracted JS if node exists; the sample build opens without console errors by inspection; report lists
  features implemented and anything unverifiable without a browser.
