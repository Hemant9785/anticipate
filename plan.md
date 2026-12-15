# Final plan: app-first answers

Principle: the agent acts as the user would on their own phone. Memory holds what the user told us. The apps hold
what is true now. Anything that depends on the calendar, messages, notes, alarms or reminders is read from the apps.
Memory only helps choose what to look up.

## Problems this fixes

1. Memory answers a day brief (Gate). Memory holds old calendar facts, so the Gate decides memory is enough. Events the user
   added or moved on the phone are missed.
2. A week brief reads only the calendar (ToolPlanner). Measured on the current planner, 3 runs each:
   - "prepare me for the week": calendar only, 3 of 3
   - "anything important coming up this week?": calendar only, 3 of 3
   - "help me get ready for today": calendar only, 2 of 3
   Cause: the planner prompt says "choose only apps the user asked for" and "never add actions the user did not ask for",
   and the app descriptions only say what each app holds, not when a person would open it.
3. Observer stores app state as durable (16 cases), so stale facts keep looking true.
4. "Remember that for me" becomes a note or reminder write (G011 G031 G041).

## Changes

### A. Prompt: think as the user (ToolPlanner)
Add to TOOL_PLANNER:
"Think as the user would on their own phone. When they ask to prepare, brief or plan for a day, week or event, or whether
anything is coming up, they would look in every app that could hold something about that time: the calendar for the
period, reminders and alarms due in it, and messages and notes for anything about it. Plan a read for each such app,
even when the user did not name it. Reading is always allowed; creating, sending, editing or deleting only when asked.
Use the web only for public information."
Also reword "Choose only apps and actions the user asked for" to "Choose only the changes the user asked for; reads may
cover any app that could hold the answer".
Tested with the instruction added (3 runs each):
- week brief, day brief, "anything coming up": calendar, reminders, alarms, messages and notes, 3 of 3 each
- "what time is my client review tomorrow": calendar only. "text Ritu": messages create only. Weather: web only.
- Unchanged problem: "I like tea in the morning, remember that" still plans a note/reminder write (see D).

### B. Gate: live state, not "is memory enough"
- Replace the question with: does the answer depend on current contents of the calendar, messages, notes, alarms or
  reminders? If yes, the Gate runs tools in code, whatever memory holds. The Gate answers from memory only for facts the
  user told us (preferences, people, routines).
- Prompt wording for the Gate, in the same user's-view style: "Would the user open an app to answer this? If yes, run tools."

### C. Memory tagged by origin
- Facts from an app tool carry "from <app>, seen <date>, may have changed". User-stated facts stay untagged.
- Observer: volatility and app derived in code from the tool result (app results are always volatile with a short TTL;
  app field filled from the tool name). Removes "durable app state" and "blank app" errors (16 + 15 cases).
- Assistant: if memory and a fresh tool result disagree, use the tool result and say memory was out of date.

### D. Remember is not an app action
- ToolPlanner and Gate: "Remember that" with a fact is answered with a plain acknowledgement. No note or reminder unless the
  user names one. Memory saves the fact itself (MemoryWriter), so no app step.

### E. Reply writer: think as the user as well (Assistant)
- After reads, give the brief in the order the user would care about, from the results only, and say which apps had nothing.
- Keep only items inside the period or topic asked; no unrelated items (G048).
- Claim an action only if a tool call confirmed it (see claim check below).

## Code checks to add next (from the audit, in this order)
1. Claim check: compare the reply with structured tool results; no confirmed call, no claim of completion.
2. Plan check: each requested read and change in the user's request has a planned step.
3. One capability map (no repeating events, edits, calls) shared by Gate, planner and Assistant.
4. MemoryWriter: each stored fact needs a quote from the user's own message.

## Tests and evaluation
- New golden cases: memory holds an old meeting but the calendar differs; "prepare me for the week"; "anything important
  this week" with a relevant message and note; a day brief where the user added an event; negative controls (specific
  meeting question reads only the calendar, "remember X" touches no app).
- Targeted tests for planner, Gate, Observer and pipeline; then one full golden run. Compare with run 20261215-093156
  (49 pass). Repeat runs at temperature 0 to separate signal from noise.

## Costs and risks
- Briefs read up to five apps: roughly 10 to 15 seconds more per brief; specific questions are unchanged.
- The persona instruction could widen reads on narrow questions; the controls above stayed narrow in the probe.
