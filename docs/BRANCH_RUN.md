# Recorded branch run

Real run through the HTTP API on a branch (`X-Branch` header), against a fresh database. Main was not touched.
Date of the sick calls: Sat Dec 19, 2026. `Tinsel` is the elf named Tinsel in the data (there is no surname column).

## Stage 1: reset, three sick calls, eligible list per issue (`scripts/branch_demo.py`)

```
create branch: {'name': 'stage1-record', 'path': '/tmp/run1/branches/stage1-record.sqlite'}
ResetDemo: {'allocations_restored': 126, 'reserves_unscheduled': 0, 'sick_flags_cleared': 3, 'issues_closed': 3, 'runs_closed': 0, 'recommendations_superseded': 0}
MarkElfSick Tinsel: issues [4]
MarkElfSick Ivy Lindqvist: issues [5, 6]
MarkElfSick Sprig Calloway: issues [7, 8]

Issue 4: Toy Assembly Evening Sat Dec 19 (needs Toy Assembly L3+; Tinsel is sick)
  eligible (2): Pepper (L4), Mistletoe (L4)
  skilled but blocked (14): Bramble: Not available for Sat Evening shifts (off on Sats); Nutmeg: Not available for Sat Evening shifts (only Day); Holly: Not available for Sat Evening shifts (off on Sats); Wobble: Not available for Sat Evening shifts (off on Sats); Cocoa: Not available for Sat Evening shifts (only Day); Tinsel: Out sick for the Evening shift on Sat Dec 19; Pip: Shift times overlap: already working Toy Assembly Evening on Sat Dec 19; Yule: Not available for Sat Evening shifts (off on Sats); Marzipan: Shift times overlap: already working Quality Control Evening on Sat Dec 19; Biscotti: Shift times overlap: already working Gift Wrapping Evening on Sat Dec 19; Jingle: Not available for Sat Evening shifts (off on Sats); Flurry: Not available for Sat Evening shifts (only Night); Gumdrop: Not available for Sat Evening shifts (only Night); Nog: Not available for Sat Evening shifts (off on Sats)
Issue 5: Gift Wrapping Day Sat Dec 19 (needs Wrapping L2+; Ivy Lindqvist is sick)
  eligible (2): Ginger (L5), Twirl (L5)
  skilled but blocked (14): Pepper: Shift times overlap: already working Toy Assembly Day on Sat Dec 19; Nutmeg: Shift times overlap: already working Toy Assembly Day on Sat Dec 19; Holly: Not available for Sat Day shifts (off on Sats); Fizz: Shift times overlap: already working Paint Shop Day on Sat Dec 19; Pip: Already works 1 shift(s) on Sat Dec 19; this would be 2, max is 1; Snickers: Not available for Sat Day shifts (only Evening, Night); Jangle: Not available for Sat Day shifts (off on Sats); Fig: Not available for Sat Day shifts (off on Sats); Biscotti: Not available for Sat Day shifts (only Evening, Night); Comet: Not available for Sat Day shifts (only Evening, Night); Flurry: Not available for Sat Day shifts (only Night); Shimmer: Not available for Sat Day shifts (only Evening, Night); Nog: Not available for Sat Day shifts (off on Sats); Ivy Lindqvist: Out sick for the Day shift on Sat Dec 19
Issue 6: Paint Shop Evening Sat Dec 19 (needs Painting L2+; Ivy Lindqvist is sick)
  eligible (2): Ginger (L2), Snickers (L3)
  skilled but blocked (7): Bramble: Not available for Sat Evening shifts (off on Sats); Nutmeg: Not available for Sat Evening shifts (only Day); Holly: Not available for Sat Evening shifts (off on Sats); Fizz: Not available for Sat Evening shifts (only Day); Yule: Not available for Sat Evening shifts (off on Sats); Twirl: Shift times overlap: already working Gift Wrapping Evening on Sat Dec 19; Ivy Lindqvist: Out sick for the Evening shift on Sat Dec 19
Issue 7: Reindeer Stables Evening Sat Dec 19 (needs Reindeer Care L2+; Sprig Calloway is sick)
  eligible (3): Clove (L4), Comet (L3), Shimmer (L3)
  skilled but blocked (10): Sprout: Not available for Sat Evening shifts (only Day); Wobble: Not available for Sat Evening shifts (off on Sats); Jangle: Not available for Sat Evening shifts (off on Sats); Fig: Not available for Sat Evening shifts (off on Sats); Biscotti: Shift times overlap: already working Gift Wrapping Evening on Sat Dec 19; Twinkle: Not available for Sat Evening shifts (off on Sats); Alabaster: Not available for Sat Evening shifts (only Night); Gumdrop: Not available for Sat Evening shifts (only Night); Ember: Not available for Sat Evening shifts (only Day, Night); Sprig Calloway: Out sick for the Evening shift on Sat Dec 19
Issue 8: Reindeer Stables Night Sat Dec 19 (needs Reindeer Care L2+; Sprig Calloway is sick)
  eligible (4): Clove (L4), Biscotti (L2), Comet (L3), Gumdrop (L5)
  skilled but blocked (9): Sprout: Not available for Sat Night shifts (only Day); Wobble: Not available for Sat Night shifts (off on Sats); Jangle: Not available for Sat Night shifts (off on Sats); Fig: Not available for Sat Night shifts (off on Sats); Twinkle: Not available for Sat Night shifts (off on Sats); Alabaster: Shift times overlap: already working Flight Ops Night on Sat Dec 19; Shimmer: Shift times overlap: already working Gift Wrapping Night on Sat Dec 19; Ember: Shift times overlap: already working Sleigh Maintenance Night on Sat Dec 19; Sprig Calloway: Out sick for the Night shift on Sat Dec 19

branch diff vs main (tables changed): {'staffing_issues': {'added': 5, 'removed': 0, 'changed': 3}, 'absences': {'added': 3, 'removed': 0, 'changed': 3}, 'issue_meta': {'added': 3, 'removed': 0, 'changed': 0}}
```

## Stage 2: AI on the same branch

The sandbox had no `ANTHROPIC_API_KEY`, so the model's answers were supplied through the file adapter
(`AI_PROVIDER=manual`), written by the coding assistant from the prompt files. That exercises everything except the
real Anthropic HTTP client. Model name stored on every recommendation: `claude-sonnet-5-5 (in-session, manual adapter)`.

| step | result |
|---|---|
| `GenerateRecommendations` issue 4 with no answer file | HTTP 502, "Nothing was changed"; 0 recommendation rows, issue still `open` |
| `GenerateRecommendations` issues 4-8 with answers | 12 recommendations saved (2/2/2/3/3), each with model, evidence, time, fingerprint |
| `ApproveRecommendation` issue 4, rank 1 (Mistletoe) | Tinsel's row -> unscheduled (baseline 94 kept); new row for Mistletoe at position 94, times snapped to 14:00-22:00; issue `resolved`; the other 4 gaps' runs marked stale |
| `ApproveRecommendation` on a stale run | HTTP 409 "Out of date ..." |
| `GenerateRecommendations` issue 5 again | fresh options; old run superseded |
| `DismissIssue` issue 6 | `left_uncovered` |
| `MarkElfSick` Alabaster (Flight Ops Night) then `GenerateRecommendations` | issue `no_eligible`; **no prompt file written, so the model was never called** |
