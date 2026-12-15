# ProAct phone assistant harness (Phase 2)

The harness reuses the repository's Chroma, SQLite knowledge index, profile/fact stores and `MemoryUpdateAgent`. Mock phone app data is stored separately in `harness/data/phone.db`; endpoint/model preferences are in `harness/data/settings.json`.

## Run

From the repository root, install the harness dependencies and prepare the local models:

```powershell
python -m pip install -r harness/requirements-harness.txt
ollama pull gemma4:e4b
ollama pull nomic-embed-text
python -m harness
```

Open http://127.0.0.1:8800. Ollama endpoint/model settings can be changed live in Settings. Search uses DuckDuckGo and needs network access. Without Ollama the UI and mock apps remain available; chat reports the connection/model issue.

Run local tests with `python -m pytest harness/tests -q`. An optional short live check is `python harness/scripts/smoke_ollama.py`.

The vector store has one minimal optional embedding-function hook so the existing collections can use Ollama `/api/embed`. If the embedding model is not installed or unreachable, Chroma falls back to its default embedding function. Install dependencies from the repository root because the harness imports the existing ProAct packages.

## Capability suggestions

A suggest-only sidecar stores new topics at count 0 and counts every later message on that topic, including consecutive same-topic messages and existing topics named as new. Returning names resolve by embedding similarity. Same-topic counting uses the topic captured before this turn saves its conversation. At `suggest_topic_followups` (default 2), the count resets to 0: three consecutive messages trigger the first judge. Retrieval unions `suggest_top_k` capabilities (default 4), `always_include` cards and every capability declaring a tool used this turn. The main assistant never receives the catalog.

The normal harness replies first. The UI displays `final` and enables input immediately; the server saves the session and releases the chat coordinator before judging. Embedding and judge work runs in threads. The optional `suggestion` event follows on the same stream, then `done`. A newer message drops pending old suggestions and prevents queued judge calls from starting; old stream cleanup cannot change a newer turn's input state. Judge failures leave the reply and session saving unaffected.

The catalog index caches at `harness/data/suggest_index.json`, keyed by catalog hash and embedding model. The judge receives earlier topic user messages, profile, current query, completed assistant reply (capped by `suggest_reply_max_chars`, default 4000), tools used this turn, phone time, retrieved cards and declined combinations. Several questions about one subject establish a need even if they differ. The judge offers help beyond the completed reply and tools, building on their work. It produces the chip's offer, "Because" reason and a standalone factual task. There are no text cues or scenario-specific matching rules.

Accept previews assembled skill instructions and task text. Available capabilities can be sent as an ordinary chat message through the existing Gate, ToolPlanner, ActionGate and egress checks. Planned capabilities offer Copy with a note that they are not set up. Accept records a like; nothing executes in the accept route.

Likes shorten cooldowns; dislikes mute the exact capability combination until Settings un-mutes it. The judge sees tools already used, so no withdrawal event is needed. Fresh start, agent-state clearing, phone-data clearing and `/api/reset` clear all suggestion state. `suggest_enabled` defaults to true. Numeric limits, cooldown and text caps are settings available through `/api/settings`.

- `POST /api/suggestions/{id}/accept` accepts optional `{"suggestion":{...}}`, returning `ok`, `message`, `executable`, capability metadata and `note`.
- `POST /api/suggestions/{id}/feedback` takes `{"value":"like"|"dislike","suggestion":{...}}` and returns `{"ok":true}`.
- `GET /api/suggestions/muted` returns `{"ok":true,"items":[...]}`.
- `DELETE /api/suggestions/muted/{key}` un-mutes a URL-encoded sorted combination key.
- `GET /api/suggestions/log` returns recent suggestions and feedback.

Add capabilities using the declarative schema and interfaces in `harness/suggest/REDESIGN.md`. Run `python harness/scripts/smoke_judge.py` manually for live generic probes; pytest uses fakes and needs no Ollama. Judge quality needs live evaluation; structural validation cannot establish the usefulness of a suggestion.

## Phase 2: idle prediction and follow-up loops

The idle pipeline resumes persisted work first. When capacity remains, Memory Critic and Topic Predictor produce candidates, the rule prefilter validates them, and the evaluator scores and enqueues them. A separate drain claims the highest-score pending item (oldest first for ties), runs read-only prefetch/report generation, scores delivery, and records push/queue/drop. Reports, turns, queue entries, and deliveries are persisted in `harness/data/phone.db`.

Queue rows migrate in place from the original JSON-only table. Lifecycle columns are `status`, `score`, `attempts`, `created_at`, and `finished_at`; statuses are `pending -> running -> done|failed|dropped`. Startup returns crashed `running` entries to `pending`. A cancellation or chat preemption also returns unfinished work to `pending`; saved prefetch reports and push scores are reused on resume. Candidates matching a normalized pending/done topic within six mock-hours are not enqueued again. Pending work older than 24 mock-hours is dropped. Failed work remains visible rather than being retried indefinitely.

Idle shares the process-wide model lock with chat. Cancellation is checked before and after every stage and LLM call, between search queries, and before report storage and delivery. `/api/idle/state.running` becomes false immediately on a cancel request; the active call may finish, then execution yields at the next boundary. An internal active-run guard prevents a second drain from starting while that call unwinds. `idle_max_items` limits processed queue entries per cycle; `idle_max_llm_calls` caps actual model requests, including JSON-repair retries and nested memory-update calls. A budget pause preserves unfinished work. Idle execution rejects every tool unless its registry kind is `read`. Search prefetch retains the original SearchPlanner and ReportGenerator; reports use six-hour volatile memory through MemoryUpdateAgent and retain private/public source labels.

Open loops are created after a confirmed messages_send. Incoming messages classify against matching open loops and stage proposed artifacts in SQLite with stable `staged_` identifiers. Proposed calendar, note, reminder, and message actions stay staged until the user accepts; sending a draft requires an additional explicit outward confirmation. Mock-clock advancement triggers one gentle message draft after the configured reply window.

## Original ProAct components and harness additions

Retrieval starts with the original `MemorySystem.format_context_for_query(query)`, preserving related conversations, preferences, user facts, and temporal sections. The harness then adds ranked top-k facts, profile text, and fresh volatile hits. Both original formatted knowledge and harness raw hits use `MemorySystem.search_active_knowledge`, which checks the SQLite ACTIVE status and excludes expired, staged, pointer, and procedure records. The harness supplies the mock clock for these checks.

The chat gate instantiates the original `PlanningAgent` and uses `Prompts.PLANNING` with that retrieved context. The harness adds the live-source note at runtime, filters expired volatile records and staged/pointer/procedure records before that call, and maps `memory_sufficient` to the harness `answerable` field. A sufficient verdict uses the original assistant prompt. An insufficient verdict supplies the original planning agent's search queries and reason as hints to the harness `ToolPlanner`; the registry, confirmation gate, and executor are harness additions.

Knowledge writes from chat observation and idle reports use the original `MemoryUpdateAgent` hash, vector-distance, and LLM skip/replace/merge path. The harness adds `tier`, `expires_at`, `app`, `source_id`, and an idempotency key to knowledge metadata. Volatile observations with the same source key refresh in place. Fact writes merge token-subset entity variants such as `Goa` and `Goa trip`. Volatile records are filtered at retrieval and swept at idle-cycle start and after mock-clock changes. Observer output only supports durable and volatile tiers; staged proposals remain a separate SQLite workflow.

Idle predictions and critique reuse the original `ResearchTopicPredictor` and `MemoryCriticAgent`, with persisted recent turns, recent topics, report topics, and profile text. Search prefetch uses the original `SearchPlannerAgent` and `ReportGeneratorAgent`; direct app lookups retain the harness content summary path. The top-level fact ranking and general multi-tool planner are harness additions. Predictor still calls the original `RESEARCH_TOPIC_PREDICTION` prompt and reads only its `topic`, `type`, `reason`, `confidence`, and `trigger` fields. A deterministic router maps phone-data topics to registry read lookups (calendar, messages/contact history, notes, alarms, reminders), and other topics to `web_search`. Ambiguous phone lookups and invalid candidates are dropped with traced reasons; unsolicited model `kind`, `tool`, and `args` fields do not control execution. The candidate contract is documented in `harness/agent/candidates.py`.

### Egress and prompt boundaries

Registry tools declare `data_class` and `egress`. Phone-app results are private and web results are public. App tools have local egress except `messages_send` (outward); `web_search` queries have external egress. Every executed result carries its label and `private` flag. A private reference substituted into an external/outward step forces an ActionGate confirmation with `kind: "egress"`, the exact outbound arguments/text, source step(s), and reason. The user can approve, edit arguments, or reject; rejection stops the remaining plan, and edited arguments execute exactly as approved. Private input taint propagates to downstream results and observed memory. Outward messages always retain confirmation and the existing untrusted-instruction block.

Literal queries of at least five tokens with >=60% overlap against private output text also require confirmation. This conservative token heuristic catches copied text; it does not detect every paraphrase. Idle cannot request confirmation: private-sourced candidates are dropped with traced reasons, using the same overlap test against private/notes-tagged memory facts and knowledge. The executor repeats the check on every SearchPlanner query immediately before calling the web tool.

Harness-owned ToolPlanner, AppPlanner, Observer, ReplyCheck, ReplyClassifier, and LoopIntent prompts keep instructions and explicit JSON contracts in `harness/agent/prompts_p2.py` as system messages; runtime data is supplied separately as user JSON. Original prompt constants remain unchanged. Ollama honors per-call `temperature` and `max_tokens` as `options.temperature` and `options.num_predict`, including retries, and otherwise uses global settings.

### Phase 2 controls and endpoints

Settings add idle_auto (on by default), idle_after_seconds (20), push_threshold (70), queue_threshold (40), evaluator_threshold (40), `idle_max_items` (2), and `idle_max_llm_calls` (12). The latter two are positive integer settings exposed in the API settings payload; the existing UI ignores them. The Idle-time tab edits the other idle settings and displays traces, queue entries, reports, and delivery decisions. Open loops and Proposed tabs support closing/deleting loops and accepting/editing/dismissing staged artifacts; the notification tray and chat bubbles surface pushes and reply outcomes.

- GET /api/idle/state, POST /api/idle/run, POST /api/idle/cancel
- GET /api/notifications?since_id=...
- GET /api/open-loops, POST /api/open-loops/:id/close, DELETE /api/open-loops/:id
- GET /api/proposed, POST /api/proposed/:id/accept|edit|dismiss, POST /api/proposed/:id/send-confirmed

Run python harness/scripts/smoke_phase2.py to exercise the Rohan invite/reply story against the configured real Ollama model. The script is intentionally not run as part of the local checks because it performs long model generations. Run python -m pytest harness/tests -q after installing pytest and the harness dependencies.

