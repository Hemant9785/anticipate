# Failure analysis: golden run 20261215-093156

Harness: plan-once ToolPlanner, `gemma4:e4b`, 100 golden cases. Result: 49 pass, 49 fail, 2 label_wrong.
Analysis by Codex (`gpt-6-luna`). Per-call audit: `harness/evaluation/runs/20261215-093156/audit.md` (760 calls, 100 cases).
Judge diagnoses: `results.json` (field `diagnosis`).

## Which component fails

Counts are cases per component. "Own error" excludes mistakes inherited from an earlier call.

| Component | Own error | Hurt the user | Failed first | Main cause |
|---|---:|---:|---:|---|
| Assistant (reply) | 42 | 40 | 12 | model limit 26, prompt gap 11 |
| ToolPlanner | 32 | 22 | 16 | model limit 22, prompt gap 10 |
| MemoryWriter | 62 | 20 | 1 | model limit 41, prompt gap 20 |
| AppPlanner | 22 | 14 | 7 | model limit 19 |
| Gate | 15 | 6 | 5 | prompt gap 10 |
| ReplyCheck | 9 | 8 | 0 | model limit 9 |
| Observer | 35 | 1 | 0 | model limit 22, prompt gap 11 |
| TopicMonitor | 9 | 0 | 0 | model limit 8 |

Judge root stage over the 49 failing cases: ToolPlanner 21, AppPlanner 9, Assistant 8, Gate 5, Observer 2,
MemoryRetrieval 1, bad label 3.

- ToolPlanner is where failures start most often. The Assistant hurts the user most.
- MemoryWriter and Observer make many errors but rarely change what the user sees; the damage shows up in later turns.
- Most errors are model limits, not prompt gaps. Prompt tweaks land within run-to-run noise; rules that can be checked exactly belong in code.

## Recurring patterns and suggested fixes

1. Assistant claims an action happened or is underway when it was rejected or never ran (19 cases). Build the claim from structured tool outcomes in code.
2. ToolPlanner and Gate turn "remember this" into app work (7 cases: G001 G010 G011 G031 G041 G056 G081). Add a memory-versus-app decision rule.
3. ToolPlanner omits or misorders steps (14 cases: G005 G008 G013 G017 G019 G022 G028 G032). Check that each requested read and change has a step.
4. Unsupported requests (repeating events) are approximated by a one-time action (G009 G010 G011 G034 G035 G044 G060 G078). One capability map shared by Gate, planner and Assistant.
5. MemoryWriter stores unsupported facts (53 cases): requests, questions and tool output treated as facts about the user. Require a source quote from the user's own message.
6. Observer marks volatile facts durable (16 cases) and leaves the app blank (15 cases). Derive both in code from the tool result.
7. AppPlanner message searches omit sender, direction or date filters (7 cases) and compose instructions instead of messages (G063 G074).
8. TopicMonitor continuity errors (9 cases). ReplyLoop treats statements as awaiting a reply (G034 G074).

## Examples

- G005: "Find Rhea's Takeaway text ... save it as a note called Review takeaway." Planner listed only a calendar read; no note; reply said the text is unavailable.
- G013: "Check what time my branch audit starts Thursday and remind me an hour before." Web search instead of calendar, no reminder.
- G009/G078: "Make that weekly repeating." Reply said "Absolutely!"; G078 also attempted a one-time event.
- G031/G041: "Remember that for me." Gate sent it to tools; a note write was attempted and rejected.
- G063: text body was an instruction, not a message to Kavya, yet the reply said the details were sent.
- G048: asked for yard alarms, reply added the unrelated "Sunday tea" alarm.
- G014/G065: web snippet details stated as verified fact.
- G022: "this Saturday" resolved to Dec 16 instead of Dec 19.

## Found by the user: memory answers instead of checking the apps

"Prepare me for the day" was answered from memory because memory held old meeting details. The user may have
created or changed events on the phone since, so memory is stale for anything that lives in the apps.

Rule: memory holds what the user told us; the apps hold the current schedule, messages, notes, alarms and
reminders. Questions that depend on app contents always read the apps. Memory only helps choose what to look up.

## Week brief reads only the calendar

"Prepare me for the week" reads only the calendar (3 of 3 runs). Cause: the planner prompt tells it to choose only apps the
user asked for. With a "think as the user would on their phone" instruction it reads calendar, reminders, alarms, messages
and notes (3 of 3), while narrow questions stay narrow. See plan.md.
