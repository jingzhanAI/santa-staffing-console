"""Workflow: eligibility -> AI alternatives -> Santa's decision -> schedule change."""
import json

import pytest

from app import rules, service

TOY_DAY_DEC17, FLIGHT_NIGHT_DEC19, TOY_EVE_DEC19 = 1, 2, 3     # seeded issue ids (staffing_issues dataset)


# ---------------------------------------------------------------- seeded state
def test_seed_state(world):
    s = world.snap()
    assert [i["status"] for i in s["issues"]] == ["open"] * 3
    assert all(i["run"] is None for i in s["issues"])               # recommendations are empty on purpose
    assert world.conn.execute("SELECT COUNT(*) c FROM scheduling_recommendations").fetchone()["c"] == 0
    assert s["meta"]["today"] == "2026-12-16"
    assert sum(1 for x in s["slots"] if x["elf_id"] is None) == 3   # exactly the three sick positions are vacant
    assert len(s["slots"]) == 126 and len(s["elves"]) == 31


def test_demo_overlay_adds_two_elves_and_four_allocations(world):
    names = {r["elf_name"] for r in world.conn.execute("SELECT elf_name FROM elves WHERE elf_id>29")}
    assert names == {"Ivy Lindqvist", "Sprig Calloway"}
    ivy = world.elf_id("Ivy Lindqvist")
    mine = world.conn.execute("""SELECT p.shift_name s FROM elf_allocations a JOIN required_positions p USING(position_id)
                                 WHERE a.elf_id=? ORDER BY p.shift_name""", (ivy,)).fetchall()
    assert [r["s"] for r in mine] == ["Day", "Evening"]             # two non-overlapping shifts
    assert world.conn.execute("SELECT COUNT(*) c FROM elf_allocations").fetchone()["c"] == 126
    lab = world.conn.execute("SELECT allocation_label l FROM elf_allocations WHERE allocation_id=99").fetchone()["l"]
    assert lab.startswith("Ivy Lindqvist - Paint Shop #1 - Evening")


def test_issue3_uses_position_id_not_allocation_id(world):
    i = world.issue(3)
    assert i["slot"]["id"] == 94 and i["allocation_id"] == 98       # the two ids differ in the seed data


# ---------------------------------------------------------------- generating
def test_options_are_rule_qualified_and_ranked(world):
    i = world.gen(TOY_DAY_DEC17)
    run = i["run"]
    assert run["outcome"] == "options" and run["ranker"] == "ai" and run["model"] == "test-llm"
    sugg = run["suggestions"]
    assert 1 <= len(sugg) <= 3
    assert [s["rank"] for s in sugg] == list(range(1, len(sugg) + 1))
    for s in sugg:                                                   # every option carries a full passing proof
        assert rules.evaluate(world.conn, s["elf_id"], i["slot"]["id"])["eligible"]
        assert {c["rule"] for c in s["checks"]} == {"skill", "availability", "shift_limit"}
        assert all(c["passed"] for c in s["checks"])
    assert world.conn.execute("SELECT recommendation_outcome o FROM staffing_issues WHERE issue_id=1").fetchone()["o"] == "options"


def test_recommendation_rows_use_dataset_columns(world):
    world.gen(TOY_DAY_DEC17)
    r = dict(world.conn.execute("SELECT * FROM scheduling_recommendations WHERE issue_id=1 AND rank=1").fetchone())
    assert set(r) == {"recommendation_id", "issue_id", "rank", "elf_id", "score", "rationale", "skill_check",
                      "skill_detail", "availability_check", "availability_detail", "shift_limit_check",
                      "shift_limit_detail", "ranker", "status"}
    assert r["status"] == "pending" and r["ranker"] == "ai"
    assert r["skill_check"] == r["availability_check"] == r["shift_limit_check"] == "pass"
    assert r["skill_detail"] and r["availability_detail"] and r["shift_limit_detail"]


def test_recommendation_saved_with_model_evidence_time_and_fingerprint(world):
    world.gen(TOY_DAY_DEC17)
    run = world.conn.execute("SELECT * FROM recommendation_runs WHERE issue_id=1").fetchone()
    rows = world.conn.execute("SELECT * FROM recommendation_details").fetchall()
    assert rows
    for d in rows:
        assert d["model"] == "test-llm" and d["created_at"] and d["fingerprint"] == run["fingerprint"]
        evidence = json.loads(d["checks"])
        assert evidence and all(c["passed"] for c in evidence)
    assert json.loads(run["ai_response"])["ranking"]                 # the model's raw answer is kept for audit


def test_none_qualified_sets_no_eligible_and_skips_the_model(world):
    i = world.gen(FLIGHT_NIGHT_DEC19)
    run = i["run"]
    assert i["status"] == "no_eligible" and i["outcome"] == "none_qualified"
    assert run["outcome"] == "none_qualified" and run["suggestions"] == []
    assert "No eligible replacement" in run["summary"]
    assert len(run["excluded"]) == 31 - 0                           # every active elf was checked and has a reason
    assert all(x["failed"] for x in run["excluded"])
    assert world.ctx.llm.calls == []                                 # the model was never consulted
    assert world.conn.execute("SELECT COUNT(*) c FROM scheduling_recommendations WHERE issue_id=2").fetchone()["c"] == 0


def test_options_never_include_the_sick_elf_or_someone_blocked(world):
    for iid in (1, 3):
        i = world.gen(iid)
        assert i["original_elf"]["name"] not in [s["name"] for s in i["run"]["suggestions"]]
    assert "Tinsel" not in [s["name"] for s in world.issue(3)["run"]["suggestions"]]   # Tinsel is out Dec 18-19


def test_primary_shift_is_only_a_preference(world):
    """Pepper's usual shift is Day, yet she is eligible for the Saturday Evening gap through her alternate shift."""
    e = world.c.get("/api/issues/3/eligible").json()
    pepper = next(x for x in e["eligible"] if x["name"] == "Pepper")
    assert pepper
    run = world.gen(3)["run"]
    cand = {c["name"]: c for c in world.ctx.llm.calls[-1]["eligible_candidates"]}
    assert cand["Pepper"]["facts"]["primary_shift"] is False        # not her usual shift, still eligible


# ---------------------------------------------------------------- what the model is sent
def test_model_gets_only_eligible_candidates_plus_other_open_gaps(world):
    world.gen(TOY_EVE_DEC19)
    sent = world.ctx.llm.calls[-1]
    ids = {c["elf_id"] for c in sent["eligible_candidates"]}
    elig = {x["elf_id"] for x in world.c.get("/api/issues/3/eligible").json()["eligible"]}
    assert ids == elig and ids                                       # exactly the eligible list, nobody else
    assert sent["issue_id"] == 3 and sent["position"]["work_center"] == "Toy Assembly"
    assert {g["issue_id"] for g in sent["other_open_gaps"]} == {1, 2}   # the other open gaps, not this one
    assert "ineligible" not in json.dumps(sent).lower()


def test_prompt_says_alternatives_not_a_team(world):
    from app.ranking import SYSTEM_PROMPT
    assert "ALTERNATIVES" in SYSTEM_PROMPT and "not a team" in SYSTEM_PROMPT


# ---------------------------------------------------------------- approve
def test_approve_updates_schedule_via_replace_and_closes_siblings(world):
    i = world.gen(TOY_DAY_DEC17)
    top = i["run"]["suggestions"][0]
    before = world.alloc(i["allocation_id"])
    r = world.c.post(f"/api/recommendations/{top['id']}/approve")
    assert r.status_code == 200 and r.json()["elf"] == top["name"]
    gone = world.alloc(i["allocation_id"])                           # the sick elf's row: unscheduled, baseline kept
    assert gone["position_id"] is None and gone["start_time"] is None and gone["baseline_position"] == before["baseline_position"]
    placed = dict(world.conn.execute("SELECT * FROM elf_allocations WHERE position_id=?", (i["slot"]["id"],)).fetchone())
    assert placed["elf_id"] == top["elf_id"] and placed["production_date"] == before["production_date"]
    assert (placed["start_time"], placed["end_time"]) == (before["start_time"], before["end_time"])     # snapped to the shift
    assert placed["allocation_label"].startswith(top["name"] + " - Toy Assembly #")
    assert next(x for x in world.snap()["slots"] if x["id"] == i["slot"]["id"])["elf_id"] == top["elf_id"]
    assert world.issue(1)["status"] == "resolved"
    statuses = {r["rank"]: r["status"] for r in world.conn.execute("SELECT rank, status FROM scheduling_recommendations WHERE issue_id=1")}
    assert statuses[1] == "approved" and set(statuses.values()) <= {"approved", "not_chosen"}
    actions_logged = [a["action"] for a in world.snap()["audit"]]
    assert "recommendation_approved" in actions_logged and "elf_replaced" in actions_logged
    assert world.c.post(f"/api/recommendations/{top['id']}/approve").status_code == 400   # can't approve twice


def test_nothing_changes_before_approval(world):
    i = world.gen(TOY_DAY_DEC17)
    a = world.alloc(i["allocation_id"])
    assert a["elf_id"] == world.elf_id("Bramble") and a["position_id"] == i["slot"]["id"]   # row untouched...
    assert next(x for x in world.snap()["slots"] if x["id"] == i["slot"]["id"])["elf_id"] is None   # ...but nobody works it


def test_approval_blocks_a_double_booking_that_snuck_in(world, monkeypatch):
    """Defense in depth: even if staleness tracking missed something, approval re-proves the hard rules."""
    i = world.gen(TOY_DAY_DEC17)
    top = i["run"]["suggestions"][0]
    other = world.conn.execute(
        """SELECT p.position_id FROM required_positions p WHERE p.shift_date=? AND p.shift_name=? AND p.position_id<>?
           AND NOT EXISTS (SELECT 1 FROM elf_allocations a WHERE a.position_id=p.position_id AND a.elf_id=?) LIMIT 1""",
        (i["slot"]["date"], i["slot"]["shift"], i["slot"]["id"], top["elf_id"])).fetchone()
    world.conn.execute("UPDATE elf_allocations SET elf_id=? WHERE position_id=?", (top["elf_id"], other["position_id"]))
    world.conn.commit()
    monkeypatch.setattr(service, "refresh_staleness", lambda conn: 0)   # pretend the stale flag was missed
    before = world.state()
    r = world.c.post(f"/api/recommendations/{top['id']}/approve")
    assert r.status_code == 422 and "hard rule" in r.json()["error"]
    assert world.state() == before                                    # nothing moved, all-or-nothing


# ---------------------------------------------------------------- staleness
def test_changes_mark_options_out_of_date_and_block_approval(world):
    i = world.gen(TOY_DAY_DEC17)
    top = i["run"]["suggestions"][0]
    r = world.c.post("/api/absences", json={"elf_id": top["elf_id"], "reason": "sick", "start_date": i["slot"]["date"]})
    assert r.status_code == 200
    j = world.issue(TOY_DAY_DEC17)
    assert j["run"]["status"] == "stale" and "call-out" in j["run"]["stale_reason"]
    assert all(s["status"] == "stale" for s in j["run"]["suggestions"])
    blocked = world.c.post(f"/api/recommendations/{top['id']}/approve")
    assert blocked.status_code == 409 and "Out of date" in blocked.json()["error"]
    assert world.alloc(i["allocation_id"])["elf_id"] == world.elf_id("Bramble") and world.alloc(i["allocation_id"])["position_id"] == i["slot"]["id"]
    fresh = world.gen(TOY_DAY_DEC17)
    assert fresh["run"]["status"] == "current"
    assert top["name"] not in [s["name"] for s in fresh["run"]["suggestions"]]
    assert world.c.post(f"/api/recommendations/{fresh['run']['suggestions'][0]['id']}/approve").status_code == 200


def test_approving_one_gap_marks_other_affected_recommendations_stale(world):
    ids = []
    for name in ("Ivy Lindqvist", "Sprig Calloway"):                  # four gaps on Sat Dec 19
        ids += world.c.post("/api/absences", json={"elf_id": world.elf_id(name), "reason": "sick", "start_date": "2026-12-19"}).json()["issue_ids"]
    runs = {i: world.gen(i) for i in ids}
    first = runs[ids[0]]["run"]["suggestions"][0]
    assert world.c.post(f"/api/recommendations/{first['id']}/approve").status_code == 200
    for i in ids[1:]:                                                 # same day: assignments around it changed
        other = world.issue(i)
        assert other["run"]["status"] == "stale" and all(s["status"] == "stale" for s in other["run"]["suggestions"])
        assert world.c.post(f"/api/recommendations/{other['run']['suggestions'][0]['id']}/approve").status_code == 409


def test_a_far_away_day_is_not_marked_stale(world):
    far = world.gen(1)                                                # Dec 17
    near = world.gen(3)                                               # Dec 19: two days away
    assert world.c.post(f"/api/recommendations/{near['run']['suggestions'][0]['id']}/approve").status_code == 200
    assert world.issue(1)["run"]["status"] == "current"               # not affected, so not needlessly invalidated


def test_shift_limit_change_makes_options_stale(world):
    i = world.gen(TOY_DAY_DEC17)
    eid = i["run"]["suggestions"][0]["elf_id"]
    assert world.c.patch(f"/api/elves/{eid}", json={"max_shifts_per_day": 1}).status_code == 200
    assert world.issue(1)["run"]["status"] == "stale"


def test_no_eligible_run_also_goes_stale_when_inputs_change(world):
    world.gen(FLIGHT_NIGHT_DEC19)
    world.c.patch("/api/elves/1", json={"days_off": ["Sun"]})        # any roster change
    assert world.issue(2)["run"]["status"] == "stale"


# ---------------------------------------------------------------- reject / dismiss / cancel
def test_rejected_elf_is_never_offered_again(world):
    i = world.gen(TOY_DAY_DEC17)
    top = i["run"]["suggestions"][0]
    assert world.c.post(f"/api/recommendations/{top['id']}/reject", json={"reason": "needed elsewhere"}).status_code == 200
    again = world.gen(TOY_DAY_DEC17)
    assert top["name"] not in [s["name"] for s in again["run"]["suggestions"]]
    assert any(x["reason"] == "rejected" and x["name"] == top["name"] for x in again["run"]["excluded"])
    assert world.conn.execute("SELECT status FROM scheduling_recommendations WHERE recommendation_id=?",
                              (top["id"],)).fetchone()["status"] == "rejected"      # history kept


def test_rejecting_everything_declines_the_run_then_dismiss_and_reopen(world):
    i = world.gen(TOY_DAY_DEC17)
    for s in i["run"]["suggestions"]:
        world.c.post(f"/api/recommendations/{s['id']}/reject")
    assert world.issue(1)["run"]["status"] == "declined"
    assert world.act("DismissIssue", issue_id=1, reason="run short").status_code == 200
    assert world.issue(1)["status"] == "left_uncovered"
    assert next(x for x in world.snap()["slots"] if x["id"] == i["slot"]["id"])["elf_id"] is None
    assert world.act("ReopenIssue", issue_id=1).status_code == 200
    j = world.issue(1)
    assert j["status"] == "open" and j["run"] is None or j["run"]["status"] != "current"   # no auto-ranking on reopen


def test_dismiss_works_from_no_eligible(world):
    world.gen(FLIGHT_NIGHT_DEC19)
    assert world.act("DismissIssue", issue_id=2).status_code == 200
    assert world.issue(2)["status"] == "left_uncovered"


def test_cancel_absence_restores_original_elf(world):
    r = world.c.post("/api/absences", json={"elf_id": world.elf_id("Pepper"), "reason": "sick", "start_date": "2026-12-18"})
    ids = r.json()["issue_ids"]
    assert ids
    out = world.c.post(f"/api/absences/{r.json()['absence_id']}/cancel").json()
    assert out["restored"] == len(ids)
    assert all(world.issue(i)["status"] == "cancelled" for i in ids)
    slots = {x["id"]: x["elf_id"] for x in world.snap()["slots"]}
    for i in ids:
        assert slots[next(x for x in world.snap()["issues"] if x["id"] == i)["slot"]["id"]] == world.elf_id("Pepper")


# ---------------------------------------------------------------- recording call-outs
def test_sick_call_opens_one_issue_per_position_and_picks_no_replacement(world):
    e = world.elf_id("Tinsel")
    n = world.conn.execute("SELECT COUNT(*) c FROM effective_allocations WHERE elf_id=? AND production_date BETWEEN '2026-12-17' AND '2026-12-20'",
                           (e,)).fetchone()["c"]
    r = world.c.post("/api/absences", json={"elf_id": e, "reason": "sick", "start_date": "2026-12-17", "end_date": "2026-12-20"})
    assert len(r.json()["issue_ids"]) == n
    for iid in r.json()["issue_ids"]:
        i = world.issue(iid)
        assert i["status"] == "open" and i["run"] is None and i["outcome"] == "pending"
    assert world.ctx.llm.calls == []                                 # recording a call-out never touches the model
    assert world.conn.execute("SELECT COUNT(*) c FROM scheduling_recommendations").fetchone()["c"] == 0


def test_call_out_validation(world):
    ok = {"elf_id": world.elf_id("Tinsel"), "reason": "sick"}
    assert world.c.post("/api/absences", json={**ok, "start_date": "2026-12-10"}).status_code == 400        # before today
    assert world.c.post("/api/absences", json={**ok, "start_date": "2026-12-18", "end_date": "2026-12-17"}).status_code == 400
    assert world.c.post("/api/absences", json={**ok, "start_date": "2026-12-18", "shifts": ["Brunch"]}).status_code == 400
    assert world.c.post("/api/absences", json={**ok, "start_date": "18/12/2026"}).status_code == 422          # schema
    assert world.c.post("/api/absences", json={"elf_id": 999, "reason": "sick", "start_date": "2026-12-18"}).status_code == 404
    assert world.c.post("/api/absences", json={**ok, "reason": "bored", "start_date": "2026-12-18"}).status_code == 422


def test_unknown_ids_are_404(world):
    assert world.c.post("/api/recommendations/999/approve").status_code == 404
    assert world.c.post("/api/issues/999/regenerate").status_code == 404
    assert world.c.patch("/api/elves/999", json={"max_shifts_per_day": 1}).status_code == 404
    assert world.c.get("/api/elves/1/check/9999").status_code == 404
    assert world.c.get("/api/issues/999/eligible").status_code == 404


def test_patch_elf_validation(world):
    assert world.c.patch("/api/elves/1", json={"max_shifts_per_day": 7}).status_code == 422
    assert world.c.patch("/api/elves/1", json={"days_off": ["Funday"]}).status_code == 400
    assert world.c.patch("/api/elves/1", json={}).status_code == 400
    assert world.c.patch("/api/elves/1", json={"days_off": ["Sun", "Sat"]}).status_code == 200
    assert world.conn.execute("SELECT days_off d FROM elves WHERE elf_id=1").fetchone()["d"] == "Sat;Sun"
    assert world.c.patch("/api/elves/1", json={"max_shifts_per_day": None}).status_code == 200


# ---------------------------------------------------------------- app plumbing
def test_reset_endpoint_restores_seed(world):
    world.gen(TOY_DAY_DEC17)
    assert world.c.post("/api/admin/reset").status_code == 200
    s = world.snap()
    assert len(s["issues"]) == 3 and all(i["run"] is None for i in s["issues"]) and s["audit"] == [] and len(s["elves"]) == 31


def test_reset_disabled_by_default(make_world):
    assert make_world(enable_reset=False).c.post("/api/admin/reset").status_code == 403


def test_restart_does_not_reseed_over_changes(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from conftest import ScoreOrderLLM, make_settings
    st = make_settings(tmp_path)
    with TestClient(create_app(st, llm=ScoreOrderLLM())) as c:
        c.post("/api/issues/1/regenerate")
    with TestClient(create_app(st)) as c:
        assert c.get("/api/snapshot").json()["issues"][0]["run"] is not None


def test_ui_and_docs_are_served(world):
    r = world.c.get("/")
    assert r.status_code == 200 and "Staffing Console" in r.text
    assert world.c.get("/docs").status_code == 200 and world.c.get("/openapi.json").status_code == 200
    assert world.c.get("/favicon.ico").status_code == 200
    assert world.c.get("/api/health").json()["status"] == "ok"
