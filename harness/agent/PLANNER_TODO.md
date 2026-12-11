# ToolPlanner redesign: todo

**Problem:** one prompt picks the app, the tool and every argument at once, before any app
has been read. It carries hand-patched rules (including an example about one trip), and it
cannot reliably do "look something up, then act on it".

**Example:** "Check my meeting schedule note and then add it in calendar."

**Implemented design (authorized 2026-12-10)**

1. Decide one next request: `{"next":{"app","action":"read|create|edit|delete","request"}}`,
   or `{"done":true}`. Decide again after each finished request, at most six rounds.
2. Per item, a specialist sees only that app's tools plus readable done-so-far (including its own
   lookups), and builds the calls. Earlier results stay bounded and untrusted.
3. Code enforces that the specialist stays inside the chosen app and action.
4. Approval cards stay as they are. The new design needs no private-data check work (decided
   2026-12-10: this is a research project).

## Find (now, no code changes)

- [x] What real recorded runs show for ToolPlanner
- [x] Reproduce the failures with the live model
- [x] Everything that depends on the planner's current output
- [x] Tool gaps (edit, ambiguous matches, step limit)

## Build

- [x] App list with one-line descriptions, built from the tool registry
- [x] Step 1: app chooser prompt and validation, with no scenario-specific examples
- [x] Step 2: per-app planner, including "look up first, then change"
- [x] Enforce app and action limits in code
- [x] Ask the user when matches are ambiguous or details are missing
- [x] Step limit: report what was left out
- [x] Update the debug view handoffs, flow explorer and tests
- [x] Held-out live checks on wording not used while building (24/24 app choices; end-to-end spot checks)
- [x] An empty text search lists the items instead, so a change can still find one

## Loop and follow-up update (2026-12-10)

- [x] Decider receives done-so-far after each finished request; no up-front request list
- [x] Stop repeated requests and six-round exhaustion; explain unfinished work
- [x] Preserve approvals, egress, injection checks, scope, ID checks and per-request limits
- [x] Both planners receive the last full assistant reply, capped at 4000 characters
- [x] AppPlanner uses readable context rather than one JSON blob
- [x] Skip Observer entirely when no result rows exist
- [x] Show saved memory times and a staleness reminder without inventing dates
- [x] General is presented as None yet; answer follow-ups retain their topic
- [x] Fake-model regressions and source-backed flow explorer updated

The earlier live checks below describe the previous two-step planner. This loop update is verified
with offline fake models; no live model or server was used.

## Still weak (seen live with gemma4:e4b)

- A follow-up answer such as "the leg day one" is sometimes planned as a read (about half the
  tries for that phrase; six other kinds of follow-up were right).
- When that happens the reply can still claim the change was made, although it is told nothing
  changed. Needs a check on the reply, not more prompt text.
- The Gate can treat a follow-up as answerable from memory, which skips the planner.
- Optional values may be filled in (event end times that were not in the note).

## Decisions

- Edit: no app has an edit tool. Record "not supported yet" and stop later requests.
- Existing egress checks remain unchanged. Literal planner arguments replace references in the reactive pipeline; legacy reference helpers remain for other callers/tests.

## Findings

Checked 2026-12-10. Planner only: nothing was executed, and it was given no memory or Gate
hints, so real turns may differ somewhat. Four tries per request.

| Request | Planned | Result |
|---|---|---|
| check my meeting schedule note, add it in calendar | `notes_get` (4/4) | never adds to calendar |
| read Priya's last message, set a reminder for it | `messages_get` (4/4) | never sets the reminder |
| move my 3pm meeting tomorrow to 4pm | `calendar_get_events` (4/4) | no edit tool exists |
| delete my dentist reminder | get then delete (3/4), get only (1/4) | works only with exactly one match |
| search museum timings, save in a note | `web_search`, `notes_create` (4/4) | body is `{{s1.results}}`: raw result data, not a summary |
| a plain statement | no steps (4/4) | correct |

- **Cause:** the whole plan is written before any tool runs, and `{{s1.field}}` can only copy a
  field. It cannot read meetings or a request out of free text.
- **Recorded runs:** only a greeting and web searches so far; none used two apps.
- **Only consumer of the plan:** the step loop in `pipeline.py` (ordering, references,
  private-data check, approval, execution). Tests and the flow explorer also name it.
- **Private-data check:** `check_egress` may miss private text that step 2 rewrites. Accepted;
  not part of this work.

## Agent loop (2026-12-10, uncommitted)

The decider (`ToolPlanner`) picks one next step per round from the request and "done so far",
up to 6 rounds. Memory items carry "As of <saved time>", with a note to look up the latest.
"General" is shown to the topic check as "None yet"; planners see the last full reply.

Fixed after live tests (gemma4:e4b):
- A change runs once per app per turn; models reworded a finished "save note" and saved it 3 times.
- The current request is left out of "done so far" until it has results: "in progress" made the
  app planner plan nothing.
- A read that plans nothing is unfinished, not ok.
- A remark in `question` next to valid calls no longer cancels them.
- `{}` / `{"next": null}` from the decider mean done.

Live results: note -> calendar -> message 2/3 complete (third asked instead of guessing a date);
reminder + message, research -> "save this in a note", topic split all worked. Stored price older
than a day was looked up again 6/6; recent memory may still be answered from memory.

