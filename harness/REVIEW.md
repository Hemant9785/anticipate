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
- [ ] 3.1 Profile and fact JSON writes are not atomic or locked (`profile_store.py`, `fact_store.py`).
- [ ] 3.2 Context includes all facts plus ranked facts and overlapping knowledge again; profile lists unbounded. Dedupe by identity; apply relevance/size limits.
- [ ] 3.3 `memory_system.py` token-subset entity matching merges distinct entities and overwrites dates. Require stronger identity evidence.
- [ ] 3.4 Incremental conversation saves do not refresh conversation vectors.

## Batch 4: safety and planning
- [ ] 4.1 Egress checks only current-plan outputs, not retrieved private memories; extracted facts lack privacy labels. Preserve provenance and check it at ActionGate and idle.
- [ ] 4.2 `memory_sufficient=true` bypasses tools even for an explicit action or live-state request. Distinguish "can answer" from "must execute".
- [ ] 4.3 `{"steps":null}` or malformed nesting crashes ToolPlanner outside the fallback. Validate the whole plan against registry schemas.
- [ ] 4.4 A missing reference index silently falls back to another item's id. Action identifiers need exact paths; unresolved is an error.
- [ ] 4.5 Settings validation: some booleans unvalidated (string "false" is truthy, can enable auto-approve). Strictly validate all settings and threshold relationships.

## Batch 5: proposals and reply loops
- [ ] 5.1 Generic proposal route is registered before `/send-confirmed` and captures it.
- [ ] 5.2 Proposal acceptance is not atomic; concurrent requests execute twice.
- [ ] 5.3 "Maybe" or a question marks a loop replied; later replies are ignored.
- [ ] 5.4 Every outgoing message creates an awaiting-reply loop, even if nothing was asked.
- [ ] 5.5 Calendar proposals invent 09:00-18:00 and silently move past dates to future years.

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
