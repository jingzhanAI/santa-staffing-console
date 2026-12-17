# Architecture

```
browser (static HTML/JS, same origin)
   |  /api/*  JSON
FastAPI  app/main.py  ── routers/api.py (thin; takes a lock, calls service/views)
   ├─ actions.py   action types (ResetDemo, MarkElfSick, ReplaceElf, PlaceElf, UnassignElf): the only schedule edits; registry
   ├─ service.py   AI-stage actions (Generate/Approve/Reject/Dismiss/Reopen); staleness
   ├─ branch.py    throwaway database copies: create / diff / promote / discard (X-Branch header)
   ├─ rules.py     hard rules (skill, availability, shift limit). Pure reads, no AI
   ├─ ranking.py   asks the model to rank rule-qualified elves; strict validation; Anthropic or file-based adapter
   ├─ views.py     read model (snapshot) for the UI
   └─ db.py        SQLite DDL, loads data/clean/*.parquet on first start
SQLite file (DATABASE_PATH)  <-  data/clean/*.parquet (seed)
```

## Principles
1. **Code decides who is allowed; AI decides who is best.** `rules.find_eligible` runs for all elves before the model sees anyone. Only the eligible candidates (plus a summary of the other open gaps) are sent. The answer must have ids from the eligible list, no duplicates, ranks exactly 1..n, at most 3, non-empty reasons. **Any failure changes nothing**: validation happens before the first write, and there is no fallback ranking.
2. **"Nobody qualified" is a first-class result.** The AI is not called; Santa gets every elf's failing rule plus the closest misses.
3. **Santa decides.** The schedule only changes through the action types; approval runs `ReplaceElf` in the same transaction.
4. **Branches.** Actions run against a database copy when the request has `X-Branch: name`; diff, then promote or discard. Main is untouched until promote (which saves a backup first).
5. **Never approve something stale.** Each run stores a fingerprint (position, roster, absences that day, assignments one day either side, limits). Any change marks the run stale and approval returns HTTP 409. Approval also re-runs the hard rules against live data (HTTP 422 if blocked), so a missed staleness signal still can't break a rule. Approving one gap marks the other affected runs stale.

## Deliberate limits
* One uvicorn worker, one guarded SQLite connection. For more, move to Postgres first.
* No authentication (all actions are recorded as actor `santa`).
* No migrations framework: tables are created idempotently at start.
* Static no-build UI instead of a React/Vite frontend.
* No ontology layer (per the brief).

## Scoring (deterministic, always stored)
skill level x12, +15 home work center, +8 usual shift, -10 per other shift that day, -2 per other shift that week. It is sent to the model as a hint and stored as audit evidence; it never ranks on its own. Top 3 alternatives are kept.
