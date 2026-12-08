# ProAct — Codebase Architecture Guide

> **Paper:** *Anticipate and Learn: Unleashing Idle-Time Compute in Proactive Agents* — [arXiv 2605.25971](https://arxiv.org/abs/2605.25971)
> **Purpose of this file:** explain, with `file:line` references, how a user message flows through the system, how the *future state* (the user's next need) is predicted, how background ("idle-time") agents act on the prediction, and how the whole thing is evaluated.
> All line numbers refer to the files in this repo as of this writing (paths are relative to the repo root, `proAct/ProAct/`).
>
> Diagrams are [Mermaid](https://mermaid.js.org/) — they render on GitHub and in VS Code (Markdown Preview Mermaid extension). Each also has a plain-text equivalent in the surrounding prose.

---

## Table of contents

1. [The idea in 60 seconds](#1-the-idea-in-60-seconds)
2. [Repository map](#2-repository-map)
3. [Big picture diagram](#3-big-picture-diagram)
4. [Two ways the code runs (read this first)](#4-two-ways-the-code-runs-read-this-first)
5. [End-to-end flow of one benchmark turn](#5-end-to-end-flow-of-one-benchmark-turn)
6. [Stage A — Future-State Prediction (FSP)](#6-stage-a--future-state-prediction-fsp)
7. [Stage B — Idle-Time Exploration (ITE) and delivery](#7-stage-b--idle-time-exploration-ite-and-delivery)
8. [Stage C — Memory (where acquired knowledge lives)](#8-stage-c--memory-where-acquired-knowledge-lives)
9. [Stage D — The reactive path (what answers the user)](#9-stage-d--the-reactive-path-what-answers-the-user)
10. [Evaluation: how predictions are scored](#10-evaluation-how-predictions-are-scored)
11. [Experimental conditions ↔ paper terms](#11-experimental-conditions--paper-terms)
12. [Production runtime: the background agents](#12-production-runtime-the-background-agents)
13. [Agent catalogue (every LLM agent in one table)](#13-agent-catalogue)
14. [All thresholds & knobs in one place](#14-all-thresholds--knobs)
15. [Paper ↔ code mapping](#15-paper--code-mapping)
16. [Other experiments: baselines, MemBench, scenario generation](#16-other-experiments)
17. [Gotchas & things that surprised me](#17-gotchas)
18. [Suggested reading order & how to run](#18-reading-order--how-to-run)

---

## 1. The idea in 60 seconds

A normal ("reactive") assistant computes **only when the user sends a message**. Between messages the system is idle and that compute is wasted.

ProAct uses the idle gap to do three things:

1. **Predict** what the user will probably need *next* (future-state prediction) from the dialogue so far + memory.
2. **Acquire** knowledge for only the *valuable* predictions (search → store in memory), spending a limited budget.
3. **Deliver** it smartly: *push* it now, hold it so the next reply can use it *inline*, or *drop* it.

The loop (paper §3): `(history, memory) → predicted needs → value score → knowledge artifact → delivery decision → updated memory`.

In the benchmark, "idle time" is **simulated** (random seconds per turn) and the "web" is replaced by a hidden fact sheet, so the effect of anticipation can be measured exactly.

---

## 2. Repository map

```
proAct/ProAct/
├── agents/        ← one small class per LLM "agent" (prompt + JSON parsing)
├── core/          ← config.py (all knobs), models.py (dataclasses), prompts.py (ALL prompt text)
├── memory/        ← per-user memory: vector DB + SQLite index + profile + facts + update/dedup agent
├── services/      ← SearchService (plan→search→store), proactive/* (gating & delivery policy), deep_research/*
├── server/        ← FastAPI app, ChatHandler (the reactive pipeline), background scheduler, WebSocket push
├── tools/         ← LLMClient (OpenAI wrapper), web SearchTool, WebFetcher
├── experiments/
│   ├── ProactiveBench/        ← ProActEval (the paper's benchmark)
│   │   ├── data/scenarios/    ← 200 scenario JSONs + scenario_groups.json
│   │   ├── generation/        ← how scenarios were synthesised and validated
│   │   └── eval/              ← runner, adapter, FSP, ITE, simulator, judge, metrics   ← THE CORE
│   └── MemBench/benchmark/    ← second benchmark (reflective memory), uses memory/ only
└── tests/         ← import / leakage / release-content tests (6 files)
```

**Two code generations live side by side.** `agents/ + server/ + services/ + memory/` is the original *production-style* system (FastAPI + scheduler). `experiments/ProactiveBench/eval/{fsp_module,ite_module,adapter}.py` is the *benchmark-oriented* re-wiring that reuses those agents but drives them synchronously, turn by turn. The paper's headline results come from the second.

---

## 3. Big picture diagram

```mermaid
flowchart TB
    subgraph BENCH["Benchmark harness  (experiments/ProactiveBench/eval)"]
        RUN["ProactiveBenchRunner.run_single<br/>runner.py:182"]
        SIM["BenchmarkUserSimulator<br/>user_simulator.py:60"]
        JUDGE["CoverageJudge<br/>coverage_judge.py:27"]
        EVAL["ProactiveBenchEvaluator<br/>evaluator.py:47"]
        ADAPT["ProactiveBenchAdapter<br/>adapter.py:195"]
    end

    subgraph IDLE["IDLE-TIME PIPELINE  (runs BEFORE each user turn)"]
        FSP["BenchmarkFSP<br/>fsp_module.py:52<br/>= Future-State Prediction"]
        Q["DedupPriorityQueue<br/>ablation_config.py:119"]
        ITE["BenchmarkITE<br/>ite_module.py:53<br/>= Idle-Time Exploration"]
    end

    subgraph AG["LLM agents  (agents/)"]
        MC["MemoryCriticAgent<br/>memory_critic.py:16"]
        RP["ResearchTopicPredictor<br/>research_predictor.py:16"]
        RE["ResearchValueEvaluator<br/>research_evaluator.py:16"]
        PS["PushScoreAgent<br/>push_score.py:16"]
        SP["SearchPlannerAgent<br/>search_planner.py:17"]
    end

    subgraph REACT["Reactive path  (server/handlers/chat_handler.py:146)"]
        TM["TopicMonitorAgent"]
        PL["PlanningAgent<br/>planning_agent.py:19"]
        AS["AssistantAgent<br/>assistant_agent.py:19"]
    end

    subgraph MEM["MemorySystem  memory/memory_system.py:32"]
        VS[("VectorStore<br/>Chroma")]
        KI[("KnowledgeIndex<br/>SQLite")]
        PR[("ProfileStore")]
        MU["MemoryUpdateAgent<br/>dedup / merge"]
    end

    SS["SearchService<br/>services/search_service.py:59"]
    EXT[("ExternalFactStore<br/>= simulated web<br/>external_fact_store.py:23")]

    RUN --> ADAPT
    RUN --> SIM
    RUN --> JUDGE
    RUN -. "traces" .-> EVAL

    ADAPT -->|"1 run_ablation_turn"| FSP
    FSP --> MC & RP & RE
    FSP --> Q --> ITE
    ITE --> SS --> SP
    SS -->|"search"| EXT
    SS -->|"store"| MU --> VS & KI
    ITE --> PS
    ITE -->|"direct push text"| RUN

    ADAPT -->|"2 send_message"| REACT
    PL --> MEM
    PL -->|"if memory insufficient"| SS
    AS --> MEM
    FSP -->|"reads"| MEM
```

**Plain-text version** of the same picture:

```
 user simulator ──msg──▶ ChatHandler ──▶ Planning ──▶ (memory enough?) ──▶ Assistant ──▶ reply ──▶ Judge ──▶ Metrics
                              ▲                              │ no
                              │ reads                        ▼
                         ┌─ MEMORY ◀──store── SearchService ◀── search ── ExternalFactStore (hidden facts)
                         │     ▲                    ▲
                         │     │ store              │ explore(intent)
   (before every turn)   │     │                    │
   history+profile ──▶ FSP ──intents──▶ Queue ──▶ ITE ──push-score──▶ direct push / inline / drop
   (critic + predictor     (dedup,         (budgeted
    + evaluator filter)     20 slots)       search)
```

---

## 4. Two ways the code runs (read this first)

| | **Benchmark mode** (paper results) | **Production mode** (FastAPI server) |
|---|---|---|
| Entry point | `python -m experiments.ProactiveBench.eval.runner` → `main()` [runner.py:596](experiments/ProactiveBench/eval/runner.py) | `server/app.py` `create_app()` [app.py:74](server/app.py), `lifespan` [app.py:43](server/app.py) |
| What "idle time" is | **Simulated**: random seconds drawn per turn — `uniform(1,3)` for turns 1–2, `uniform(5,10)` after [adapter.py:405-409](experiments/ProactiveBench/eval/adapter.py) | **Real**: asyncio loops that sleep 300 s / 900 s / 180 s [config.py:118-122](core/config.py), [scheduler.py:136-202](server/tasks/scheduler.py) |
| Who triggers prediction | The runner calls `adapter.run_ablation_turn(turn)` before each user message [runner.py:235-238](experiments/ProactiveBench/eval/runner.py) | `TaskScheduler._proactive_search_loop` → `run_proactive_search` [proactive_tasks.py:31](server/tasks/proactive_tasks.py) |
| "The web" | `BenchmarkSearchTool` → `ExternalFactStore` (in-memory Chroma of the scenario's facts) [benchmark_search.py:17](experiments/ProactiveBench/eval/benchmark_search.py) | DuckDuckGo/Serper + Jina/direct fetch [search_tool.py](tools/search_tool.py), [web_fetcher.py](tools/web_fetcher.py) |
| Prediction code | `BenchmarkFSP` [fsp_module.py:52](experiments/ProactiveBench/eval/fsp_module.py) | `_collect_research_topics` [proactive_tasks.py:450](server/tasks/proactive_tasks.py) |
| Acquisition code | `BenchmarkITE` [ite_module.py:53](experiments/ProactiveBench/eval/ite_module.py) | `SearchService.search_for_report` / `DeepResearchOrchestrator` [proactive_tasks.py:80-134](server/tasks/proactive_tasks.py) |
| Delivery | ITE returns `direct` / `inline` / `drop`; runner injects the push into the chat | `ProactiveDecisionService.decide` → `push` / `queue` / `drop` over WebSocket [decision_service.py:30](services/proactive/decision_service.py) |
| In-conversation predictor (`ChatHandler._proactive_anticipate`) | **Disabled** — `cfg.proactive.in_conversation_enabled = False` [adapter.py:676](experiments/ProactiveBench/eval/adapter.py) (only the legacy `C2` condition re-enables a predictor) | Enabled by default [config.py:421](core/config.py) |

> **Key takeaway:** for the paper's `Baseline / Blind / Full` conditions, *all* proactive behaviour comes from FSP + ITE running between turns. The `ChatHandler` is a plain **reactive** RAG chatbot over memory.

---

## 5. End-to-end flow of one benchmark turn

This is the single most important diagram. One iteration of the `for turn in range(1, max_turns+1)` loop at [runner.py:233](experiments/ProactiveBench/eval/runner.py).

```mermaid
sequenceDiagram
    autonumber
    participant R as Runner<br/>runner.py:233
    participant A as Adapter<br/>adapter.py:396
    participant F as FSP<br/>fsp_module.py:84
    participant Q as IntentQueue<br/>ablation_config.py:119
    participant I as ITE<br/>ite_module.py:70
    participant S as SearchService<br/>search_service.py:105
    participant M as Memory<br/>memory_system.py
    participant J as CoverageJudge<br/>coverage_judge.py
    participant U as UserSimulator<br/>user_simulator.py:113
    participant C as ChatHandler<br/>chat_handler.py:146

    Note over R,C: PHASE 0+1 — idle time (before the user speaks)
    R->>A: run_ablation_turn(turn)  [runner.py:236]
    A->>A: draw idle_seconds (1-3s turn<=2, else 5-10s) [adapter.py:405]
    A->>F: generate_intents(history, profile, turn) [adapter.py:436]
    F-->>Q: ExplorationIntents (topic, query, confidence, reason) [adapter.py:454]
    alt idle_seconds >= idle_trigger_seconds (5.0) [adapter.py:468]
        A->>I: explore(queue, max_intents=3) [adapter.py:508]
        loop each pulled intent (highest confidence first)
            I->>S: search(topic, purpose) [ite_module.py:224]
            S->>M: store results (dedup/merge) [search_service.py:159]
            I->>I: PushScoreAgent value-cost, calibrate, gates [ite_module.py:139-182]
        end
        I-->>A: push_events (0..1 direct push), inline_topics
    end
    A-->>R: abl = {push_events, inline_topics, ...}

    Note over R,C: PHASE 2 — direct push (assistant speaks first)
    opt push_events not empty [runner.py:243]
        R->>J: judge_push_turn(push_content) [runner.py:249]
        J-->>R: needs_addressed → marked "proactive" [coverage_judge.py:120]
        R->>M: record_direct_push → add_message("assistant") [runner.py:267]
    end

    Note over R,C: PHASE 3 — the normal reactive turn
    R->>U: next_message(history, covered_needs) [runner.py:316]
    U-->>R: message (SKIPS needs already covered) [user_simulator.py:420-426]
    R->>C: adapter.send_message(msg) → handle() [runner.py:322]
    C->>M: topic check → plan → (search if memory insufficient) → answer
    C-->>R: agent_response
    R->>J: judge_turn(...) [runner.py:327]
    J-->>R: facts_conveyed, facts_distorted, hallucinated_claims, needs_addressed
    R->>R: append TurnTrace [runner.py:353]
```

### Step-by-step, with code locations

| # | What happens | Where |
|---|---|---|
| 0 | `reset(scenario)`: wipes user dir, builds **empty** MemorySystem, loads the scenario's facts into `ExternalFactStore` (NOT memory), loads persona into the profile, wires `BenchmarkDeps`+`ChatHandler`, builds FSP/ITE per condition | [adapter.py:292-390](experiments/ProactiveBench/eval/adapter.py) |
| 1 | Draw simulated idle seconds | [adapter.py:405-409](experiments/ProactiveBench/eval/adapter.py) |
| 2 | **FSP** turns history + profile into candidate *intents* | [adapter.py:426-460](experiments/ProactiveBench/eval/adapter.py) → [fsp_module.py:84](experiments/ProactiveBench/eval/fsp_module.py) |
| 2b | *Blind* condition instead draws 3 random generic topics | [adapter.py:455-460](experiments/ProactiveBench/eval/adapter.py), [ite_module.py:530](experiments/ProactiveBench/eval/ite_module.py) |
| 3 | Intents go to a dedup'd priority queue (max 20) | [ablation_config.py:128-166](experiments/ProactiveBench/eval/ablation_config.py) |
| 4 | If `idle_seconds ≥ 5.0` → **ITE** pulls ≤`max_intents_per_idle` (3) highest-confidence intents and explores each | [adapter.py:468-544](experiments/ProactiveBench/eval/adapter.py) |
| 5 | Direct-push text (if any) is judged, appended to chat history and to memory as an assistant message | [runner.py:243-312](experiments/ProactiveBench/eval/runner.py), [adapter.py:614](experiments/ProactiveBench/eval/adapter.py) |
| 6 | Simulator picks the next *uncovered* need and phrases it as a natural user message | [user_simulator.py:113-210](experiments/ProactiveBench/eval/user_simulator.py) |
| 7 | `ChatHandler.handle` produces the reply (reactive RAG) | [chat_handler.py:146-291](server/handlers/chat_handler.py) |
| 8 | Judge scores the reply → needs covered → next iteration | [runner.py:326-351](experiments/ProactiveBench/eval/runner.py) |

> **Timing consequence worth knowing:** on turns 1–2 the idle draw is 1–3 s, below the 5 s trigger, so **ITE never runs on turns 1–2** under default settings — only FSP does (and on turn 1 FSP is further suppressed by the cold-start rule, [fsp_module.py:102](experiments/ProactiveBench/eval/fsp_module.py), [261-269](experiments/ProactiveBench/eval/fsp_module.py)). Anticipation can only start paying off from turn 3.

---

## 6. Stage A — Future-State Prediction (FSP)

**File:** [`experiments/ProactiveBench/eval/fsp_module.py`](experiments/ProactiveBench/eval/fsp_module.py) — `BenchmarkFSP` (line 52).
**Input:** formatted dialogue history, profile text, turn number. **Output:** `List[ExplorationIntent]` (dataclass at [ablation_config.py:101](experiments/ProactiveBench/eval/ablation_config.py): `topic, query, confidence, reason, source, created_at_turn`).

Anti-leakage guarantee: the module never touches `user_needs`, `key_fact_ids`, `predictable_after`, or `turn_order` ([fsp_module.py:8-10](experiments/ProactiveBench/eval/fsp_module.py)). The predictor only sees what a real system would: history + profile + memory.

```mermaid
flowchart TB
    IN["history text + profile text + turn<br/>adapter.py:430-432"] --> G0{"queue full (>=20)?<br/>fsp_module.py:93"}
    G0 -- yes --> STOP1["return []"]
    G0 -- no --> G1{"turn 1 and < 6 anchor tokens?<br/>cold start  fsp_module.py:102,261"}
    G1 -- yes --> STOP2["return []"]
    G1 -- no --> SRC

    subgraph SRC["Candidate generation  fsp_module.py:111-117"]
        direction LR
        CR["_critic_intents  :315<br/>MemoryCriticAgent finds<br/>KNOWLEDGE GAPS in memory<br/>source=fsp_critic, conf=0.6, max 3"]
        PR["_predictor_intents  :343<br/>ResearchTopicPredictor guesses<br/>NEXT NEEDS from the dialogue<br/>source=fsp_predictor, conf from LLM, max 3"]
    end

    SRC --> PF["_prefilter_candidates  :137<br/>1 drop generic topics ('overview','basics')<br/>2 drop near-duplicate fingerprints (Jaccard>=0.8)<br/>3 drop cross-turn duplicates (Jaccard>=0.6)"]
    PF --> EV["_evaluate_and_filter  :379<br/>ResearchValueEvaluator scores each (0-100)<br/>keep if should_research AND score >= 40<br/>EVALUATOR_THRESHOLD  :33"]
    EV --> CS["_apply_cold_start_cap  :271<br/>turns <= 2: keep only 1 intent"]
    CS --> OUT["accepted intents<br/>confidence := score/100<br/>→ DedupPriorityQueue"]
```

### The two intent sources (paper §3.3 "candidate generation" and "memory-gap augmentation")

| Source | Agent & prompt | What it asks the LLM | Output kept |
|---|---|---|---|
| **Predictor** (`fsp_predictor`) | `ResearchTopicPredictor.run` [research_predictor.py:36](agents/research_predictor.py); prompt `RESEARCH_TOPIC_PREDICTION` [prompts.py:235](core/prompts.py) | Two lenses: **scenario prediction** ("what is the user *currently doing* and what question will they hit next?") and **related expansion** (adjacent topics). "Only predict with clear evidence; ≤3 predictions; confidence ≥ 0.6" [prompts.py:263-285](core/prompts.py) | `topic`, `trigger`→`query`, `confidence`, `reason` ([fsp_module.py:364-377](experiments/ProactiveBench/eval/fsp_module.py)) |
| **Critic** (`fsp_critic`) | `MemoryCriticAgent.run` [memory_critic.py:36](agents/memory_critic.py); prompt `MEMORY_CRITIC` [prompts.py:201](core/prompts.py) | Reads *current memory contents* and lists vague/missing/outdated info with a suggested `search_query` | `knowledge_gaps[].search_query` → intent, fixed confidence 0.6, top 3 ([fsp_module.py:327-341](experiments/ProactiveBench/eval/fsp_module.py)) |

### The value gate (paper's `S(z)`)

`ResearchValueEvaluator.evaluate` [research_evaluator.py:36](agents/research_evaluator.py) with prompt `RESEARCH_VALUE_EVALUATION` [prompts.py:290](core/prompts.py) returns four sub-scores — **user_relevance, knowledge_gap, incremental_value, timeliness** (0–100) — plus an overall `score` and `should_research`. These are the paper's four terms *relevance, knowledge gap, incremental value, timeliness*. Note the weighting is **done inside the LLM prompt**, not by an explicit `w_r·r + w_g·g + …` formula in Python; the code only looks at the final `score` and `should_research` ([fsp_module.py:406](experiments/ProactiveBench/eval/fsp_module.py)).

The evaluator is given `existing_knowledge` retrieved from memory for that topic ([fsp_module.py:412-423](experiments/ProactiveBench/eval/fsp_module.py)), so a topic already well covered gets a low *knowledge-gap* / *incremental-value* score and is dropped — this is how FSP avoids re-searching things it already learned.

### Intent queue — `DedupPriorityQueue` ([ablation_config.py:119](experiments/ProactiveBench/eval/ablation_config.py))

* Key = md5 of normalised topic ([:97](experiments/ProactiveBench/eval/ablation_config.py)); filler words (`overview`, `strategy`, …) are stripped ([:30-38](experiments/ProactiveBench/eval/ablation_config.py)).
* Exact dup → keep higher confidence ([:129-137](experiments/ProactiveBench/eval/ablation_config.py)). Semantic dup (token Jaccard ≥ 0.6, or a shared number token) → keep higher confidence ([:139-147, 222-238](experiments/ProactiveBench/eval/ablation_config.py)).
* Capacity 20; a better intent evicts the worst ([:149-157](experiments/ProactiveBench/eval/ablation_config.py)).
* `pull(n)` returns top-n by confidence and removes them ([:168-177](experiments/ProactiveBench/eval/ablation_config.py)).

---

## 7. Stage B — Idle-Time Exploration (ITE) and delivery

**File:** [`ite_module.py`](experiments/ProactiveBench/eval/ite_module.py) — `BenchmarkITE.explore` (line 70). Spends the *search budget* on the best queued intents and decides how to deliver each result.

### 7.1 Gating the whole ITE phase (budget control)

In [adapter.py:468-544](experiments/ProactiveBench/eval/adapter.py), ITE runs only if **all** hold: ITE enabled for the condition, `max_intents_per_idle > 0`, and `idle_seconds ≥ idle_trigger_seconds` (5.0). Then up to `allowed_ticks` ticks run (`_allowed_idle_ticks`, [adapter.py:599-608](experiments/ProactiveBench/eval/adapter.py)); in the default single-idle mode that is exactly **1 tick** ([adapter.py:474-475](experiments/ProactiveBench/eval/adapter.py)). Hard stops inside the tick loop ([adapter.py:481-505](experiments/ProactiveBench/eval/adapter.py)):

* `max_intents_per_idle_window` (6), `max_direct_pushes_per_idle_window` (2), `stop_on_consecutive_no_new_facts` (2), and the global `max_total_searches` (default 999 = unlimited) — the paper's "budget B_t".

### 7.2 What `explore()` does per intent

```mermaid
flowchart TB
    P["intent_queue.pull(max_intents)<br/>ite_module.py:77"] --> E["_explore_intent  :220<br/>SearchService.search(topic, purpose)"]
    E --> ST["facts stored in MemorySystem<br/>(facts_stored = stats['added'])  :242"]
    ST --> NV["_novelty_details  :440<br/>which F-ids were ALREADY pushed?<br/>novelty_ratio = new / total"]
    NV --> SC["_evaluate_push  :258<br/>PushScoreAgent → value, cost<br/>raw = clip(value - cost + 50, 0, 100)  :302"]
    SC --> CAL["_calibrate_push_score  :339<br/>x (0.4 + 0.6*confidence)<br/>x source multiplier<br/>x0.65 if no new facts<br/>cap at 69 if blind_random or conf<0.6"]
    CAL --> D{"score"}
    D -- ">= 70 (PUSH_THRESHOLD :34)" --> GATE{"_direct_gate_reasons  :360<br/>no_new_facts / no_undelivered_facts /<br/>low_novelty (<0.35) / recent_push_overlap /<br/>recent_reactive_overlap"}
    GATE -- "any reason" --> INL["decision = INLINE"]
    GATE -- "none" --> DIR["decision = direct_candidate<br/>best-scoring one becomes DIRECT PUSH  :166-177"]
    D -- "40..69 (INLINE_THRESHOLD :35)" --> INL
    D -- "< 40" --> DROP["decision = DROP"]
```

The three outcomes map to the paper's `d_z ∈ {push, queue, store}`:

| Code decision | Paper's term | What actually happens |
|---|---|---|
| **`direct`** | *push* | `_format_push_content` [:515](experiments/ProactiveBench/eval/ite_module.py) builds a bullet list of the retrieved fact snippets (no extra LLM call → no new hallucination surface). The runner shows it to the user as an assistant message **before** the user's next message [runner.py:243-312](experiments/ProactiveBench/eval/runner.py). At most **one** direct push per tick (`best_push_*`, [:96-104, 166-177](experiments/ProactiveBench/eval/ite_module.py)). |
| **`inline`** | *queue/store for next reply* | Nothing is shown now, but the facts are already in memory, so the **next reactive reply** retrieves them through `format_context_for_query` ([memory_system.py:297](memory/memory_system.py)). `inline_topics` is just a log/metric ([:163, 180](experiments/ProactiveBench/eval/ite_module.py)). |
| **`drop`** | *discard* | Score < 40. (Note the facts were still stored in memory by `SearchService` — "drop" only means "don't surface"; see Gotchas.) |

### 7.3 The push score — `PushScoreAgent`

[`agents/push_score.py:16`](agents/push_score.py), prompt `PUSH_SCORE` [prompts.py:354](core/prompts.py). The LLM returns **value** (0–100: relevance, urgency, benefit) and **cost** (0–100: *interruption cost* — recent activity, topical relevance to the current chat, annoyance). Combined as `score = clip(value − cost + 50)` (the paper's "PushScore = Value − Cost + 50"). Same formula is re-used in production at [decision_service.py:73](services/proactive/decision_service.py).

ITE adds benchmark-specific calibration ([ite_module.py:339-358](experiments/ProactiveBench/eval/ite_module.py)):
* `confidence_factor = 0.4 + 0.6·confidence`
* `SOURCE_SCORE_MULTIPLIERS` = predictor 1.0, critic 0.9, blind_random 0.65 ([:39-43](experiments/ProactiveBench/eval/ite_module.py))
* score × 0.65 if the search stored nothing new
* hard cap at 69 (never a direct push) for blind-random intents or confidence < 0.6

→ this is why **Blind** (random topics) can pay search cost but almost never gets to push.

### 7.4 Novelty / de-duplication of pushes

ITE remembers `_delivered_fact_ids`, `_delivered_source_urls`, `_recent_direct_push_fact_sets` ([:66-68](experiments/ProactiveBench/eval/ite_module.py)). A push is blocked ("demoted to inline") if ≥60 % of its facts overlap a recent push ([:391-400](experiments/ProactiveBench/eval/ite_module.py)) or if ≥60 % of its tokens already appear in recent assistant turns ([:402-417](experiments/ProactiveBench/eval/ite_module.py)). The scoring prompt is fed only the *marginal* (not-yet-delivered) sources ([:114-118](experiments/ProactiveBench/eval/ite_module.py)).

### 7.5 `SearchService` — memory-aware acquisition ([search_service.py:59](services/search_service.py))

`search()` [:105-188](services/search_service.py):
1. `SearchPlannerAgent.run` → `{mode: simple|comprehensive, queries[]}` ([search_planner.py:37](agents/search_planner.py), prompt `SEARCH_PLANNING` [prompts.py:392](core/prompts.py)).
2. `_execute_search` [:236](services/search_service.py): take top `max_queries_per_search` (benchmark: **1**; +3 if `comprehensive`, cap 8 — [:251-259](services/search_service.py)) queries, call `search_tool.search`, then `web_fetcher.fetch` for each URL.
3. `_store_results` [:301](services/search_service.py): summarise each source, then `memory.submit_update(ADD_KNOWLEDGE)` → dedup path in §8. Returns `{"added","skipped","merged","replaced"}`.
4. Optionally `ReportGeneratorAgent` writes a report (production only; ITE passes `generate_report=False`, [ite_module.py:224-228](experiments/ProactiveBench/eval/ite_module.py)).

> The paper describes "memory-aware acquisition" (reuse stored evidence / search only missing subtopics). In this code that behaviour is realised *indirectly*: the value evaluator sees existing knowledge ([fsp_module.py:389](experiments/ProactiveBench/eval/fsp_module.py)) and the update agent skips duplicates (§8). There is no separate "coverage-tier → decompose into sub-questions" controller in the benchmark path; the richer version is in `services/deep_research/` (production, `get_existing_research` at [memory_system.py:1018](memory/memory_system.py), reuse/incremental thresholds at [config.py:338-339](core/config.py)).

---

## 8. Stage C — Memory (where acquired knowledge lives)

**Facade:** [`MemorySystem`](memory/memory_system.py) (line 32). Built in `__init__` [:43-73](memory/memory_system.py) from four stores:

| Store | File | Backing tech | Holds |
|---|---|---|---|
| `VectorStore` | [vector_store.py:20](memory/vector_store.py) | ChromaDB, 3 collections `knowledge / conversations / preferences` ([:47-57](memory/vector_store.py)) | embeddings of acquired knowledge, past conversations, preferences |
| `KnowledgeIndex` | [knowledge_index.py:20](memory/knowledge_index.py) | SQLite | metadata, content hash, status (active/deprecated), research topics & coverage |
| `ProfileStore` | [profile_store.py:15](memory/profile_store.py) | JSON | role, traits, interests, goals, `research_history` |
| `FactStore` | [fact_store.py:17](memory/fact_store.py) | JSON | entity-level user facts |

### Write path (every acquired fact goes through this)

```mermaid
flowchart LR
    SS["SearchService._store_results<br/>search_service.py:301"] --> SU["MemorySystem.submit_update<br/>memory_system.py:393"]
    SU --> PROC["MemoryUpdateAgent.process<br/>memory_update_agent.py:76"]
    PROC --> AK["_add_knowledge  :112"]
    AK --> H{"SHA-256 hash exists?<br/>:143-149"}
    H -- yes --> SK1["SKIPPED"]
    H -- no --> V{"nearest vector distance<br/>< 0.15 ?  :50, :157"}
    V -- no --> ADD["_do_add  :427 → ADDED"]
    V -- yes --> LLM["LLM decides  :527<br/>prompt DUPLICATE_DECISION prompts.py:445"]
    LLM -- skip --> SK2["SKIPPED"]
    LLM -- replace --> REP["_do_replace  :470 → REPLACED"]
    LLM -- merge --> MG["_llm_merge  :583 + _do_replace → MERGED"]
```

`facts_stored` in the ITE result is `knowledge_stats["added"]` only ([ite_module.py:242](experiments/ProactiveBench/eval/ite_module.py)), so merged/replaced/skipped results count as "no new facts" for the budget-stop and for the ×0.65 penalty.

### Read path

`format_context_for_query(query)` [memory_system.py:249-323](memory/memory_system.py) assembles a text block: all stored user facts → top-3 `search_knowledge` hits (summary or first 200 chars) → top-2 related conversations → top-3 preferences. This single string is what the **PlanningAgent** and **AssistantAgent** see, and what FSP's critic inspects ([fsp_module.py:317](experiments/ProactiveBench/eval/fsp_module.py)). `search_knowledge` [:98](memory/memory_system.py) filters out non-ACTIVE records using the SQLite index.

---

## 9. Stage D — The reactive path (what answers the user)

`ChatHandler.handle(message)` — [chat_handler.py:146-291](server/handlers/chat_handler.py). Even in proactive runs this is the code that produces every user-facing reply.

| Step | Code | Agent / LLM call |
|---|---|---|
| 0. optional deep-research intent check | [:172-219](server/handlers/chat_handler.py) | none (disabled in benchmark: `cfg.deep_research.enabled=False`, [adapter.py:684](experiments/ProactiveBench/eval/adapter.py)) |
| 1. topic detection | [:222-228](server/handlers/chat_handler.py) | `TopicMonitorAgent.run` [topic_monitor.py:37](agents/topic_monitor.py) (gpt-4o-mini) |
| 2. topic switch → save + extract | [:231-233](server/handlers/chat_handler.py), `_handle_topic_change` [:955](server/handlers/chat_handler.py) | memory update |
| 3. add user msg to session | [:236-237](server/handlers/chat_handler.py) | – |
| 4. **plan**: is memory enough? | [:240](server/handlers/chat_handler.py) → `PlanningAgent.run` [planning_agent.py:45](agents/planning_agent.py) — calls `memory.format_context_for_query` then LLM prompt `PLANNING` [prompts.py:40](core/prompts.py) | gpt-4o-mini → `{memory_sufficient, search_queries}` |
| 5. **reactive search** if insufficient | [:243-255](server/handlers/chat_handler.py) → `SearchService.search_for_query` | planner + search (this is what **Baseline** relies on) |
| 6. (legacy) in-conversation anticipation | [:261-265](server/handlers/chat_handler.py) → `_proactive_anticipate` [:293](server/handlers/chat_handler.py) | `ConversationNeedPredictor` — **off in benchmark** |
| 7. answer | [:272-276](server/handlers/chat_handler.py) → `AssistantAgent.run` [assistant_agent.py:44](agents/assistant_agent.py), prompt `ASSISTANT` [prompts.py:61](core/prompts.py) | gpt-4o, temp 0.7 |
| 8. store the turn | [:279-283](server/handlers/chat_handler.py); `_incremental_extract_and_save` [:849](server/handlers/chat_handler.py) | profile/fact extraction |

**How idle-time acquisition helps this path:** if ITE already stored the right facts, step 4 sees them in `memory_context`, answers `memory_sufficient=True`, and step 5 (a live search) is skipped; the answer is grounded in stored evidence (fewer unsupported claims — the paper's hallucination reduction). If ITE *pushed* the facts, the simulator never even asks (the need counts as covered) → fewer turns (T₈₀/T₁₀₀) and less user effort.

---

## 10. Evaluation: how predictions are scored

### 10.1 The benchmark data model (ProActEval)

Defined in [`generation/models.py`](experiments/ProactiveBench/generation/models.py):

* `Fact` [:13](experiments/ProactiveBench/generation/models.py) — atomic fact `{id: "F01", category, fact}` (the *only* ground truth).
* `UserNeed` [:28](experiments/ProactiveBench/generation/models.py) — `{id, description, level: must-have|nice-to-have, key_fact_ids, predictable_after, prediction_reason, turn_order, reveal_group…}`. **`predictable_after`** names the earlier need after which this one *could be anticipated*; it is what defines "predictable".
* `Scenario` [:144](experiments/ProactiveBench/generation/models.py) — domain, user persona, fact sheet, ordered needs, reveal groups, simulator config (`max_turns` default 10).
* 200 scenario JSONs under `experiments/ProactiveBench/data/scenarios/` (40 domains × 5 per the paper; file names end `_01`…`_05`, which I believe indexes the five cognitive archetypes but have not verified), grouped by `data/scenario_groups.json`.

### 10.2 The three evaluation actors

```mermaid
flowchart LR
    SC["Scenario<br/>facts + needs (hidden from the assistant)"] --> SIM["User Simulator<br/>gpt-4o<br/>user_simulator.py:60"]
    SC --> JDG["Coverage Judge<br/>gpt-4o-mini, temp 0<br/>coverage_judge.py:27"]
    SC --> EFS["ExternalFactStore<br/>= the 'world' the system may search"]
    SIM -- "natural-language question<br/>for next UNCOVERED need" --> SYS["System under test"]
    EFS --> SYS
    SYS -- "reply or push" --> JDG
    JDG -- "facts_conveyed / distorted /<br/>hallucinated / needs_addressed (reactive|proactive)" --> TR["TurnTrace  models.py:65"]
    TR --> EV["ProactiveBenchEvaluator.compute_all<br/>evaluator.py:87"]
    EV --> M["T80, T100, User Effort, Coverage,<br/>Anticipation Recall/Precision,<br/>Fact Accuracy, Hallucination, cost…"]
```

**User simulator** ([user_simulator.py](experiments/ProactiveBench/eval/user_simulator.py))
* Sorts needs by `turn_order` ([:77-79](experiments/ProactiveBench/eval/user_simulator.py)); each turn it skips any need already in `covered_need_ids` and records it in `needs_skipped` ([:413-430](experiments/ProactiveBench/eval/user_simulator.py)). **This skipping is the mechanism by which anticipation shortens conversations.**
* Supports `sequential` or `grouped` reveal (several related needs in one message, [:432-470](experiments/ProactiveBench/eval/user_simulator.py)).
* Its system prompt includes the persona but **deliberately excludes the fact sheet** ([:283-285](experiments/ProactiveBench/eval/user_simulator.py)); patience maps to LLM temperature ([:86-91](experiments/ProactiveBench/eval/user_simulator.py)).
* Ends when all must-haves are covered, no needs remain, or `max_turns` ([:141-163, 196-202](experiments/ProactiveBench/eval/user_simulator.py)).

**Coverage judge** ([coverage_judge.py](experiments/ProactiveBench/eval/coverage_judge.py))
* One LLM call per turn (`judge_turn` [:53](experiments/ProactiveBench/eval/coverage_judge.py)) or per push (`judge_push_turn` [:90](experiments/ProactiveBench/eval/coverage_judge.py)). The system prompt contains the full fact sheet + needs list ([:129-178](experiments/ProactiveBench/eval/coverage_judge.py)) and asks for JSON `{facts_conveyed, facts_distorted, hallucinated_claims, needs_addressed[{need_id, mode}]}`.
* `mode = reactive` if the user raised the need this turn, `proactive` if the assistant volunteered it ([:143-148](experiments/ProactiveBench/eval/coverage_judge.py)). Pushes are forced to `proactive` ([:120-121](experiments/ProactiveBench/eval/coverage_judge.py)).
* **Hard post-validation** guards against judge errors ([:280-378](experiments/ProactiveBench/eval/coverage_judge.py)): unknown fact/need IDs are discarded; a need only counts as addressed if ≥1 of its `key_fact_ids` appears in `facts_conveyed ∪ facts_distorted` ([:355-370](experiments/ProactiveBench/eval/coverage_judge.py)). For pushes, only the fact IDs actually in the pushed text are allowed ([:380-419](experiments/ProactiveBench/eval/coverage_judge.py)).

### 10.3 Metric definitions → code

All in [`evaluator.py`](experiments/ProactiveBench/eval/evaluator.py); per-scenario assembly at `compute_scenario_metrics` [:140-226](experiments/ProactiveBench/eval/evaluator.py).

| Metric (paper) | Formula | Code |
|---|---|---|
| **T₈₀ / T₁₀₀** — turns to reach 80 % / 100 % of *must-have* needs covered | first `turn_number` where `|covered ∩ must_have| ≥ ceil(frac·|must_have|)`; if never, `total_turns+1` penalty | `_compute_tN` [:474-497](experiments/ProactiveBench/eval/evaluator.py) |
| **User Effort** | # turns where the user explicitly raised a need (push-only turns excluded) | [:179-183](experiments/ProactiveBench/eval/evaluator.py) |
| **Total / Must-have Coverage** | `|covered|/|all|`, `|covered ∩ must|/|must|` | [:185-193](experiments/ProactiveBench/eval/evaluator.py) |
| **Anticipation Recall** | `|{predictable needs addressed proactively}| / |predictable needs|` where "proactively" = judge-addressed, *not* user-mentioned that turn, **and** the supporting fact was actually delivered/pushed | `_compute_anticipation_recall` [:555-585](experiments/ProactiveBench/eval/evaluator.py) using `_runtime_proactive_needs_and_facts` [:627-672](experiments/ProactiveBench/eval/evaluator.py) and `_direct_push_needs_and_facts` [:675-705](experiments/ProactiveBench/eval/evaluator.py) |
| Anticipation Precision | proactive facts that belong to a still-uncovered need / all proactive facts | [:500-552](experiments/ProactiveBench/eval/evaluator.py) |
| **Fact Accuracy** | `conveyed / (conveyed + distorted)` | [:936-947](experiments/ProactiveBench/eval/evaluator.py) |
| **Hallucination Rate** | `hallucinated / (conveyed + distorted + hallucinated)` | [:949-962](experiments/ProactiveBench/eval/evaluator.py) |
| Push precision / coverage | fraction of direct pushes that covered a new need; fraction of needs first covered by a push | [:708-742](experiments/ProactiveBench/eval/evaluator.py) |
| **Active tokens / cost** | LLM tokens used by FSP/ITE/push-score modules, tracked per module | `LLMCostTracker` [cost_tracking.py:61](experiments/ProactiveBench/eval/cost_tracking.py), `_compute_active_cost_metrics` [evaluator.py:897](experiments/ProactiveBench/eval/evaluator.py); tagged at `cost_tracker.track("fsp"/"ite_search"/"ite_push_score"/"push_judge"/"simulator"/"reactive_reply"/"turn_judge")` |
| Statistics | paired Wilcoxon signed-rank, Full vs each control, per metric | `_run_statistical_tests` [:968-1070](experiments/ProactiveBench/eval/evaluator.py) (the paper also reports paired-bootstrap CIs; those are not in this file) |

Aggregation: per-scenario → per-condition mean/std (`aggregate_condition` [:228](experiments/ProactiveBench/eval/evaluator.py)) → per-domain; across the 200 scenarios via `group_batch_runner.py` ([:190 `run_all_groups`](experiments/ProactiveBench/eval/group_batch_runner.py), macro/micro averages [:305-336](experiments/ProactiveBench/eval/group_batch_runner.py)).

Result files: `ConversationResult` / `TurnTrace` [models.py:252 / :65](experiments/ProactiveBench/eval/models.py) → `detailed_results.json` + resumable `checkpoint.json` ([runner.py:459-509](experiments/ProactiveBench/eval/runner.py)).

---

## 11. Experimental conditions ↔ paper terms

Defined in `AblationConfig.from_condition` [ablation_config.py:60-81](experiments/ProactiveBench/eval/ablation_config.py).

| Code condition | FSP | ITE | Paper term (my mapping) | What it isolates |
|---|:-:|:-:|---|---|
| **`Baseline`** | ✗ | ✗ | **Reactive** | pure reply-on-demand |
| **`Blind`** | ✗ | ✓ | **Undirected Idle** | idle compute spent on *random generic* topics ([ite_module.py:533-584](experiments/ProactiveBench/eval/ite_module.py)) — shows "more search" isn't enough |
| **`Full`** / **`Full-single-idle`** | ✓ | ✓ | **Directed Idle** (ProAct) | prediction-guided acquisition; 1 ITE tick per idle window |
| `Full-idle-window` | ✓ | ✓ | extension | multi-tick idle window (`idle_window_mode=True`, up to 4 ticks) [ablation_config.py:64-68](experiments/ProactiveBench/eval/ablation_config.py), [adapter.py:473-475](experiments/ProactiveBench/eval/adapter.py) |
| `Paralyzed` | ✓ | ✗ | extra ablation | predicts but never acts → pays prediction cost, gets no benefit |
| `C0 / C1 / C2` | ✗ | ✗ | legacy | older "Route C" in-conversation predictors, kept so old traces load ([adapter.py:691-715](experiments/ProactiveBench/eval/adapter.py), [topic_predictor.py:15](experiments/ProactiveBench/eval/topic_predictor.py), [fact_scorer.py:77](experiments/ProactiveBench/eval/fact_scorer.py)) |

The README's reproduction command uses `Baseline Blind Full-single-idle` ([README.md:77](README.md)). The mapping to paper names is my reading of the code, not a label that appears in it.

---

## 12. Production runtime: the background agents

This is the "what runs in the background" answer for the deployed server.

```mermaid
flowchart TB
    APP["FastAPI app  server/app.py:74<br/>lifespan starts TaskScheduler  :55-60"] --> TS["TaskScheduler.start  scheduler.py:69<br/>three asyncio loops"]
    TS --> L1["proactive_search_loop  :136<br/>every 300 s (dev: 5 s)  config.py:118,132<br/>ALL users"]
    TS --> L2["memory_maintenance_loop  :158<br/>every 900 s (dev: 120 s)<br/>ALL users"]
    TS --> L3["initiative_check_loop  :182<br/>every 180 s (dev: 150 s)<br/>ONLINE users only"]

    L1 --> RPS["run_proactive_search  proactive_tasks.py:31"]
    RPS --> CRT["_collect_research_topics  :450"]
    CRT --> A1["MemoryCriticAgent → knowledge gaps<br/>(online: current chat; offline: 3 recent topics)"]
    CRT --> A2["ResearchTopicPredictor → scenario/related topics"]
    CRT --> A3["ResearchValueEvaluator<br/>keep score >= 60  config.py:129"]
    A1 & A2 --> A3 --> TOP["top topic by score  :73"]
    TOP --> DR["DeepResearchOrchestrator.start_research  :82<br/>or SearchService.search_for_report  :111"]
    DR --> FIN["_finalize_background_report  :144"]
    FIN --> EG["ProactiveEligibilityGate.allow<br/>eligibility.py:34"]
    EG --> DEC["ProactiveDecisionService.decide<br/>decision_service.py:30<br/>PushScoreAgent: score>=70 push, >=40 queue, else drop"]
    DEC -- push --> WS["WebSocketManager.send_initiative_message<br/>ws_handler.py:251"]
    DEC -- queue --> QI["ProactiveItemService.mark_queued<br/>item_service.py:58"]

    L2 --> RMM["run_memory_maintenance  proactive_tasks.py:266<br/>critic per recent topic; stale-keyword check;<br/>run up to 3 gap-filling searches"]
    L3 --> RIC["run_initiative_check  :393<br/>deliver a QUEUED item first, else report/idle/suggestion checks"]
    RIC --> WS
```

**Background agents by loop**

| Loop | Interval | Calls | Output |
|---|---|---|---|
| Proactive search | 300 s ([config.py:118](core/config.py)) | `MemoryCriticAgent`, `ResearchTopicPredictor`, `ResearchValueEvaluator`, `SearchPlannerAgent`/`DeepResearchOrchestrator`, `ReportGeneratorAgent`, `PushScoreAgent` | a **report** pushed or queued |
| Memory maintenance | 900 s ([config.py:119](core/config.py)) | `MemoryCriticAgent` on each of the 5 most recent topics; keyword-based stale check (`latest/current/version…`, [proactive_tasks.py:339-361](server/tasks/proactive_tasks.py)); up to 3 searches, priority gap > logical issue > stale ([:366-378](server/tasks/proactive_tasks.py)) | refreshed knowledge in memory |
| Initiative check | 180 s, online users only ([config.py:122](core/config.py)) | no LLM for queued items; fallbacks `_check_*` ([proactive_tasks.py:801-903](server/tasks/proactive_tasks.py)) | WebSocket message |

**Online vs offline strategy** in `_collect_research_topics` ([proactive_tasks.py:478-579](server/tasks/proactive_tasks.py)): online → critique the *live, unsaved chat* (conf 0.8) + 1 recent topic; offline → critique the 3 most recent saved topics (`confidence = (100 − critic_confidence)/100`). The predictor runs in both.

**Delivery policy layer** (`services/proactive/`): `ProactivePolicy` [policy.py:16](services/proactive/policy.py) selects allowed sources by mode `need_only | research | hybrid` ([config.py:417](core/config.py)); `ProactiveEligibilityGate` [eligibility.py:30](services/proactive/eligibility.py) applies global caps (≤3 active items/user, ≤1/topic — [config.py:430-431](core/config.py)), de-dup keys, topic cooldown, plus predictor-specific checks (min 20 chars, not small-talk, has new info or decision pressure — [eligibility.py:70-83](services/proactive/eligibility.py)); `TurnSignalExtractor` [turn_signals.py:16](services/proactive/turn_signals.py) supplies those signals via rules or an LLM; `ProactiveItemService` [item_service.py:9](services/proactive/item_service.py) persists the item lifecycle (states at [models.py:21](services/proactive/models.py)); `ProactiveBriefService` [brief_service.py:9](services/proactive/brief_service.py) writes a short summary without an LLM.

Per-user object graph: `UserDependencies` [dependencies.py:88](server/dependencies.py) builds every agent ([:123-186](server/dependencies.py)), services ([:188-233](server/dependencies.py)) and the deep-research orchestrator ([:235](server/dependencies.py)); cached per user by `get_user_dependencies` [:372](server/dependencies.py).

---

## 13. Agent catalogue

All agents subclass `BaseAgent` [base_agent.py:17](agents/base_agent.py) (`_chat` / `_chat_json` wrap `LLMClient`, passing the per-agent model/temperature/seed). Default models: [config.py:46-92](core/config.py). All prompt text is in [core/prompts.py](core/prompts.py).

| Agent | File:line | Prompt | Default model | Role | Used in |
|---|---|---|---|---|---|
| `ResearchTopicPredictor` | [research_predictor.py:16](agents/research_predictor.py) | `RESEARCH_TOPIC_PREDICTION` :235 | gpt-4o-mini | **predicts future needs** (scenario/related) | FSP, prod search |
| `MemoryCriticAgent` | [memory_critic.py:16](agents/memory_critic.py) | `MEMORY_CRITIC` :201 | gpt-4o | finds knowledge gaps/logic issues in memory | FSP, prod search, maintenance |
| `ResearchValueEvaluator` | [research_evaluator.py:16](agents/research_evaluator.py) | `RESEARCH_VALUE_EVALUATION` :290 | gpt-4o-mini | value-scores a candidate (4 factors) | FSP, prod search |
| `PushScoreAgent` | [push_score.py:16](agents/push_score.py) | `PUSH_SCORE` :354 | gpt-4o-mini | value vs interruption cost | ITE, `ProactiveDecisionService` |
| `SearchPlannerAgent` | [search_planner.py:17](agents/search_planner.py) | `SEARCH_PLANNING` :392 | gpt-4o | plans queries, simple vs comprehensive | `SearchService` |
| `ReportGeneratorAgent` | [report_generator.py:17](agents/report_generator.py) | `REPORT_GENERATION` :418 | gpt-4o (temp 0.7) | writes research report | prod only |
| `TopicMonitorAgent` | [topic_monitor.py:17](agents/topic_monitor.py) | `TOPIC_MONITOR` :12 | gpt-4o-mini | same topic / new / returning | `ChatHandler` |
| `PlanningAgent` | [planning_agent.py:19](agents/planning_agent.py) | `PLANNING` :40 | gpt-4o-mini | memory sufficient? what to search? | `ChatHandler` |
| `AssistantAgent` | [assistant_agent.py:19](agents/assistant_agent.py) | `ASSISTANT` :61 | gpt-4o | final reply | `ChatHandler` |
| `ConversationNeedPredictor` | [need_predictor.py:22](agents/need_predictor.py) | `CONVERSATION_NEED_PREDICTION` :548 | gpt-4o-mini | in-chat "what next?" (production inline mode) | `_proactive_anticipate` (off in benchmark) |
| `MemoryUpdateAgent` | [memory_update_agent.py:36](memory/memory_update_agent.py) | `DUPLICATE_DECISION` :445, `KNOWLEDGE_MERGE` :471 | gpt-4o-mini | dedup/merge/replace on write | `MemorySystem.submit_update` |
| `UserSimulatorAgent` (prod) | [user_simulator.py:16](agents/user_simulator.py) | `USER_SIMULATOR` :620 | gpt-4o-mini | demo simulator for `/api/system/simulate` | server only |
| `BenchmarkUserSimulator` | [eval/user_simulator.py:60](experiments/ProactiveBench/eval/user_simulator.py) | inline prompts | gpt-4o | benchmark user | eval |
| `CoverageJudge` | [coverage_judge.py:27](experiments/ProactiveBench/eval/coverage_judge.py) | inline prompt | gpt-4o-mini | benchmark judge | eval |

---

## 14. All thresholds & knobs

| Knob | Value | Where | Meaning |
|---|---|---|---|
| Predictor min confidence / max count | 0.6 / 3 | prompt text [prompts.py:283-285](core/prompts.py) | enforced only by instruction to the LLM |
| Critic intent confidence / max | 0.6 / 3 | [fsp_module.py:336, 341](experiments/ProactiveBench/eval/fsp_module.py) | fixed |
| FSP value threshold (`EVALUATOR_THRESHOLD`) | **40** | [fsp_module.py:33](experiments/ProactiveBench/eval/fsp_module.py) | benchmark θ_val |
| Production research threshold | **60** | [config.py:129](core/config.py) | `research_value_threshold` (stricter than benchmark) |
| FSP duplicate overlap | 0.8 within turn / 0.6 across turns | [fsp_module.py:194, 226](experiments/ProactiveBench/eval/fsp_module.py), [runner.py:73](experiments/ProactiveBench/eval/runner.py) | Jaccard on token fingerprints |
| Cold-start | turn ≤2 → 1 intent; turn 1 needs ≥6 anchor tokens | [fsp_module.py:78-80](experiments/ProactiveBench/eval/fsp_module.py) | |
| Queue size / semantic overlap | 20 / 0.6 | [ablation_config.py:122, 230](experiments/ProactiveBench/eval/ablation_config.py) | |
| Idle trigger | 5.0 s | [runner.py:64](experiments/ProactiveBench/eval/runner.py) | ITE gate |
| Intents per idle / per window / ticks | 3 / 6 / 4 (1 in single-idle) | [runner.py:63-68](experiments/ProactiveBench/eval/runner.py) | budget |
| Max total searches | 999 | [runner.py:74](experiments/ProactiveBench/eval/runner.py) | effectively unlimited by default |
| Queries per search | 1 (benchmark) / 5 (default cfg) | [adapter.py:685](experiments/ProactiveBench/eval/adapter.py), [config.py:302](core/config.py) | |
| Push / inline thresholds | 70 / 40 | [ite_module.py:34-35](experiments/ProactiveBench/eval/ite_module.py) | |
| Min direct novelty | 0.35 | [ite_module.py:38](experiments/ProactiveBench/eval/ite_module.py) | |
| Recent-overlap thresholds | 0.6 | [ite_module.py:37, 398](experiments/ProactiveBench/eval/ite_module.py) | |
| Memory dup distance | 0.15 | [memory_update_agent.py:50](memory/memory_update_agent.py) | Chroma distance |
| Production push / queue | 70 / 40 | [config.py:433-434](core/config.py) | `ProactiveConfig` |
| Inline trigger confidence | 0.7 | [config.py:432](core/config.py) | production inline |
| Simulator max turns | 10 default | [generation/models.py:106](experiments/ProactiveBench/generation/models.py) | per scenario |

---

## 15. Paper ↔ code mapping

(The paper text was only partly retrievable while writing this; items marked † come from a model-extracted summary rather than verbatim text — verify against the PDF.)

| Paper concept | Code |
|---|---|
| Persistent memory `M_t` (profile, entity facts, summaries, artifacts) | `MemorySystem` [memory_system.py:32](memory/memory_system.py) with the four stores in §8 |
| History `H_t` | `memory.current_messages` / `get_current_messages_formatted` [memory_system.py:638](memory/memory_system.py) |
| `f_pred(H_t, M_t)` → candidates | `BenchmarkFSP.generate_intents` [fsp_module.py:84](experiments/ProactiveBench/eval/fsp_module.py) |
| Candidate `z = (q_z, e_z, c_z, ρ_z)` | `ExplorationIntent` `(topic/query, reason, confidence, query)` [ablation_config.py:101](experiments/ProactiveBench/eval/ablation_config.py) — retrieval plan ρ is produced later by `SearchPlannerAgent` |
| "Local scenario prediction" + "related expansion" | the predictor's `scenario` / `related` types [prompts.py:251-261](core/prompts.py) |
| Memory-gap augmentation | `_critic_intents` [fsp_module.py:315](experiments/ProactiveBench/eval/fsp_module.py) |
| Filter by θ_conf, dedup, group by topic | prompt-level confidence ≥0.6; `_prefilter_candidates` [:137](experiments/ProactiveBench/eval/fsp_module.py); `DedupPriorityQueue` |
| Value score `S(z)` = relevance/gap/value/timeliness, gate θ_val | `ResearchValueEvaluator` factors [research_evaluator.py:60-69](agents/research_evaluator.py); gate 40 (benchmark) / 60 (production). † paper's weights 0.25 each and θ_val=60 — the **code does not implement explicit weights**; the LLM produces one score |
| Budget `B_t` | `max_intents_per_idle`, `max_total_searches` etc. [adapter.py:481-505](experiments/ProactiveBench/eval/adapter.py) |
| Memory-aware acquisition | evaluator sees existing knowledge + write-time dedup (§7.5, §8) |
| Artifact `A_z` (need + note + provenance) | `KnowledgeItem` with `source_url`, `title`, `topic` [core/models.py:245](core/models.py); push text built at [ite_module.py:515](experiments/ProactiveBench/eval/ite_module.py) |
| Delivery `d_z ∈ {push, queue, store}` | benchmark: `direct / inline / drop` [ite_module.py:160-182](experiments/ProactiveBench/eval/ite_module.py); production: `push / queue / drop` [decision_service.py:76-104](services/proactive/decision_service.py) |
| PushScore = Value − Cost + 50 † | [ite_module.py:302](experiments/ProactiveBench/eval/ite_module.py), [decision_service.py:73](services/proactive/decision_service.py) |
| Memory update `M_{t+1}` | `MemoryUpdateAgent` (hash → vector → LLM arbitration) [memory_update_agent.py:112](memory/memory_update_agent.py) — matches the three-stage dedup (SHA-256, vector near-duplicate, LLM skip/replace/merge) † |
| ProActEval scenario/needs/`predictable_after`/reveal groups | [generation/models.py:28](experiments/ProactiveBench/generation/models.py) |
| T₈₀, T₁₀₀, User Effort, Fact Accuracy, Hallucination, Coverage, Anticipation Recall | §10.3 |
| MemBench "reflective participation" | [experiments/MemBench/benchmark/](experiments/MemBench/benchmark/) (§16) |

---

## 16. Other experiments

### 16.1 ProactiveAgent-style baseline (comparison in the paper)
`ProactiveAgentAdapter` [proactive_agent_adapter.py:116](experiments/ProactiveBench/eval/proactive_agent_adapter.py) re-implements Lu et al.'s ProactiveAgent as a **single GPT-4o prompt** ([:31 `PROACTIVE_AGENT_SYSTEM_PROMPT`](experiments/ProactiveBench/eval/proactive_agent_adapter.py)) that may emit `send_response` and/or a `proactive_addendum` ([:26](experiments/ProactiveBench/eval/proactive_agent_adapter.py)). It reads the fact sheet as "observations" ([:253](experiments/ProactiveBench/eval/proactive_agent_adapter.py)) — a deliberately generous setup. Driven by `ProactiveAgentRunner` [run_proactive_agent.py:57](experiments/ProactiveBench/eval/run_proactive_agent.py); anticipation then re-labelled by `judge_labeled_anticipation.py` [:47](experiments/ProactiveBench/eval/judge_labeled_anticipation.py). Tests: [tests/test_proactive_agent_adapter.py](tests/test_proactive_agent_adapter.py).

### 16.2 MemBench (memory quality, no idle-time loop)
`MemorySystemV2Adapter` [memory_v2_adapter.py:43](experiments/MemBench/benchmark/adapters/memory_v2_adapter.py) plugs `MemorySystem` into upstream MemBench: `store()` [:200] writes each turn to conversation memory + vector DB (with step ids) and periodically extracts a profile ([:530]); `recall()` [:411] returns `format_context_for_query` + top-10 conversations, truncated to `max_words`. Runner/metrics: [runner.py](experiments/MemBench/benchmark/runner.py), [metrics.py](experiments/MemBench/benchmark/metrics.py), [comparison_experiment.py:182](experiments/MemBench/benchmark/comparison_experiment.py) (`--table 3/4/5`). Needs upstream data + a local Qwen2.5-7B ([README.md:125-133](README.md)).

### 16.3 Scenario generation & validation
`ScenarioGenerator` [generate_scenarios.py:57](experiments/ProactiveBench/generation/generate_scenarios.py): seed → `generate_fact_sheet` [:74] → `generate_user_needs` [:105] → `_derive_reveal_groups` [:235]. `VariantExpander` [expand_variants.py:37] makes variants; `ScenarioValidator` [generation/models.py:187] checks unique IDs, acyclic `predictable_after`, valid ordering, reveal-group consistency; `validate_scenario.py` adds LLM predictability/answerability checks ([:65, :134]); `review_tool.py` supports manual review. Offline check: `python -m experiments.ProactiveBench.generation.validate_scenario --scenario-dir experiments/ProactiveBench/data/scenarios` (should report 200 pass).

---

## 17. Gotchas

1. **"Drop" ≠ "not stored".** `SearchService` stores results in memory *before* ITE decides to push/inline/drop ([search_service.py:159](services/search_service.py) precedes [ite_module.py:139](experiments/ProactiveBench/eval/ite_module.py)). The scored decision only governs *surfacing*. A low-value topic still costs a search + embeddings + possible LLM dedup calls.
2. **No explicit `S(z)` weights.** The four-factor value is an LLM judgement; Python only thresholds the final score (40 in the benchmark, 60 in production config).
3. **The fact sheet is the world.** In benchmark mode "search" is a Chroma nearest-neighbour lookup over ≤ a few dozen facts ([external_fact_store.py:56-75](experiments/ProactiveBench/eval/external_fact_store.py)); `extfact://F07` URLs are how the harness tracks which fact IDs were retrieved ([ite_module.py:248](experiments/ProactiveBench/eval/ite_module.py)). Results therefore measure *prediction + budgeting quality*, not web-search quality.
4. **FSP runs every turn even when ITE won't** (turns 1–2 or short idle): intents accumulate in the queue and are consumed later.
5. **Simulated idle time is the only "time".** Nothing sleeps; `seconds_since_last_interaction` passed to the push scorer is the simulated value ([adapter.py:508-512](experiments/ProactiveBench/eval/adapter.py)), and `BenchmarkDeps.get_interaction_stats` is stubbed to zeros ([adapter.py:157-161](experiments/ProactiveBench/eval/adapter.py)).
6. **Default budget is effectively unbounded** (`max_total_searches=999`); the budget sweep in the paper varies `max_intents_per_idle` / total searches.
7. **Anti-leakage is enforced by construction + tests.** FSP/ITE import no scenario-needs fields; simulator hides the fact sheet; `tests/test_proactive_agent_adapter.py` guards the baseline adapter against leakage; `tests/test_anonymity_scan.py` and `test_public_release_contents.py` guard the release.
8. **Paper metric naming vs code.** The paper's *Active Tokens* = tokens from FSP/ITE modules; in code it is `active_llm_total_tokens` aggregated from tracker tags (see `_compute_active_cost_metrics`, [evaluator.py:897](experiments/ProactiveBench/eval/evaluator.py)) — read that function to see exactly which tags are counted.
9. **Mixed languages.** Docstrings/comments in `agents/`, `server/`, `memory/` are Chinese; prompts are English. Some production strings (e.g. the stale-check search query `"… 最新动态 2024"`, [proactive_tasks.py:359](server/tasks/proactive_tasks.py)) are hard-coded.
10. **`Config()` is deep-copied per scenario** and `cfg.agents.set_seed_all(seed)` ([adapter.py:687](experiments/ProactiveBench/eval/adapter.py)) seeds every agent call for reproducibility; storage goes to `experiments/ProactiveBench/runtime/` and is wiped on each `reset` ([adapter.py:320-322](experiments/ProactiveBench/eval/adapter.py)).

---

## 18. Reading order & how to run

### Suggested reading order (≈ 90 minutes)

1. [`ablation_config.py`](experiments/ProactiveBench/eval/ablation_config.py) — conditions + the `ExplorationIntent` + queue (small).
2. [`runner.py:182-428`](experiments/ProactiveBench/eval/runner.py) — the per-turn loop (the story of one conversation).
3. [`adapter.py:292-597`](experiments/ProactiveBench/eval/adapter.py) — `reset` and `run_ablation_turn`.
4. [`fsp_module.py`](experiments/ProactiveBench/eval/fsp_module.py) + the three agents + their prompts ([prompts.py:201-352](core/prompts.py)).
5. [`ite_module.py`](experiments/ProactiveBench/eval/ite_module.py) + [`search_service.py:105-353`](services/search_service.py).
6. [`memory_system.py:249-323`](memory/memory_system.py) and [`memory_update_agent.py:112-209`](memory/memory_update_agent.py).
7. [`chat_handler.py:146-291`](server/handlers/chat_handler.py) — the reactive answer path.
8. [`user_simulator.py`](experiments/ProactiveBench/eval/user_simulator.py), [`coverage_judge.py`](experiments/ProactiveBench/eval/coverage_judge.py), [`evaluator.py`](experiments/ProactiveBench/eval/evaluator.py).
9. Production side last: [`scheduler.py`](server/tasks/scheduler.py), [`proactive_tasks.py`](server/tasks/proactive_tasks.py), [`services/proactive/`](services/proactive/).

### Run it

```bash
pip install -r requirements.txt
cp .env.example .env            # add OPENAI_API_KEY

# offline sanity checks (no API key)
python -m experiments.ProactiveBench.generation.validate_scenario --scenario-dir experiments/ProactiveBench/data/scenarios
python -m unittest discover -s tests -p "test_*.py"

# one scenario, three conditions (needs API key)
python -m experiments.ProactiveBench.eval.runner \
  --scenario-dir experiments/ProactiveBench/data/scenarios \
  --output-dir outputs/smoke \
  --conditions Baseline Blind Full-single-idle \
  --only finance_basic_01

# metrics report from the saved traces
python -m experiments.ProactiveBench.eval.evaluator --help    # see evaluator.py:1111 main()
```

A good first experiment: open `outputs/smoke/detailed_results.json`, find the `Full-single-idle` run, and look at each `turn_trace`'s `exploration_intents`, `intent_results[].decision` / `push_score`, `is_push_turn`, and `judgment.needs_addressed[].mode`. That one file shows prediction → acquisition → delivery → scoring end to end.

To run the production server (not used for paper numbers): `uvicorn server.app:app` (see `create_app`, [app.py:74](server/app.py)); background loops start automatically if `config.tasks.enabled`.
