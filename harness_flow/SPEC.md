# Harness flow explorer

`harness_flow.html` is a self-contained, offline explanation of the current phone harness. Open it locally; no server, CDN, model call or network connection is needed. Start with **Flows**, choose one flow, and read the numbered steps top to bottom. Each collapsed step explains its part in the process. Expand a step only when you want its inputs, prompts, rules or source locations.

## Views and navigation

**Flows** is the default. The persistent flow picker selects exactly one journey, with a short description of each choice. At narrow widths it becomes a horizontal list above the reading column. The seven journeys cover chat, tools and privacy, memory, idle preparation, reply follow-ups, capability suggestions, and settings/Fresh start.

A journey is a vertical timeline with simple connectors. Decisions appear as indented, labelled branches; they can contain short nested steps or link to another journey. Branch labels remain visible while technical details are collapsed. Model-use, hardcoded-rule counts and store read/write counts are derived from the referenced node, never copied into journey data.

Each step is a native `details` element with a keyboard-operable `summary`. Expanding it reveals separately collapsed sections:

- What goes in / comes out: explanation and examples from the node.
- Prompt sent to the model: verbatim source, highlighted variables, provenance table and Copy button. Absent on nodes without prompts.
- Hardcoded rules: individually expandable rules, plain explanation and known limits, then a further disclosure for verbatim code. Absent when there are no rules.
- Where in the code: implementation and extracted prompt/rule locations.

**Expand all steps** opens the narrative steps, leaving technical sections collapsed. **Collapse all** closes steps and technical sections. URL hashes use `#flow=chat` or `#flow=tools&step=5.2.1`. Step paths are one-based indexes: top-level step, branch, nested step, repeating as needed. Reloading a step link selects its journey, opens the step and any ancestors, focuses its summary and scrolls it into view. Changing ordering changes these positional step URLs.

Search lists matching steps across every journey, including their referenced node prompts and rules. A result selects its journey and expands its step. All data is inserted with text nodes, `textContent`, or validated attributes. Embedded JSON escapes HTML delimiters and script-sensitive Unicode separators.

**Full map (advanced)** preserves the complete lane diagram, combinable map layers, presets, store links, filters, settings inventory and node dialogs. Opening a node still exposes Overview, Prompts, Rules, I/O and Source. The secondary **Map example** control preserves animated scenario playback and sample memory. The diagram is never the initial reading surface.

## Journey schema

`flow.json` retains `nodes`, `stores`, `lanes`, `flows`, `edges`, `presets`, `settings` and other existing metadata. `flows` describes advanced map layers. `journeys` describes the default reading view; its IDs need not match map layer IDs.

```json
{
  "journeys": [{
    "id": "chat",
    "title": "A chat message",
    "description": "Follow a message from typing to the assistant’s reply.",
    "scenarios": ["egress"],
    "steps": [{
      "node": "gate",
      "title": "Decide whether memory is enough",
      "what": "A model checks whether the saved information can answer your question.",
      "decision": [{
        "label": "Memory is enough: answer now",
        "steps": [{
          "node": "assistant",
          "title": "Answer from memory",
          "what": "The assistant uses the saved context to write a reply."
        }]
      }, {
        "label": "More information may be needed: plan tools",
        "journey": "tools"
      }]
    }]
  }]
}
```

| Field | Contract | Ownership |
|---|---|---|
| `id` | Unique journey identifier | Journey |
| `title`, `description` | Nonempty plain English | Journey |
| `steps` | Ordered list, 1–12 top-level steps; aim for 5–10 | Journey |
| `scenarios` | Optional list of existing scenario IDs | Journey |
| `step.node` | Existing node ID, including on every nested step | Step |
| `step.title`, `step.what` | Nonempty title and one or two plain sentences | Step |
| `step.decision` | Optional ordered branches | Step |
| `branch.label` | Nonempty outcome or condition | Branch |
| `branch.steps` / `branch.journey` | Exactly one: nested steps or existing journey ID | Branch |

Do not duplicate prompts, rules, I/O, source or store lists on steps. Every node containing a model prompt must appear in at least one journey, including nested steps. Reusing a node in several journeys is allowed.

## Source-backed node content

Nodes retain `id`, `label`, `lane`, `order`, `origin`, `uses_llm`, `llm_calls`, `runs`, `flows`, `summary`, `details`, `prompts`, `rules`, `io`, `reads`, `writes`, `source` and `limits`.

Prompts and rules contain references rather than pasted source. The builder resolves them without executing source code, using AST parsing, JSON and anchored excerpts. Every resolution includes `text`, `file`, `line_start` and `line_end`. Unresolved or ambiguous references fail the build.

```json
{"ref": {"file": "harness/agent/prompts_p2.py", "name": "TOOL_PLANNER"}}
```

```json
{"ref": {"file": "core/prompts.py", "class": "Prompts", "name": "PLANNING"}}
```

```json
{"ref": {"file": "harness/agent/pipeline.py", "name": "INJECTION", "as": "regex"}}
```

```json
{"ref": {"file": "harness/suggest/service.py", "name": "DEFAULTS", "as": "constants"}}
```

```json
{"ref": {"file": "harness/suggest/topics.py", "func": "TopicCounter.observe"}}
```

Other supported selectors include JSON `json_path`, string `contains`, assignment names, source expressions, message roles, and unique start/end anchors. Prompt variables declare `name` and `from`; JSON payload inputs use `binding: "json-input"`. The builder compares template placeholders to declarations and checks settings defaults against source. Rules provide `title`, `kind`, `ref`, `explains` and nonempty `limits`.

Node I/O sides contain `explain` and `example`. Store IDs referenced by `reads` and `writes` must exist. Advanced map edges reference existing nodes/stores and map layers.

## Current planner contract

ToolPlanner lists every step the request needs, once: `{"steps":[{"app","action","request"}],"replan":false}`.
An empty list means nothing to do. App descriptions and supported actions come from the registry; the
planner receives no tool schemas. Code runs the steps in order, merges two entries for the same change,
runs identical reads once, and records each step that never ran as not attempted. A planner error,
rejection, failure, clarification question or unsupported action stops the queue. The planner is called
again only when it set `replan`, meaning a read decides what follows; it then sees readable done-so-far
entries with bounded result JSON marked as untrusted data. At most three planner calls and six steps.

AppPlanner receives readable sections: Your request, Done so far, Now (app label, action and request),
Tools you can use (schemas JSON), shared compact memory and current time. Done so far
includes this request's earlier lookups as well as completed requests. Each request's result JSON is
capped at 2000 characters with `debug.truncate` and remains untrusted. It emits literal `calls` and an
optional `question`. For changing requests, a round containing reads runs only those reads and replans
the change with their results. Each request has at most three rounds and eight executed calls.
Unsupported actions make no specialist model call.

Gate, Assistant, ToolPlanner and AppPlanner share one compact memory text. After TopicMonitor
chooses the current topic, retrieval includes its summary and last exchange. Returning topics use
their own exchange; a same topic with no saved turns uses the latest chat exchange; after a switch, the previous topic's exchange is left out. Older turns
are represented only by summaries. TopicMonitor retains its own history input. The assistant reply
is shortened at a sentence boundary when available. No separate recent-history or last-reply block
is sent to the downstream stages.

Facts and profile entries merge under About the user without metadata or repeated entries. Saved
research always uses embedding relevance, even for small stores, with cached vectors collapsing
near-duplicates. Other topics contribute only relevant summaries, capped at two; research is capped
at three. All limits live in memory/context.py. Failed embeddings use stable identity order with small
caps. Omitted IDs/topics and counts appear in debug notes. Optional records fit the context budget;
the current last user message remains verbatim even when it exceeds that budget.

Scope, registry schemas, returned IDs, injection checks and existing egress/approval checks remain
before execution, including edited approval arguments. The Assistant receives failure and unfinished
work rows even if no tool ran, alongside the changes actually made. Observer runs once after the steps
only when result rows exist; an empty plan calls no tools and skips Observer. When no write or send
succeeded, ReplyCheck reads the tool-path reply; a reply claiming a change is rewritten once, then
replaced with a fixed sentence.

Gate prefixes dated memory items and each fact with the saved time in the phone timezone, using
updated_at, created_at or a saved metadata timestamp. Undated text has no invented date. The shared text ends with one-line staleness and live-app reminders.
TopicMonitor sees the default General topic as None yet, while follow-ups about the last answer stay
on the current topic.

## Current capability suggestion contract

Audit against current source and `harness/suggest/REDESIGN.md`; code is authoritative where details differ.

1. TopicMonitor runs during user chat; its result starts the independent suggestion task before Gate. New topics start at count zero. Same-topic consecutive messages do not count. Returning topic names resolve to the stored name with greatest cosine similarity, without a similarity threshold.
2. Enabled suggestions tick message-based cooldowns and count returns. At `suggest_topic_returns` (default 2), reset the topic count **before** retrieval and judging.
3. Embed the current query plus topic name. Retrieve `suggest_top_k` cards (default 4), plus all `always_include` cards. Index cache identity includes the catalog content hash and embedding model.
4. One judge call receives topic, return count, earlier user messages from the topic, query, profile, phone time, retrieved cards and declined combinations. Code validates JSON structure, strict booleans, strings/lengths, and retrieved capability IDs. Invalid verdicts produce no chip and a log entry.
5. A sorted unique capability-combination key is checked for mute and cooldown after a positive valid verdict. An SSE event delivers the chip while chat works. Unfinished suggestion work is cancelled at turn completion; a shown chip is withdrawn if successful chat tools overlap its capabilities.
6. Like and Accept halve remaining cooldown; dislike mutes the combination. Settings offers undo, preserving other cooldown state. Closing a chip is local dismissal.
7. Accept assembles each selected `[Skill: <name>]` instruction block and `Task: <agent_prompt>`, then shows editable text. All selected skills available: Send to assistant enters normal chat and its existing approvals/privacy checks. Any planned skill: Copy only with a not-set-up note. Acceptance alone executes no tool. Fresh start clears suggestion state and topic counts.

The catalog currently has eleven skills: five available and six planned. Scheduled tasks is planned and always included. No separate execution path is introduced by this explorer or the suggestion service.

## Example data

`scenarios.json` contains `scenarios`, each with `id`, `label`, `desc`, `evidence`, sample `memory` and ordered `steps`. Each step retains `title`, `plain`, `active_nodes`, `active_edges`, `io: {node,input,output}`, `prompt_vars`, `memory_delta`, `llm_calls_so_far` and optional notes. Existing examples are `rohan`, `goa_anticipation`, `topic_suggestion` and `egress`.

These examples are **offline reconstructions based on repository tests**, not captured live model runs. The UI must say so. Matching journeys offer **Walk through an example**; journeys with no scenario omit the control. Prev/Next moves through the scenario samples whose I/O node appears in the journey, highlights and opens the corresponding step, shows the sample input/output inline and scrolls to it. Repeated visits to a node map to its first journey occurrence. Missing samples are not invented. The advanced map keeps all original playback steps and prompt substitutions.

## Build and validation

All explorer files are owned together: `harness_flow/*`, `build_harness_flow.py`, generated `harness_flow.html`, and `harness/tests/test_flow_doc.py`. Runtime code, `harness/ui` and other tests are outside this work’s scope.

The builder inlines CSS/JS at `<!--__CSS__-->` / `<!--__JS__-->` and replaces `/*__FLOW_DATA__*/null` / `/*__SCENARIOS__*/null` with safely escaped data. The four-node fixture uses the same UI and journeys schema; `preview_sample.py` builds it locally.

Run from the repository root in PowerShell:

```powershell
$py = 'C:\Users\sonuj\AppData\Local\Microsoft\WindowsApps\python.exe'
& $py build_harness_flow.py --check
& $py build_harness_flow.py
node --check harness_flow/template.js
& $py -m pytest harness/tests -q
```

`--check` resolves, validates and renders in memory without writing. Tests verify source lines, variable provenance, scenario shapes, existing journey and branch references, nonempty titles, the twelve-step maximum, prompt-node coverage, retired-design terminology, escaping and UTF-8 integrity. Invalid journey contracts must fail build validation.

For browser QA, open the generated file at 400px and 1600px widths. Check the initial single flow, picker, hash reload and nested-step links, keyboard disclosures, Expand/Collapse, cross-flow search, example Prev/Next, offline Copy, and advanced-map node dialogs. Static/build checks cannot establish visual fit, focus behavior, clipboard permissions or interaction success in a real browser; report any unverified items honestly.
