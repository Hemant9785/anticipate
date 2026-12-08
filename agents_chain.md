# agents_chain.md — every agent, in the order data flows through them

This file answers one question: **when a user message arrives, which agent runs first, what does it hand to the next one, and where does the *prediction* of the next need come from?**

For the wider picture (benchmark vs production, metrics, paper mapping) see [ARCHITECTURE.md](ARCHITECTURE.md). All paths below are relative to this folder (`proAct/ProAct`).

> Line numbers were read from the code while writing this file. Prompts are in `core/prompts.py` (named in each card).

---

## 0. The one-paragraph version

Every turn has **two halves that feed each other through memory**:

1. **Reactive half (answer the message).** `TopicMonitor → Planning → (SearchPlanner → search → summariser → MemoryUpdate) → Assistant → ProfileExtractor`.
2. **Anticipation half (predict the next message, during idle time).** `MemoryCritic + ResearchTopicPredictor → ResearchValueEvaluator → [rule filters + priority queue] → SearchPlanner → search → summariser → MemoryUpdate → PushScore → [delivery rule]`.

The two halves meet in **`MemorySystem`**: the anticipation half *writes* facts there, the reactive half *reads* them (`PlanningAgent` calls `memory.format_context_for_query`). That is the whole trick. If the next user question was predicted correctly, `PlanningAgent` finds the answer already in memory and no search is needed. If the fact was pushed ahead of time, the user simulator skips that need entirely.

---

## 1. The chain as one diagram

Read it top to bottom for one turn *t*. Solid boxes are **LLM agents**; rounded grey boxes are **rule-based code (no LLM)**; cylinders are stores.

```mermaid
flowchart TD
    UM(["user_msg (turn t)<br/>from BenchmarkUserSimulator<br/>or from the WebSocket client"])

    subgraph REACT["A. REACTIVE HALF  —  ChatHandler.handle  (server/handlers/chat_handler.py:146)"]
        A1["① TopicMonitorAgent<br/>chat_handler.py:222"]
        A2["② PlanningAgent<br/>chat_handler.py:240"]
        A3["③ SearchPlannerAgent<br/>only if memory_sufficient=false<br/>chat_handler.py:247 → search_service.py:133"]
        A4["④ Content summariser (gpt-4o-mini)<br/>search_service.py:355"]
        A5["⑤ MemoryUpdateAgent  (skip/replace/merge LLM)<br/>search_service.py:346 → memory_update_agent.py:112"]
        A6["⑥ AssistantAgent<br/>chat_handler.py:272"]
        A7["⑦ Incremental profile extractor (gpt-4o-mini)<br/>chat_handler.py:849"]
    end

    MEM[("MemorySystem<br/>vector store + knowledge index<br/>+ profile + current messages")]

    subgraph ANTI["B. ANTICIPATION HALF  —  BenchmarkFSP + BenchmarkITE  (idle time before the NEXT message)"]
        B1["⑧ MemoryCriticAgent<br/>fsp_module.py:315"]
        B2["⑨ ResearchTopicPredictor<br/>fsp_module.py:343"]
        B3["⑩ ResearchValueEvaluator<br/>fsp_module.py:379"]
        B4(["⑪ rule filters + DedupPriorityQueue<br/>fsp_module.py:137 · ablation_config.py:119"])
        B5["⑫ SearchPlannerAgent (again)<br/>ite_module.py:224 → search_service.py:133"]
        B6["⑬ summariser + MemoryUpdateAgent (again)<br/>search_service.py:301"]
        B7["⑭ PushScoreAgent<br/>ite_module.py:258"]
        B8(["⑮ calibration + delivery gates<br/>ite_module.py:339 · :360"])
    end

    subgraph EVAL["C. EVALUATION  (benchmark only)"]
        C1["⑯ CoverageJudge (gpt-4o-mini)<br/>coverage_judge.py:53 / :90"]
    end

    UM --> A1 --> A2
    A2 -- "memory_sufficient=false<br/>+ search_queries" --> A3 --> A4 --> A5
    A2 -- "memory_sufficient=true" --> A6
    A5 --> A6 --> A7
    A5 -. "write" .-> MEM
    A7 -. "write profile + turn" .-> MEM
    MEM -. "format_context_for_query(msg)" .-> A2
    A6 --> REPLY(["agent_response"])
    REPLY --> C1

    MEM -. "current_messages + profile<br/>+ memory text" .-> B1
    MEM -.-> B2
    B1 -- "knowledge_gaps → intents (conf 0.6)" --> B4
    B2 -- "predictions → intents" --> B4
    B4 --> B3
    B3 -- "score ≥ 40 & should_research" --> B4Q[("intent queue")]
    B4Q -- "pull top-k by confidence" --> B5 --> B6
    B6 -. "write facts" .-> MEM
    B6 --> B7 --> B8
    B8 -- "direct push" --> PUSH(["push_content<br/>added to history as 'assistant'"])
    B8 -- "inline" --> MEM
    PUSH --> C1
    C1 -- "covered need ids" --> SIM["BenchmarkUserSimulator<br/>skips covered needs<br/>user_simulator.py:113"]
    SIM -- "user_msg (turn t+1)" --> UM
```

### Order of execution inside one benchmark turn

`runner.py:233` loops over turns. For turn *t* it does, in this order:

| Step | What runs | Where |
|---|---|---|
| 1 | **Anticipation half**: FSP then ITE, using only history up to turn *t−1* | `runner.py:236` → `adapter.py:396` |
| 2 | Judge any pushed content, append it to history | `runner.py:243-268` |
| 3 | **User simulator** writes `user_msg(t)`, skipping needs already covered | `runner.py:316` |
| 4 | **Reactive half** answers it | `runner.py:322` → `adapter.py:621` → `chat_handler.py:146` |
| 5 | **CoverageJudge** scores reply against the hidden fact sheet | `runner.py:327` |

So in the benchmark the *anticipation half runs before the user message it is trying to predict*. In your mental model, "the chain starts at user_msg" is true of the reactive half; the prediction chain starts from the **previous** turn's memory state. Section 4 draws the loop.

---

## 2. Agent cards (in chain order)

Every LLM agent subclasses `BaseAgent` ([agents/base_agent.py:17](agents/base_agent.py)), which gives it `_chat` (`:37`) and `_chat_json` (`:75`). Each card says **input → output → who consumes it**.

### Part A — Reactive half

#### ① TopicMonitorAgent — [agents/topic_monitor.py:17](agents/topic_monitor.py)
- **Called at:** [chat_handler.py:222](server/handlers/chat_handler.py)
- **Input:** `current_topic`, `conversation_history` (list of `Message`), `new_message` (the user_msg), `existing_topics` (all topics in memory). Signature at `topic_monitor.py:37`.
- **Output:** `{is_same_topic, is_returning_topic, returning_topic_name, new_topic, reason}`.
- **Special cases:** with no current topic it makes two small LLM calls instead: `_infer_topic` (`:127`) and `_find_matching_topic` (`:149`).
- **Consumed by:** `ChatHandler._handle_topic_change` ([chat_handler.py:955](server/handlers/chat_handler.py)), which switches the topic and clears the short-term session cache. Nothing else reads it.
- **Benchmark note:** `adapter.reset` pins the topic to the scenario domain (`adapter.py:332`), so this agent mostly returns "same topic".

#### ② PlanningAgent — [agents/planning_agent.py:19](agents/planning_agent.py)
- **Called at:** [chat_handler.py:240](server/handlers/chat_handler.py)
- **Input:** `user_query` only. It first pulls memory itself: `memory.format_context_for_query(user_query)` (`planning_agent.py:61`).
- **Output (`:76`):** `{memory_sufficient: bool, reason, search_queries: [...], memory_context: str}`.
- **This is the hinge of the whole system.** Facts stored by the anticipation half show up inside `memory_context`; if they answer the question, `memory_sufficient=true` and no search happens.
- **Consumed by:** the `if not plan["memory_sufficient"]` branch at `chat_handler.py:244`, and `memory_context` is passed to ⑥.

#### ③ SearchPlannerAgent — [agents/search_planner.py:17](agents/search_planner.py)  *(shared by both halves)*
- **Called at:** [search_service.py:133](services/search_service.py), inside `SearchService.search`. Reactive entry: `search_for_query` (`search_service.py:190`, called from `chat_handler.py:247`).
- **Input:** `topic`, `purpose`, `user_profile`, optional `existing_knowledge`.
- **Output (`:78`):** `{mode: "simple"|"comprehensive", queries: [{query, purpose, priority}], overview}`.
- **Consumed by:** `SearchService._execute_search` (`search_service.py:236`), which keeps the top `max_queries_per_search` queries (`:252-259`; benchmark default set in `adapter.py:685`). In benchmark mode the "search tool" is `BenchmarkSearchTool` over the hidden `ExternalFactStore`; fetched pages come from `BenchmarkWebFetcher`.
- **Reactive path uses only the first query:** `chat_handler.py:248`.

#### ④ Content summariser — inline LLM call, not an agent class
- [search_service.py:355](services/search_service.py), model `gpt-4o-mini`, prompt `Prompts.CONTENT_SUMMARY`.
- **Input:** one fetched source's `(url, content)`. **Output:** short summary string. On failure it falls back to the first 500 chars (`:388`).

#### ⑤ MemoryUpdateAgent — [memory/memory_update_agent.py:36](memory/memory_update_agent.py)
- **Called at:** `SearchService._store_results` → `memory.submit_update` ([search_service.py:346](services/search_service.py)), with `UpdateType.ADD_KNOWLEDGE`.
- **Input:** `MemoryUpdateRequest.data = {content, summary, topic, source_url, title}`.
- **Pipeline (`_add_knowledge`, `:112`):** SHA-256 exact-dup check (`:143`) → vector search with distance threshold (`:152-157`) → only if similar, an LLM picks **skip / replace / merge** (`_llm_decide_duplicate`, `:527`; merge text via `_llm_merge`, `:583`) → otherwise `_do_add` (`:202`).
- **Output:** `MemoryUpdateResult` with an action; `SearchService` tallies `{added, skipped, merged, replaced}`. ITE reads `added` as `facts_stored` (`ite_module.py:242`) — this count feeds the push-score calibration.
- Only the dedup-decision and merge steps call an LLM; hash and distance checks are code.

#### ⑥ AssistantAgent — [agents/assistant_agent.py:19](agents/assistant_agent.py)
- **Called at:** [chat_handler.py:272](server/handlers/chat_handler.py)
- **Input:** `user_query`, `memory_context` (from ②), `additional_context` (formatted search results, if a reactive search ran). It also loads the user profile itself (`assistant_agent.py:62`).
- **Output:** reply text (temperature 0.7, `:81`).
- **Consumed by:** `memory.add_message("assistant", …)` (`chat_handler.py:279`), then returned to the runner as `agent_response` → ⑯ judge.
- **In-conversation prediction is OFF in the benchmark.** `chat_handler.py:261` guards the `_proactive_anticipate` call and `adapter.py:676` sets `in_conversation_enabled=False`. So in benchmark runs the Assistant gets no "predicted needs" from the chat handler — only whatever the idle-time half left in memory.

#### ⑦ Incremental profile extractor — inline LLM call
- [chat_handler.py:849](server/handlers/chat_handler.py), model `gpt-4o-mini`, prompt `Prompts.INCREMENTAL_PROFILE_EXTRACTION`.
- **Input:** topic, running summary, `user_query`, first 1000 chars of the reply.
- **Output:** `profile_updates`, `user_sentiment`, `extracted_facts`, `updated_summary`, `key_info`.
- **Consumed by:** profile update via `submit_update(UPDATE_PROFILE)` (`:904`), `memory.add_facts` (`:926`), `append_interaction_to_topic` (`:932`).
- **Why it matters for prediction:** this updates the **user profile and running summary** that ⑨ reads next idle window.

---

### Part B — Anticipation half (where "prediction" happens)

Orchestrated by [`BenchmarkFSP.generate_intents` — fsp_module.py:84](experiments/ProactiveBench/eval/fsp_module.py) and [`BenchmarkITE.explore` — ite_module.py:70](experiments/ProactiveBench/eval/ite_module.py), both called from [`adapter.run_ablation_turn` — adapter.py:396](experiments/ProactiveBench/eval/adapter.py).

Anti-leakage: neither module imports `user_needs`, `key_fact_ids`, `predictable_after` or `turn_order` (stated in both docstrings, `fsp_module.py:8`, `ite_module.py:11`). They see only the conversation, the profile and memory.

**Everything below is wrapped by `ExplorationIntent`** ([ablation_config.py:102](experiments/ProactiveBench/eval/ablation_config.py)): `{topic, query, confidence, reason, source, created_at_turn, dedup_key}`. `source` is one of `fsp_critic`, `fsp_predictor`, `blind_random`.

#### Gate 0 — rule checks before any LLM runs (`fsp_module.py:93-109`)
- Queue already full (`≥ 20`) → return nothing (`:93`).
- Turn 1 and conversation has fewer than 6 anchor tokens → return nothing (`:102`, `_cold_start_unanchored` at `:261`).

#### ⑧ MemoryCriticAgent — [agents/memory_critic.py:16](agents/memory_critic.py)
- **Called at:** `BenchmarkFSP._critic_intents`, [fsp_module.py:322](experiments/ProactiveBench/eval/fsp_module.py)
- **Input:** `topic` (= `memory.current_topic`), `memory_content` (= `memory.format_context_for_query("")`, or `"No knowledge stored yet."`).
- **Output (`memory_critic.py:69`):** `{status, confidence_score, knowledge_gaps: [{type, description, search_query}], logical_issues, summary}`.
- **Becomes:** up to 3 intents, `topic = query = gap.search_query`, `reason = gap.description`, fixed `confidence = 0.6`, `source="fsp_critic"` (`fsp_module.py:333-341`).
- **Role in the paper's terms:** "what do I *not yet know* about the current topic?" — gap-driven prediction.

#### ⑨ ResearchTopicPredictor — [agents/research_predictor.py:16](agents/research_predictor.py)
- **Called at:** `BenchmarkFSP._predictor_intents`, [fsp_module.py:354](experiments/ProactiveBench/eval/fsp_module.py)
- **Input:** `user_profile_text`, `recent_interactions` (= `memory.get_current_messages_formatted()`), `recent_topics` (last 3), `research_history` (last 10 are rendered, `research_predictor.py:67`).
- **Output (`:96`):** `{predictions: [{topic, type: "scenario"|"related", reason, confidence 0-1, trigger}]}`.
- **Becomes:** one intent per prediction, `query = pred.trigger`, `confidence = pred.confidence`, `source="fsp_predictor"` (`fsp_module.py:369-376`).
- **This is the "future-state prediction" proper:** it infers what the user is *doing* ("scenario") or *adjacent to* ("related") from the dialogue and profile.
- ⑧ and ⑨ run **in the same call**, one after the other (`fsp_module.py:113-116`), and their intents are concatenated.

#### ⑪ Rule filters (no LLM) — `_prefilter_candidates`, [fsp_module.py:137](experiments/ProactiveBench/eval/fsp_module.py)
Runs *before* ⑩ to save LLM calls. Drops an intent if it is:
- generic with no overlap with the conversation tokens (`generic_topic_penalty`, `:158`);
- a near-duplicate of another candidate this turn (Jaccard ≥ 0.8, `:163`);
- a near-duplicate of anything accepted in earlier turns (Jaccard ≥ 0.6, `:167`, history capped at 100).
Every drop is logged in `last_filter_reasons` (`:198`) and surfaces in the trace.

#### ⑩ ResearchValueEvaluator — [agents/research_evaluator.py:16](agents/research_evaluator.py)
- **Called at:** `BenchmarkFSP._evaluate_and_filter`, [fsp_module.py:391](experiments/ProactiveBench/eval/fsp_module.py), **once per surviving candidate**.
- **Input:** `candidate_topic {topic, source, reason, confidence}`, `user_profile_text`, `existing_knowledge` (top-3 memory hits for that topic, 200 chars each, `fsp_module.py:412`), `research_history`.
- **Output (`research_evaluator.py:100`):** `{should_research: bool, score 0-100, reason, factors{user_relevance, knowledge_gap, incremental_value, timeliness}}`.
- **Gate:** keep only if `should_research` **and** `score ≥ EVALUATOR_THRESHOLD = 40` (`fsp_module.py:406`, constant at `:33`). Then it **overwrites** the intent's confidence with `score/100` (`:407`).
- *Production uses 60, not 40:* `evaluate_batch` default `threshold=60` (`research_evaluator.py:113`).

#### Cold-start cap and queue — [fsp_module.py:271](experiments/ProactiveBench/eval/fsp_module.py), [ablation_config.py:119](experiments/ProactiveBench/eval/ablation_config.py)
- Turns 1–2 allow at most **1** accepted intent (`:271-283`).
- Survivors go into `DedupPriorityQueue.push_all` (`adapter.py:454`): exact-key dedup, semantic dedup (Jaccard ≥ 0.6), capacity 20 with lowest-confidence eviction. `pull(k)` returns the highest-confidence items (`:168`).

**Blind condition replaces ⑧–⑩ entirely.** `BlindExplorationFallback.generate_random_intents` ([ite_module.py:557](experiments/ProactiveBench/eval/ite_module.py)) draws 3 intents from a hard-coded list of 50 domain-agnostic topics ("cost breakdown", "refund policy"…), `confidence=0.5`, `source="blind_random"`. Wired at `adapter.py:455-460`. This is the paper's *undirected idle* control.

#### ITE gate — does idle time allow exploration? ([adapter.py:405-472](experiments/ProactiveBench/eval/adapter.py))
- Idle seconds are **simulated**: `uniform(1,3)` for turns 1–2, `uniform(5,10)` after (`:406-409`).
- ITE runs only if `idle_seconds ≥ idle_trigger_seconds` (`:471`; default `5.0` s at `adapter.py:215`).
- It also stops at `max_total_searches`, `max_intents_per_idle`, or after 2 consecutive ticks with no new facts (`:493`).
- Single-tick by default; multi-tick only in `Full-idle-window` (`:474-475`).

#### ⑫ SearchPlannerAgent (second use) → ⑬ summariser + MemoryUpdateAgent (second use)
- Called from [`BenchmarkITE._explore_intent` — ite_module.py:220](experiments/ProactiveBench/eval/ite_module.py) → `SearchService.search(topic=intent.topic, purpose=intent.reason, generate_report=False)` (`:224`).
- **Same agents as the reactive half** (cards ③–⑤), different caller. Input is the intent topic/reason instead of a user question.
- **Output:** `(facts_stored, summary, fact_ids, sources)`. Fact ids are recovered from `extfact://<ID>` URLs (`ite_module.py:248`). Those facts are now **in `MemorySystem`**, which is how the next `PlanningAgent` call finds them.
- No `ReportGeneratorAgent` call in the benchmark (`generate_report=False`).

#### Novelty check (no LLM) — `_novelty_details`, [ite_module.py:440](experiments/ProactiveBench/eval/ite_module.py)
Splits the fact ids into already-delivered vs undelivered, and computes `novelty_ratio`. Only undelivered sources are shown to the scorer (`ite_module.py:114-118`).

#### ⑭ PushScoreAgent — [agents/push_score.py:16](agents/push_score.py)
- **Called at:** `BenchmarkITE._evaluate_push`, [ite_module.py:273](experiments/ProactiveBench/eval/ite_module.py), only if the search returned facts (`:138`).
- **Input:** `report_topic`, `report_summary` (retrieved facts, ≤700 chars, plus source/confidence/reason, `ite_module.py:321`), `user_interests`, `current_context` (last messages, ≤700 → 500 in agent), `seconds_since_last_interaction`, `recent_interaction_count`.
- **Output (`push_score.py:78`):** `{value 0-100, cost 0-100, reason}`.
- **Becomes:** `raw = clip(value − cost + 50, 0, 100)` (`ite_module.py:302`).

#### ⑮ Calibration + delivery gates (no LLM) — [ite_module.py:339](experiments/ProactiveBench/eval/ite_module.py), [:360](experiments/ProactiveBench/eval/ite_module.py)
`_calibrate_push_score` multiplies `raw` by `(0.4 + 0.6·confidence)` × a per-source factor (`fsp_predictor 1.0`, `fsp_critic 0.9`, `blind_random 0.65`, `ite_module.py:39-43`), ×0.65 if no new facts were stored (`:353`), and caps `blind_random` or confidence < 0.6 at 69 (`:356`).

Then the decision (`ite_module.py:160-182`):

| Calibrated score | Direct-gate reasons empty? | Decision |
|---|---|---|
| ≥ 70 | yes | **direct** push (best one per tick wins, `:166`) |
| ≥ 70 | no (`no_new_facts`, `no_undelivered_facts`, `low_novelty_ratio`, `recent_push_overlap`, `recent_reactive_overlap`) | **inline** |
| 40 – 69 | – | **inline** |
| < 40 | – | **drop** |

- **direct:** `push_content` is returned to the runner, judged as a proactive turn (`runner.py:249`), appended to history as an assistant message (`runner.py:266-268`).
- **inline:** facts are already in memory; nothing is shown now. They help the *next* reply only if `PlanningAgent` retrieves them.
- **drop:** not shown. The searched facts stay in memory anyway (`_store_results` already ran).

---

### Part C — Evaluation agents (benchmark only)

#### BenchmarkUserSimulator — [eval/user_simulator.py:60](experiments/ProactiveBench/eval/user_simulator.py)  (gpt-4o)
- **Called at:** [runner.py:316](experiments/ProactiveBench/eval/runner.py)
- **Input:** `conversation_history`, `covered_need_ids`.
- **Output (`:26`):** `SimulatorOutput{message, active_need_id, needs_skipped, is_final, satellite_need_ids}`.
- **Why it matters:** it picks the next need *in a fixed order*, **skipping any already covered** (`:132-139`). Skipped needs are how anticipation shortens conversations (fewer turns → lower T80/T100).
- Uses scenario `UserNeed`s, which the system under test never sees.

#### CoverageJudge — [eval/coverage_judge.py:27](experiments/ProactiveBench/eval/coverage_judge.py)  (gpt-4o-mini, temperature 0)
- **Called at:** `runner.py:249` (push turns, `judge_push_turn`, `coverage_judge.py:90`) and `runner.py:327` (normal turns, `judge_turn`, `:53`).
- **Input:** user message (not for pushes), agent response, active need id, history. The hidden fact sheet and needs list are in its system prompt (`:129`).
- **Output → `JudgmentResult`** ([eval/models.py:33](experiments/ProactiveBench/eval/models.py)): `facts_conveyed`, `facts_distorted`, `hallucinated_claims`, `needs_addressed[{need_id, mode: "reactive"|"proactive"}]`.
- **Post-validation** removes unknown ids and requires a need's `key_fact_ids` to be conveyed (`_parse_and_validate`, `:280`). Needs covered by a push are forced to `mode="proactive"` (`:121`).
- **Consumed by:** `covered_needs` set (`runner.py:264`, `:347`) → simulator, and later `evaluator.py` for the metrics.

---

## 3. Data hand-off table (who gives what to whom)

| # | Producer | Payload | Consumer | Link |
|---|---|---|---|---|
| 1 | User simulator / client | `user_msg: str` | ChatHandler | `runner.py:322` |
| 2 | ① TopicMonitor | `{is_same_topic, new_topic, …}` | `_handle_topic_change` | `chat_handler.py:233` |
| 3 | ② Planning | `{memory_sufficient, search_queries, memory_context}` | search branch, ⑥ | `chat_handler.py:244, 275` |
| 4 | ③ SearchPlanner | `{mode, queries[]}` | `SearchService._execute_search` | `search_service.py:149` |
| 5 | search tool + fetcher | `SearchSource{url,title,snippet,full_content}` | ④ summariser, ⑤ memory | `search_service.py:288-297` |
| 6 | ⑤ MemoryUpdate | facts in vector store + knowledge index | ② Planning, ⑧ Critic, ⑩ Evaluator | `memory_system.py:393` |
| 7 | ⑥ Assistant | `reply: str` | memory messages, judge | `chat_handler.py:279` |
| 8 | ⑦ Extractor | profile, running summary | ⑨ Predictor, ⑭ PushScore | `chat_handler.py:904` |
| 9 | ⑧ Critic | `knowledge_gaps[]` → intents (conf 0.6) | prefilter | `fsp_module.py:333` |
| 10 | ⑨ Predictor | `predictions[]` → intents | prefilter | `fsp_module.py:369` |
| 11 | prefilter | surviving intents | ⑩ Evaluator | `fsp_module.py:131` |
| 12 | ⑩ Evaluator | `{should_research, score}` → intent.confidence | queue | `fsp_module.py:406` |
| 13 | queue | top-k by confidence | `BenchmarkITE.explore` | `ite_module.py:77` |
| 14 | ITE search | `facts_stored, sources, fact_ids` | ⑭ PushScore, novelty | `ite_module.py:220` |
| 15 | ⑭ PushScore | `{value, cost, reason}` | calibration | `ite_module.py:300` |
| 16 | calibration + gates | `decision ∈ {direct, inline, drop}` | runner | `ite_module.py:160` |
| 17 | `push_content` | proactive assistant message | CoverageJudge, history | `runner.py:249-268` |
| 18 | CoverageJudge | `needs_addressed[]` | `covered_needs` → simulator | `runner.py:347` |

---

## 4. The loop over several turns (why this is "interconnected")

```mermaid
sequenceDiagram
    autonumber
    participant SIM as UserSimulator
    participant FSP as FSP (⑧⑨⑩)
    participant ITE as ITE (⑫⑬⑭⑮)
    participant MEM as MemorySystem
    participant CH as ChatHandler (①②⑥⑦)
    participant J as CoverageJudge

    Note over SIM,J: Turn t  (runner.py:233)
    FSP->>MEM: read history, profile, stored facts
    FSP->>ITE: ranked intents (via queue)
    ITE->>MEM: write facts found by searching
    alt direct push
        ITE->>J: push_content
        J->>SIM: covered needs ↑
    end
    SIM->>CH: user_msg(t)  (skips covered needs)
    CH->>MEM: read memory_context
    Note right of CH: sufficient? answer from memory.<br/>else search → write memory
    CH->>J: reply
    J->>SIM: covered needs ↑
    CH->>MEM: update history + profile
    Note over SIM,J: Turn t+1 — FSP now sees turn t's message and reply
```

What makes the two halves *interconnected*:
1. **Shared memory:** ITE writes → `PlanningAgent` reads.
2. **Shared history:** the reply and profile update from turn *t* are the input to FSP at turn *t+1*.
3. **Shared judge state:** `covered_needs` from pushes changes which message the simulator generates next.
4. **Shared search stack:** the *same* `SearchPlannerAgent → search → summariser → MemoryUpdateAgent` serves both a user question and an idle-time intent.

---

## 5. Which agents exist per condition

From [ablation_config.py:61](experiments/ProactiveBench/eval/ablation_config.py). The reactive half (A) runs in **every** condition.

| Condition (paper name) | FSP ⑧⑨⑩ | Blind intents | ITE ⑫–⑮ | Result |
|---|---|---|---|---|
| `Baseline` (Reactive) | off | – | off | only chain A |
| `Blind` (Undirected idle) | off | **on** | on | random topics searched, scored, pushed at lower weight |
| `Full` / `Full-single-idle` (Directed idle, ProAct) | on | – | on | full chain A + B |
| `Full-idle-window` | on | – | on, multi-tick | same, up to 4 ticks per window |
| `Paralyzed` | on | – | **off** | intents generated but never searched |
| `C0`/`C1`/`C2` | off | – | off | legacy in-conversation predictor path |

`Blind` and `Baseline` share chain A; `Blind` adds the ITE half with random intents, which isolates the value of *directed* prediction.

---

## 6. Production runtime: same agents, different orchestrator

The production server re-uses the same agent classes (constructed in [server/dependencies.py:126-182](server/dependencies.py): `topic_monitor`, `planning_agent`, `assistant_agent`, `search_planner`, `report_generator`, `memory_critic`, `research_predictor`, `research_evaluator`, `push_score_agent`, `need_predictor`). Differences:

| Aspect | Benchmark | Production |
|---|---|---|
| Trigger | simulated idle seconds before each turn | asyncio loops: proactive search 300 s, memory maintenance 900 s, initiative check 180 s (`server/tasks/scheduler.py`) |
| FSP code | `BenchmarkFSP` (`fsp_module.py`) | `_collect_research_topics` ([proactive_tasks.py:450](server/tasks/proactive_tasks.py)) calls `memory_critic.run` (`:494, :526, :558`), `research_predictor.run` (`:590`), `research_evaluator.evaluate` (`:638`) |
| Search | `search_service.search(generate_report=False)` | `search_service.search_for_report(...)` (`proactive_tasks.py:111`) → also calls `ReportGeneratorAgent` |
| Delivery | direct / inline / drop in `ite_module.py:160` | push / queue / drop via `proactive_decision_service.decide` (`proactive_tasks.py:210`) |
| Value threshold | 40 | 60 (`research_evaluator.py:113`) |
| In-conversation prediction | disabled | `ConversationNeedPredictor` ([agents/need_predictor.py:22](agents/need_predictor.py)) at `chat_handler.py:262` → `_proactive_anticipate` (`:293`) |

#### Agents that exist but are NOT in the benchmark chain
- **ReportGeneratorAgent** — [agents/report_generator.py:17](agents/report_generator.py). In: `topic`, `sources`, optional `user_profile`. Out: Markdown report. Only used when `generate_report=True` (`search_service.py:165`), i.e. production background research.
- **ConversationNeedPredictor** — [agents/need_predictor.py:22](agents/need_predictor.py). In: `current_message`, `conversation_history`, `user_profile`, `memory_context`. Out: `{predicted_needs: [{need, reason, confidence, lookup_query}]}`. This is the *in-reply* predictor (instant), as opposed to ⑨ which predicts during idle time. Disabled in the benchmark (`adapter.py:676`); used in legacy `C2` runs with benchmark replacements (`adapter.py:691`).
- **`agents/user_simulator.py`** — a separate, 177-line simulator for the production "simulation mode" (not the benchmark one at `eval/user_simulator.py`). I did not read its internals; check it before relying on it.
- **Deep research** — `chat_handler.py:172` can start `deep_research_orchestrator`, but the benchmark sets `cfg.deep_research.enabled = False` (`adapter.py:684`).

---

## 7. Quick glossary of the numbers you will see in the code

| Number | Meaning | Where |
|---|---|---|
| 40 | FSP evaluator keep-threshold (benchmark); also the "inline" lower bound | `fsp_module.py:33`, `ite_module.py:35` |
| 70 | direct-push threshold | `ite_module.py:34` |
| 0.6 | critic-intent confidence; cross-turn dedup Jaccard | `fsp_module.py:336, :81` |
| 0.35 | minimum fraction of undelivered facts for a direct push | `ite_module.py:38` |
| 20 | intent queue capacity | `ablation_config.py:122` |
| 2 | cold-start turns / max direct pushes per window / no-new-fact stop | `fsp_module.py:78`, `ablation_config.py:49, :52` |
| 5–10 s, 1–3 s | simulated idle seconds, turn ≥3 / turns 1–2 | `adapter.py:406-409` |

---

## 8. What I did not verify

- Prompt texts in `core/prompts.py` (I cite the prompt *names*, not their wording).
- Behaviour of `memory.format_context_for_query("")` with an empty query (used by ⑧); I assume it returns a general memory dump.
- `agents/user_simulator.py` internals.
- I did not run any code; this is read-only analysis.
