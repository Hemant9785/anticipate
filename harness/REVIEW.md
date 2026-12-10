# Harness review findings (external review, saved 2026-12-10)

Status: `[ ]` open, `[x]` fixed and reviewed, `[-]` rejected with reason. Line numbers are as of the review and may have moved.

## Rules for every fix
- Stay within the existing architecture. Smallest change that solves the general problem.
- **General, never scenario-specific:** no keyword lists or regexes over user text to recognise topics, no constants that only make
  the review's example (gold price, Goa trip) work. Judgment about meaning belongs to the LLM prompt; code does structure and types.
- Tests must use inputs from varied domains, not only the review's examples, and include the negative case (what must NOT change).
- Never destroy existing user data. Old stored files must still load.
- Prompts keep the repo style (short, explicit JSON contract). Do not bloat prompts.

## Batch 1: profile quality
- [x] 1.1 `memory/profile_store.py` dedup normalizes only case, whitespace, unicode form and trailing punctuation. Preserve word order and meaningful qualifiers (daily vs monthly); let the LLM resolve reorderings and true synonyms.
- [x] 1.2 Extraction (`harness/agent/pipeline.py`, INCREMENTAL_PROFILE_EXTRACTION) is not given the current profile. Pass it and require only actual changes.
- [x] 1.3 `core/prompts.py` extraction prompt: one-off requests become permanent interests/goals/challenges/traits; weak inference overwrites a confirmed location; assistant text enters without evidence rules. Distinguish requests from durable preferences, require user evidence, keep confidence/source.
- [x] 1.4 Empty values are ignored, so nothing can be cleared/removed/retracted. Add explicit remove / replace / clear to the profile-update contract, backward compatible with append-only updates.
- [x] 1.5 List contents are not validated (an object inside `interests` is persisted and later breaks prompt formatting). Skip invalid extractor fields/entries while applying valid siblings; tolerate already-stored bad entries.

- [x] Batch 1 follow-up: accept ordered lists of profile operation objects; skip invalid siblings and preserve legacy value lists.

## Batch 2: volatile memory lifecycle
- [x] 2.1 Invalid tiers default to durable; message observations are missing from forced-volatile sources. Reject unknown tiers; derive freshness from executed tool provenance.
- [x] 2.2 Multiple facts about one source item share one idempotency key and replace each other. Consolidate per item or distinguish attributes.
- [x] 2.3 `harness/server.py` app edits/deletes do not invalidate memories built from that app/source_id.
  Follow-up: retirement runs at the shared successful PhoneStore mutation boundary, covering UI additions, all registered write-tool callers and incoming messages. App query snapshots retire too; same-turn observer facts are stored afterward.
- [x] 2.4 `harness/agent/idle.py` expiry sweep removes vectors but leaves ACTIVE SQLite hashes, so identical content is skipped forever. Keep both consistent; reconcile orphans.
- [x] 2.5 `memory/memory_update_agent.py` replace/merge can lose expiry, privacy, source identity. Preserve metadata; privacy propagates; define merged expiry.
- [x] 2.6 `memory/vector_store.py` update deletes before adding; embedding failure loses the document silently. Use update/upsert and propagate failure.
- [x] 2.7 Writer reports "saved" without checking `MemoryUpdateResult.success`.

Repeated-read follow-up (fixed with 2.1/2.2): source-less observations previously used generated text as identity, and idle searches used returned URLs. They now refresh snapshots keyed by executed source item or tool/arguments, with related facts consolidated per observation. Different sources remain distinct.

## Batch 3: memory integrity and context
- [x] 3.1 Profile and fact JSON writes are not atomic or locked (`profile_store.py`, `fact_store.py`).
- [x] 3.2 Context includes all facts plus ranked facts and overlapping knowledge again; profile lists unbounded. Dedupe by identity; apply relevance/size limits.
- [x] 3.3 `memory_system.py` token-subset entity matching merges distinct entities and overwrites dates. Require stronger identity evidence.
- [x] 3.4 Incremental conversation saves do not refresh conversation vectors.

Batch 3 implementation notes: profile/fact read-modify-write transactions use shared path locks across threads/processes and atomic UTF-8 replacement; unreadable files are not overwritten. Context is included once per identity, with a hard 12,000-character rendered/serialized budget (including a maximum 4,000-character profile). Small stores pass through complete without ranking; over-budget stores use the existing vector-store embedding function, caching unchanged record embeddings. Embedding errors fall back to stable identity order within the same limits. Whole records are included or omitted, with a notice when more exists. The Assistant receives the bounded profile in its profile slot and excludes those entries from its memory block. The rejected LLM selector and prompt have been removed; retrieval makes zero generative model calls. Exact canonical names remain the fact-store identity; ambiguous partial names and relationships no longer merge, including in display. Incremental, direct and merged conversation saves refresh a stable per-topic vector after saving JSON; failed embeddings preserve the old index and saved transcript.

Batch 3.2 revision measurement (offline embeddings, same synthetic store and question before/after: 180 mixed-domain facts, 144 profile entries, 12 knowledge records, 4 conversations; compare Orchestra projects 7 and 12 including access needs): Gate memory content decreases from 36,483 to 11,725 characters/UTF-8 bytes (67.9%). Rendered retrieval is 11,477 characters and its complete serialized JSON is 12,000 characters. The baseline uses the pre-Batch-3 retrieval and profile formatting from Git HEAD on the same store; this supersedes the rejected selector measurement. Both compared project dates and the complete selected access report survive; bounded ranking does not guarantee all dependent records. Existing Gate judging remains unchanged. Measured per-turn generative LLM calls before Batch 3 / after this revision are equal: memory sufficient 4 / 4; empty tool plan 6 / 6; one read-tool plan 6 / 6 (incremental extraction included, prior profile/write fixes retained). Retrieval adds 0 / 0 LLM calls. No Ollama was used. Regression coverage is in `harness/tests/test_memory_integrity.py`; the small-store pass-through expectation is updated in `test_original_alignment.py`.

## Batch 4: safety and planning
- [ ] 4.1 Egress checks only current-plan outputs, not retrieved private memories; extracted facts lack privacy labels. Preserve provenance and check it at ActionGate and idle. Initial matching rejected for over-blocking; revised matching awaits review.
- [x] 4.2 `memory_sufficient=true` bypasses tools even for an explicit action or live-state request. Distinguish "can answer" from "must execute".
- [x] 4.3 `{"steps":null}` or malformed nesting crashes ToolPlanner outside the fallback. Validate the whole plan against registry schemas.
- [x] 4.4 A missing reference index silently falls back to another item's id. Action identifiers need exact paths; unresolved is an error.
- [x] 4.5 Settings validation: some booleans unvalidated (string "false" is truthy, can enable auto-approve). Strictly validate all settings and threshold relationships.

Batch 4 implementation notes (all five findings confirmed):
- 4.1 `UserFact` and `FactStore` persist privacy/source metadata and preserve it on merge. Legacy user facts inherit user-conversation provenance on load; explicit public facts and public tool reports remain public. The incremental user-fact extractor cannot declassify its conversation input. Reactive egress inspects retrieved labeled facts/knowledge and every outbound argument; idle checks the original and rewritten queries. Privacy classification uses stored labels and structured app/source references rather than topic words. Matching now shares `private_text_match` across chat/ActionGate and idle: two consecutive whole Unicode tokens from one private value (the minimum multi-word run), the existing >=5-token / >=60% overlap with at least two distinct shared tokens (so repeating one ordinary value cannot trigger), or a whole email address / >=9-digit sequence with separators ignored. Nine digits distinguishes long identifiers from short quantities and eight-digit compact dates; numeric runs alone use this shape threshold. Identifier fragments do not form copied phrases, and separate fields cannot manufacture a contiguous run. Explicit private tool references still trigger independently. These are structural heuristics, not a semantic paraphrase detector; untagged knowledge without source provenance is not automatically classified private.
- 4.2 The existing planning call returns `must_execute`; only strict `memory_sufficient=true` plus `must_execute=false` skips tools. Missing/malformed intent proceeds to the existing tool path. Ordinary memory questions still skip tools. Intent remains a model judgment.
- 4.3 ToolPlanner validates the complete plan shape, unique IDs, earlier dependencies/references, and registry argument schemas inside its fallback; one invalid step rejects the entire plan. References imply dependencies. Executor rechecks resolved or user-edited arguments. Structural validation does not establish whether an otherwise valid action matches user intent.
- 4.4 References resolve exact dictionary/list paths only. A missing path records an error or raises for a direct unchecked call; Executor never invokes a tool with an unresolved reference. A model can still choose an incorrect but existing index.
- 4.5 `harness/settings.py` validates every known setting's type/range, endpoint structure, and `queue_threshold <= push_threshold`. API updates reject invalid/unknown fields before saving. Loading repairs/defaults bad saved values without rewriting the file, preserves legacy extensions and the renamed suggestion setting, and tolerates malformed JSON. Auto-approval also requires literal boolean True at its execution boundary. No known remaining validation issue within the current settings schema; live Ollama behavior was not exercised.

Batch 4 verification: varied-domain positive and negative regressions in `harness/tests/test_safety_planning.py`; existing tests updated only for the new intent/privacy contract and removal of ambiguous references. `python -m pytest harness/tests -q`: **489 passed**, 27 dependency deprecation warnings, using fake model/embedding I/O. No new LLM calls or stages; the planning prompt adds two lines. Source-backed flow data/scenarios were updated and `python build_harness_flow.py` rebuilt the explorer. Batches 1-3 implementation and their staged index were preserved; later batches were not started.

4.1 matching revision verification: `python -m pytest harness/tests -q`: **554 passed**, 27 dependency deprecation warnings, using the specified WindowsApps Python and no Ollama. `harness/tests/test_egress_matching.py` covers all four ordinary searches through chat/ActionGate and idle (including rewrites), copied note runs, whole emails, spaced/unspaced phone numbers, identifier boundaries, and Cyrillic, Devanagari and Chinese text. One prior 4.1 positive test now uses a long number instead of an ordinary date; accepted 4.2-4.5 behavior/tests are unchanged. Updated source-backed egress rules and rebuilt `harness_flow.html`. Changes remain uncommitted; Batch 5 was not started.

## Batch 5: proposals and reply loops
- [x] 5.1 Generic proposal route is registered before `/send-confirmed` and captures it.
- [x] 5.2 Proposal acceptance is not atomic; concurrent requests execute twice.
- [x] 5.3 "Maybe" or a question marks a loop replied; later replies are ignored.
- [x] 5.4 Every outgoing message creates an awaiting-reply loop, even if nothing was asked.
- [x] 5.5 Calendar proposals invent 09:00-18:00 and silently move past dates to future years.

Batch 5 implementation notes (all five findings confirmed):
- 5.1 `harness/server.py` registers the specific confirmed-send route first. Literal `confirmed=true` and message-draft kind remain required; generic acceptance only requests outward confirmation.
- 5.2 Both execution routes and edit/dismiss share a SQLite `BEGIN IMMEDIATE` claim. Competing requests get 409; the DB write lock is released before tool execution so other artifacts and tool writes can proceed. Success persists accepted status; returned tool failures and raised exceptions restore the exact original retryable proposal, including legacy extensions. A process crash during execution can leave an executing claim requiring manual recovery; this is not crash-level exactly-once execution.
- 5.3 The existing classifier returns strict boolean `resolved`; unresolved answers stay open and later replies are classified with previous reply context. Unrelated/malformed judgments cannot settle the loop. Duplicate message IDs do not restage unresolved replies. Sending a clarification or timeout nudge keeps the original loop open. Removed English reply regex fallbacks. Resolution semantics still depend on model judgment; tests use fakes.
- 5.4 The existing intent call returns strict boolean `requires_reply` plus a nonempty intent before creating a loop or a waiting-for memory fact. Informational sends, acknowledgments and invalid/missing model fields create neither. There is no punctuation or user-text matching. Live model accuracy was not exercised.
- 5.5 Calendar proposals use validated classifier date/start/end fields with the source query and conversation supplied to that same call. No source-text date regexes, default hours or annual roll-forward remain. Missing/ambiguous/invalid fields stay blank; past dates (including leap dates) stay unchanged. The proposal UI shows unspecified fields and requires the user to fill date/start before acceptance; end is optional. Existing stored payloads are preserved because their original provenance cannot distinguish previously invented values from user-entered values. Type/format validation cannot prove that a model extracted the right date.

Batch 5 adds zero LLM calls or stages and changes only two existing prompt contract lines. Varied-domain positive/negative regressions are in `harness/tests/test_proposal_reply_loops.py` and `harness/tests/proposal_ui_test.js`; existing phase-2 and explorer fakes/examples now follow the structured contracts. Legacy loops/proposals load without migration, and no stored data was rewritten. Batches 1-4 and their staged index were preserved; Batch 6 was not started.

Batch 5 verification: `C:\Users\sonuj\AppData\Local\Microsoft\WindowsApps\python.exe -m pytest harness/tests -q`: **607 passed**, 27 dependency deprecation warnings, using fake model/embedding I/O and no Ollama. The first full run found the obsolete explorer proposal example; updated `harness_flow/flow.json` and `harness_flow/scenarios.json`, added an explicit user-fill step, and ran `python build_harness_flow.py` to rebuild `harness_flow.html` before the passing full run. `git diff --check` passes.

## Batch 6: reliability
- [ ] 6.1 Disabled alarms and completed reminders fire; repeat ignored; fired ids block later occurrences; normal clock progress never calls `check_due`.
- [ ] 6.2 Empty Messages app is treated as uninitialized: restart restores seed data and duplicates other seeds.
- [ ] 6.3 Data clearing requests idle cancel but wipes immediately; the worker can write afterwards; `/api/reset` has fewer guards.
- [ ] 6.4 With queued chats `chat_active` can be false while a turn runs.
- [ ] 6.5 Changing embedding model queries old vectors (memory collections; the suggester cache is already keyed by model).
- [ ] 6.6 All matching queued deliveries are marked delivered but only the first is rendered.
- [ ] 6.7 Idle prefilter drops research if the topic string merely appears in knowledge. Check freshness/coverage.
- [ ] 6.8 Memory init failure silently falls back to a hardcoded "Asha in Bengaluru" profile; saving settings does not retry.

## Not scheduled: original ProAct server (the harness does not run it)
Hardcoded year 2024 in maintenance searches; blocking calls in async handlers; `interaction_mode` not serialized; per-request handler
resets cooldown state; research duration limit not enforced and chat awaits it; research reuse ignores freshness.

## Reviewer's intended behaviour for profile (guidance, not literal strings)
Overlapping interests live under one canonical concept with useful distinctions kept; one-off price/fact requests stay in conversation
memory unless the user states an ongoing goal; equivalent communication styles consolidate; inferred location/traits are uncertain, not
confirmed; corrections and removal are supported.
