# Santa's Staffing Console

A small staffing app for Santa's workshop: a **schedule view** plus a **review inbox** with ranked, explained
replacements for elves who call out sick. Hard rules (skill, availability, daily shift limit) are checked by code first;
AI only ranks and explains the elves who pass. Santa approves, declines, or leaves the gap uncovered. If nobody
qualifies, the app says so instead of guessing. If anything changes before approval, the old options are marked out of date.

FastAPI backend (Python 3.12), SQLite, static UI served from the same container. No ontology layer.

## Demo

**Video walkthrough (about 100 s):** [docs/demo/Santa-Staffing-Console-Demo.mp4](docs/demo/Santa-Staffing-Console-Demo.mp4)

The app has four tabs (Review inbox, Schedule, Workforce, Activity) and a **Record call-out** button.

**1. Review inbox**: each gap shows up to three ranked *alternatives* (Santa picks one), a plain-English reason, and proof that every
hard rule passes. A gap nobody can cover is flagged instead of guessed.

![Review inbox](docs/img/01-review-inbox.png)

| Options with proof of the rules | Nobody eligible: the model is never called |
|---|---|
| ![Options with proof](docs/img/03-options-with-proof.png) | ![No eligible elf](docs/img/02-no-eligible.png) |

**2. Explainability**: open *How this score was computed* and *Why 29 other elves were ruled out* to see the evidence behind every decision.

![Score breakdown and ruled-out elves](docs/img/06-ruled-out-and-score.png)

**3. Record a call-out**: pick the elf, the dates and shifts; the dialog previews which positions will become uncovered.
Nothing is replaced until Santa approves.

![Record a call-out](docs/img/07-record-callout.png)

**4. Approve**: re-checks the rules against live data, then updates the schedule in one edit. Green = covered by an approved replacement, red = still open.

| Approve dialog | Schedule after approving |
|---|---|
| ![Approve dialog](docs/img/04-approve-dialog.png) | ![Schedule](docs/img/05-schedule.png) |

**5. Never approve something stale**: if anything changes after options were generated (here, another elf called in sick the same day),
the old options are marked *Out of date* and can't be approved until refreshed.

![Out-of-date options](docs/img/08-out-of-date.png)

**6. Workforce, Activity, Branches**: skills, usual shifts, per-elf shift limits and absences; a full audit trail of every action;
and throwaway database branches (`/?branch=name`) for trying actions without touching the main data.

| Workforce | Activity log |
|---|---|
| ![Workforce](docs/img/09-workforce.png) | ![Activity](docs/img/10-activity.png) |

![Branch banner](docs/img/11-branch.png)

> These screenshots were captured in a sandbox without an Anthropic API key, so the "AI ranking" text came from the app's
> file-based model adapter (`AI_PROVIDER=manual`), not a live API call. To re-take the main ones with a real key:
> run the app, click **Generate options**, then `python scripts/take_screenshots.py`.

## Run with Docker
```bash
cp .env.example .env        # optional: add ANTHROPIC_API_KEY for AI ranking
docker compose up --build   # http://localhost:8000   (API docs: /docs)
```
The database lives in the `santa-data` volume, so it survives restarts. `docker compose down -v` wipes it.
Without `ANTHROPIC_API_KEY` the app still shows the schedule, call-outs and eligible elves, but **Generate options refuses and changes nothing** (there is no rule-based fallback).

## Run without Docker
```bash
./scripts/run_local.sh      # needs uv; http://127.0.0.1:8000
```

## Try it
1. Open **Review inbox**: three seeded sick call-outs have no recommendations yet (that dataset is empty on purpose). Click **Generate options** (needs an API key, see below).
2. Gaps with eligible elves get up to three ranked **alternatives** (not a team), each with a reason and proof that every hard rule passes. A gap nobody can cover becomes **No eligible elf**, and the model is never called for it.
3. Approve an option and the **Schedule** tab updates. Record another call-out the same day and the other options turn **out of date** and can't be approved until refreshed.
4. **Reset demo** puts every allocation back on its baseline position, clears sick flags and closes open issues.

## Action types
Everything that edits the schedule is a named action (`GET /api/actions`, run with `POST /api/actions/{name}`):
`ResetDemo`, `MarkElfSick`, `ReplaceElf`, `PlaceElf`, `UnassignElf`, `GenerateRecommendations`, `ApproveRecommendation`,
`RejectRecommendation`, `DismissIssue`, `ReopenIssue`. Read-only: `GET /api/positions/{id}/eligible`, `GET /api/issues/{id}/eligible`.

## Branches
A branch is a throwaway copy of the database. Send `X-Branch: <name>` to run any request on it (or open the UI at `/?branch=<name>`).
```bash
curl -X POST localhost:8000/api/branches -H 'content-type: application/json' -d '{"name":"try1"}'
curl -X POST localhost:8000/api/actions/ResetDemo -H 'X-Branch: try1' -H 'content-type: application/json' -d '{}'
curl localhost:8000/api/branches/try1/diff           # what changed vs main
curl -X POST localhost:8000/api/branches/try1/promote  # overwrite main (backup saved first)   |   DELETE /api/branches/try1 to discard
python3 scripts/branch_demo.py http://localhost:8000 demo    # reset + 3 sick calls + eligible lists; see docs/BRANCH_RUN.md
```

## Demo data
`data/scenario/demo_overlay.json` adds two elves (Ivy Lindqvist, Sprig Calloway) and hands them four Saturday allocations; see docs/DATA.md.

## Tests
```bash
cd backend && uv sync && uv run pytest -q     # 82 tests
```
Includes an independent oracle that re-derives eligibility for all 29 elves x 126 positions straight from the raw CSVs.

## Rebuild the clean datasets
```bash
cd backend && uv run python ../scripts/build_clean_datasets.py     # data/raw/*.csv -> data/clean/*.parquet
```

## Configuration (env)
| var | default | |
|---|---|---|
| `ANTHROPIC_API_KEY` | – | enables AI ranking |
| `AI_MODEL` | `claude-sonnet-5-5` | |
| `AI_PROVIDER` | `anthropic` | `manual` = a person/session answers via files in `MANUAL_LLM_DIR` (no API key; for offline demos and tests) |
| `SCENARIO_FILE` | `data/scenario/demo_overlay.json` | empty string disables the demo overlay |
| `AI_TIMEOUT_SECONDS` | 25 | a timeout or invalid answer changes nothing |
| `DATABASE_PATH` | `/data/santa.sqlite` (container) | |
| `CLEAN_DATA_DIR` | `data/clean` | seed source |
| `ENABLE_RESET` | false | shows "Reset demo", enables `POST /api/admin/reset` |
| `REFERENCE_DATE` | seed date (2026-12-16) | the app's "today" |
| `DEFAULT_MAX_SHIFTS_PER_DAY` | 2 | when an elf's limit is blank |

## API (see `/docs`)
`GET /api/snapshot` · `GET /api/datasets[/{name}]` · `GET /api/actions` · `POST /api/actions/{name}` · `POST /api/absences` ·
`POST /api/absences/{id}/cancel` · `POST /api/issues/{id}/regenerate|dismiss|reopen` · `POST /api/recommendations/{id}/approve|reject` ·
`PATCH /api/elves/{id}` · `GET /api/elves/{elf}/check/{position}` · `/api/branches*` · `GET /api/health`

More: [docs/DATA.md](docs/DATA.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/BRANCH_RUN.md](docs/BRANCH_RUN.md)
