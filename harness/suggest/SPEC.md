# Capability Suggestion flow: shared contract

A **suggest-only side-car** for the phone harness. While the normal pipeline answers a chat message, a parallel
`Suggester` decides which *capability* would help the user and shows a chip in the bottom-left corner.
It NEVER executes anything, never calls a phone tool, never asks for approval, never blocks the reply.

## Design principles (follow the existing harness)
- Same style as `harness/agent/*`: small modules, plain functions/classes, dict payloads, SQLite via `PhoneStore._conn()`
  (tables are `(id TEXT PRIMARY KEY, data TEXT)` JSON rows, see `harness/agent/loops.py` `rows`/`put`), the mock clock
  `harness.clock.phone_clock` for ALL timestamps, prompts as plain `.format` strings with doubled braces and a
  system + user message split (see `harness/agent/prompts_p2.py`), strict JSON contracts, tests with fakes.
- Never edit `core/prompts.py`. Never edit files you do not own (see ownership below).
- One GPU: the fast path uses ONLY the embedding model (`nomic-embed-text` through the Ollama `/api/embed` call that
  `harness/agent/pipeline.py` already wraps in `OllamaEmbed`). LLM calls are background-only and go through
  `harness.agent.llm.llm_coordinator` idle lane so chat always has priority.
- Python to run tests: `C:\Users\sonuj\AppData\Local\Microsoft\WindowsApps\python.exe -m pytest harness/tests -q`
  (the `python` on PATH is MSYS and has no pytest). Run `python -c "import ast..."` syntax checks after writing literals
  containing backslashes. Do not start the server. Do not call a real Ollama generation in tests.
- Files are UTF-8. No emoji in Python source except where the UI needs them (use `\u{...}` / HTML entities).

## Vocabulary
- **Capability**: one catalog entry. `kind` is `tool` (a real phone tool group: notes, calendar, messages, alarm,
  reminders) or `suggest_only` (collage, photo_organizer, health_analyzer, cron, email_trigger, message_trigger).
- **Combination key**: capability ids, sorted, joined with `+`, e.g. `calendar+cron`. Mutes/likes/cooldowns are per key.
- **Suggestion** (the payload everywhere):
  ```json
  {"id": "<uuid hex>", "key": "calendar+cron", "capabilities": ["calendar", "cron"],
   "title": "Daily schedule briefing", "reason": "You asked this twice. A daily Cron could do it.",
   "confidence": 0.0, "source": "match" | "repeat", "turn_id": "<uuid hex>", "created_at": "<phone clock iso>"}
  ```
- **Repeat rule**: a message is embedded once; it joins the nearest intent cluster (cosine >= 0.80) or starts a new one
  (max 20 clusters; evict lowest count, ties oldest). When a cluster count reaches **2** (fires on the 2nd ask, short
  spans count too) AND the cluster is a read/check type AND its matched capability is a read-type capability, emit a
  `repeat` suggestion for `cron + <matched capability>` and reset that cluster's count to 0. Repeats lead ONLY to Cron.
  Repeated writes (add event x3) are not a schedule: not read-type means no fire.
- **Direct use**: an explicit action on a supported capability ("add this to Calendar") suppresses that capability.
- **Familiarity**: 0..1 from recent usage of a supported capability (executor tool calls). Final score =
  `relevance * (1 - familiarity)`. A heavy Calendar user never gets "try Calendar".
- **Mute (dislike)**: per combination key, permanent until the user un-mutes it in Settings. Like: logged and shortens
  that key's cooldown. Dislike also calls an injectable `on_dislike(key, title)` callback (service wires it to memory).
- **Fresh start** clears everything the suggest package stores.

## Package layout and OWNERSHIP (one agent per row; never touch another row's files)

| Owner | Files |
|---|---|
| **A: catalog + embed + matcher** | `harness/suggest/__init__.py`, `catalog.py`, `catalog/*.json`, `embed.py`, `matcher.py`, `harness/tests/test_suggest_matcher.py` |
| **B: state (clusters, feedback, usage, cleanup)** | `harness/suggest/state.py`, `cluster_prompts.py`, `harness/tests/test_suggest_state.py`, and the ONLY allowed edit outside the package: add the new table names to `AGENT_STATE_TABLES` in `harness/agent/maintenance.py` plus a test in `harness/tests/test_maintenance.py` |
| **C: UI** | `harness/ui/index.html`, `app.js`, `style.css` (only the chip, SSE handling and Settings "Muted suggestions" list) |
| **D (later, not now): service + server wiring** | `harness/suggest/service.py`, `harness/server.py`, `harness/agent/pipeline.py` hook, integration tests, README |

A and B must not import each other. They meet only through the interfaces below; D wires them.

## Interfaces

### A: `harness/suggest/embed.py`
`make_embed_fn(get_settings) -> Callable[[list[str], str], list[list[float]]]`
- signature `embed(texts, kind)` where `kind` is `"query"` or `"document"`; prefix texts with `search_query: ` /
  `search_document: ` (nomic convention), call `{endpoint}/api/embed` with `embedding_model` from settings (default
  `nomic-embed-text`), return one vector per text, raise on failure (callers catch). Pure `httpx`, no chroma needed.
- also export `cosine(a, b) -> float` (plain python or numpy, both vectors already given).

### A: `harness/suggest/catalog.py` and `catalog/*.json`
One JSON file per capability (add a capability = add a file, no code). Required fields:
`id, name, kind ("tool"|"suggest_only"), role ("primary"|"connector"), description, examples (5-10 sentences),
cues (list of lowercase phrases), read_type (bool: asks of this capability are checks/reads), cooldown_messages (int),
tool_prefixes (list of registry tool-name prefixes for kind tool, e.g. ["calendar_"]), title_template, reason_template`.
`cron`, `email_trigger`, `message_trigger` have `role: "connector"` (they combine with a primary capability).
Ship these 11 files: notes, calendar, messages, alarm, reminders, collage, photo_organizer, health_analyzer, cron,
email_trigger, message_trigger. Examples must be realistic phone-user sentences; keep a few confusable pairs
(e.g. reminders vs alarm vs cron) on purpose so the lint has something to check.
Functions: `load_catalog(path=None) -> list[dict]` (validates; raises `CatalogError` with the file name),
`catalog_hash(catalog) -> str`, `capability_for_tool(tool_name, catalog=None) -> str|None`,
`lint_catalog(catalog, embed_fn) -> list[str]` (problems: every example must retrieve its own capability as top-1
among its own kind; report collisions).

### A: `harness/suggest/matcher.py`
```python
class CapabilityMatcher:
    def __init__(self, embed_fn, catalog=None, cache_path=None, config=None): ...
    def build_index(self) -> None            # embeds all examples ("document"); idempotent; disk cache keyed by catalog_hash
    def embed_query(self, message) -> list[float]   # "query" kind, caller may reuse the vector for clustering
    def match(self, message, vector=None, gates=None, now=None) -> MatchResult
```
`gates` is any object with `familiarity(capability_id) -> float` and `allowed(key) -> bool` (D passes B's state).
Either may be missing/None meaning "no filtering". `MatchResult` is a dict:
`{"vector": [...], "ranked": [{"id","score","cue_hits":[...]}], "direct_use": [ids], "suggestions": [Suggestion...], "top_primary": id|None, "is_read": bool}`.
Algorithm (spec, tune constants in a `DEFAULTS` dict at the top of matcher.py, all overridable through `config`):
1. query vector -> nearest 15 example vectors (plain cosine over the in-memory index; hide it behind a tiny `VectorIndex`
   class so a Chroma implementation can replace it later; do NOT use Chroma now).
2. group by capability, score = best example similarity, plus `cue_bonus` (0.05 each, max 0.10) for cue phrases found in the message.
3. keep top_k=4 with score >= min_sim (0.55) and margin: (score - runner_up) >= margin (0.02) only when more than one passes.
4. direct-use check: imperative verbs (add, create, set, delete, remove, send, save, schedule, remind me to, cancel...)
   + the capability is a `tool` kind that matches => put in `direct_use` and remove from suggestions.
5. familiarity discount: `final = score * (1 - gates.familiarity(id))`, then drop below `show_threshold` (0.50).
6. recipe: if a connector (cron/email_trigger/message_trigger) is in the ranked list together with a primary, emit ONE
   combination suggestion `primary+connector` (key sorted). A connector alone is allowed only for email_trigger/
   message_trigger with a sender/topic cue. A cron alone is never emitted (it needs a primary).
7. drop keys where `gates.allowed(key)` is False. Build suggestion dicts from `title_template`/`reason_template`.
8. `is_read` = the top primary capability has `read_type` true AND the message is not an imperative write.
`match` must never call an LLM and must finish in a few ms once the query vector exists.

### B: `harness/suggest/state.py`
```python
class SuggestState:
    def __init__(self, store, config=None, on_dislike=None): ...   # creates its own tables if missing (IF NOT EXISTS)
    # repeat detection
    def observe(self, vector, capability_id, is_read, label="") -> dict|None    # joins/creates cluster; returns {"cluster_id","capability_id","count"} when it fires else None
    # usage -> familiarity
    def record_usage(self, capability_id) -> None
    def familiarity(self, capability_id) -> float        # 0..1: 0 uses = 0.0, saturates ~1.0 at 8 uses in the last 7 mock days
    # feedback
    def record_feedback(self, suggestion: dict, value: str) -> dict   # value like|dislike; dislike mutes the key and calls on_dislike(key,title)
    def allowed(self, key) -> bool                        # not muted and not in cooldown (cooldown_messages counted in observed messages; like halves it)
    def note_shown(self, suggestion) -> None              # starts cooldown + logs
    def tick(self) -> None                                # call once per user message (advances cooldown counters)
    def list_muted(self) -> list[dict]                    # [{"key","title","muted_at"}]
    def unmute(self, key) -> bool
    def recent_log(self, limit=50) -> dict                # {"suggestions":[...], "clusters":[...], "feedback":[...]} for a debug view
    def clear(self) -> dict                               # Fresh start: remove everything; return counts
    # LLM cleanup (background only, never creates a chip, never fires repeat)
    def maybe_cleanup(self, llm, force=False) -> dict     # runs when clusters >= 15 or 10 messages since last cleanup
```
- Config constants live at the top of state.py: `REPEAT_SIM=0.80, REPEAT_COUNT=2, MAX_CLUSTERS=20, CLEANUP_PAIR_SIM=0.70,
  CLEANUP_EVERY_MESSAGES=10, CLEANUP_MIN_CLUSTERS=15`.
- cluster row JSON: `{"id","label","centroid":[...],"count","capability_id","is_read","examples":[<=3 messages],"created_at","last_seen"}`;
  centroid is a running mean; examples keep the original wording so the debug view is readable.
- Cleanup: candidate pairs only (cosine >= CLEANUP_PAIR_SIM). For each pair ONE small LLM yes/no call (prompt in
  `cluster_prompts.py`, system+user, strict JSON `{"same": true|false, "label": "<merged label>"}`), via
  `llm.chat_json`. If the caller passes `llm=None` skip quietly. On merge: counts add, centroid weighted mean, examples
  union (<=3), the other row deleted. A merge never returns a fire; the count check happens on the next live message.
- All times from `phone_clock`.
- `AGENT_STATE_TABLES` must include the new tables so Fresh start and `agent_state` clear them; `clear()` also
  usable directly.

### C: UI contract (server side is built later by D; code against these)
SSE events on the existing `/api/chat` stream (already parsed in `harness/ui/app.js`; add two more event types):
`{"type":"suggestion","suggestion":{...Suggestion...}}` and `{"type":"suggestion_withdraw","id":"<suggestion id>"}`.
Endpoints the UI calls:
- `POST /api/suggestions/{id}/feedback` body `{"value":"like"|"dislike","suggestion":{...the suggestion...}}` -> `{"ok":true}`
- `GET /api/suggestions/muted` -> `{"ok":true,"items":[{"key","title","muted_at"}]}`
- `DELETE /api/suggestions/muted/{key}` (key may contain `+`, URL-encode it) -> `{"ok":true}`
UI behaviour: a chip fixed at the bottom-left (above nothing else, must not cover the toast area bottom-right or the
chat input), shows `title`, `reason`, and the capability names as small tags, plus thumbs-up and thumbs-down buttons
and a small close (x). Appears with a short fade while the reply is still streaming; a new user message replaces/clears
the current chip; `suggestion_withdraw` removes it if the id matches; after a like or dislike show a brief thank-you
("Got it, I will not suggest this again" for dislike) then remove. Keyboard accessible, `aria-live="polite"`.
Settings gets a "Muted suggestions" card listing muted combinations with an Unmute button per row and an empty state;
reload it when Settings opens and after Unmute. Fresh start must also clear the chip and reload the list. Provide a dev
helper `window.__demoSuggestion(partial)` that renders a chip from a fake suggestion so it can be eyeballed without the server.
No server edits. Keep the existing look (see `style.css` tokens).

## Done criteria for every agent
1. Offline tests pass with the real Python 3.10 (all existing 79 tests must still pass).
2. Report: files created/edited, behaviour now, what you could NOT verify, assumptions you made about the interfaces.
3. If an interface here is ambiguous or impossible, state your assumption in the report; do not edit another owner's file.
