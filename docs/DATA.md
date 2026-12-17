# Data

## Clean datasets (`data/clean/*.parquet`, schema in `data/clean/_schema.json`)

Built by `scripts/build_clean_datasets.py` from `data/raw/*.csv`. One clean dataset per raw file, `raw_` prefix
dropped, same columns in the same order, same column types. The only type change is `elves.skills`.

| dataset | rows | primary key | notes |
|---|---|---|---|
| `elves` | 29 | `elf_id` | **`skills` is `array<string>`**, e.g. `["Toy Assembly:5","QC Inspection:3"]` |
| `work_centers` | 7 | `work_center_id` | one required skill + minimum level each |
| `shifts` | 3 | `shift_name` | Day / Evening / Night (Night crosses midnight) |
| `required_positions` | 126 | `position_id` | Mon Dec 14 – Sun Dec 20, 2026 |
| `elf_allocations` | 126 | `allocation_id` | baseline schedule; `baseline_position` = original position |
| `staffing_issues` | 3 | `issue_id` | three open sick call-outs (seed data) |
| `scheduling_recommendations` | **0** | `recommendation_id` | empty on purpose; columns kept |
| `seed_manifests` | 7 | `file_name` | unchanged; still describes the `raw_*` files |

Typing rules: all-integer columns -> `int64`; `score` -> `double`; everything else `string`.
Dates (`shift_date`, `production_date`, ...) and `HH:MM` times stay strings, as in raw. Blank cells -> null.

### The `skills` conversion
The brief described `skills` as a JSON list stored as text. In the uploaded file it is `Skill:level;Skill:level`
(`Toy Assembly:5;QC Inspection:3;Painting:2`). The build script splits on `;` (it also accepts JSON-list text) and keeps
each entry as the string `"Skill:level"`. `";".join(skills)` reproduces the raw text exactly (checked for all 29 rows).

### Foreign keys (asserted by the build)
`elves.home_work_center_id`, `required_positions.work_center_id`, `required_positions.shift_name`,
`elf_allocations.elf_id/position_id`, `staffing_issues.position_id/allocation_id/reported_elf_id`,
`scheduling_recommendations.issue_id/elf_id`.

Note: `position_id` and `allocation_id` are different keys (issue 3 has position 94, allocation 98).

## Demo overlay (`data/scenario/demo_overlay.json`)

Applied on top of the clean datasets when the database is first seeded (raw and clean files are not modified):
* two extra elves: **Ivy Lindqvist** (id 30, Paint Shop, Painting 4 / Wrapping 3, Evening+Day, off Sun) and **Sprig Calloway**
  (id 31, Reindeer Stables, Reindeer Care 5 / Sleigh Mechanics 2, Night+Evening, off Mon);
* four Saturday Dec 19 allocations handed to them (ids 99, 94 to Ivy; 102, 107 to Sprig). The four displaced elves
  (Snickers, Ginger, Clove, Gumdrop) have no allocation that day, i.e. they are unscheduled and form a natural reserve pool.
Disable with `SCENARIO_FILE=` (empty). The `/api/datasets` counts therefore show 31 elves at runtime vs 29 in the clean files.

## Runtime database (SQLite)

On first start with an empty database the app loads the clean datasets into SQLite tables with the **same names and
columns** (`elves.skills` is stored as JSON text). Everything below is app state, not dataset.

| table | purpose |
|---|---|
| `app_settings` | `today` (= `seed_date`, or `REFERENCE_DATE`), `default_max_shifts_per_day` |
| `absences` | sick/leave records. Seeded from the distinct (elf, reason, range) in `staffing_issues`, which lets the availability rule cover days with no scheduled shift (Tinsel's Dec 18 is not allocated) |
| `issue_absence`, `issue_meta` | issue <-> absence link; resolution text and close time |
| `recommendation_runs` | one row per ranking run: outcome, ranker, model, summary, fingerprint of inputs, `stale_reason`, elves ruled out and why |
| `recommendation_details` | per-recommendation features, score factors and the full rule-check proof |
| `audit_log` | who did what, when |
| `recommendation_runs.ai_response` | the model's raw answer, kept for audit |
| view `effective_allocations` | allocations someone will really work: excludes any allocation whose issue is `open`/`left_uncovered` |

### Vocabularies
* `staffing_issues.status`: `open` -> `resolved` (replacement approved) / `no_eligible` (nobody passes the hard rules; the model was skipped) / `left_uncovered` (Santa's decision, reopenable) / `cancelled` (call-out withdrawn, or closed by ResetDemo)
* `staffing_issues.recommendation_outcome`: `pending` (not ranked yet) / `options` / `none_qualified`
* `scheduling_recommendations.status`: `pending` -> `approved` / `not_chosen` / `rejected` (Santa said no; that elf is never re-offered for the gap) / `stale` / `superseded`
* `skill_check`, `availability_check`, `shift_limit_check`: always `pass` (only rule-qualified elves are ever stored); the `*_detail` columns hold the proof text.
* `ranker`: `ai` (recommendations only exist when the model answered and passed validation). `recommendation_runs.ranker` is `rules` for a `no_eligible` run.
* Each recommendation also has a `recommendation_details` row: `model`, `created_at`, `fingerprint` (hash of the inputs) and `checks` (the eligibility evidence).

### Allocations: position, times, unscheduled
* A row with `position_id` NULL (and NULL times) means **the elf is unscheduled** for that row. At most one row per position (unique index).
* `baseline_position` is the position the row had in the seed schedule; rows created later for reserves have it NULL.
* `PlaceElf` snaps `start_time`/`end_time` to the position's shift, reusing the elf's unscheduled row for that date or adding a reserve row.
* `UnassignElf` clears position and times. `ReplaceElf` = unassign the outgoing elf + place the new one, in one transaction.
* `ResetDemo` puts every row with a baseline back on it (with that position's shift times) and sends rows without one to unscheduled.
`elf_allocations` is edited only by those actions.

### Rules in data terms
* **skill**: elf has the work center's `required_skill` at >= `min_skill_level`.
* **position vacant**: nobody is really working it (an open / no_eligible / left_uncovered issue makes the sick elf's position vacant).
* **availability**: works the position's shift (`primary_shift` is only a preference: the primary OR the alternate shift qualifies) (`primary_shift` or `alternate_shift`) on a weekday not in `days_off`; no active absence covers that date + shift; no other assignment whose clock times overlap (compared on real start/end times, Night runs 22:00-06:00 into the next day; back-to-back such as Day then Evening is fine); elf `is_active`.
* **shift limit**: assignments that day (including this one) <= `max_shifts_per_day`, or 2 when blank. So by default an elf can work two shifts in a day as long as the times don't overlap.
