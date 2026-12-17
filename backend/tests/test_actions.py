"""The action types, the strict AI contract, and branches."""
import json

import pytest

from app import actions
from app.ranking import validate_answer

EXPECTED = {"ResetDemo", "MarkElfSick", "ReplaceElf", "PlaceElf", "UnassignElf",
            "GenerateRecommendations", "ApproveRecommendation", "RejectRecommendation", "DismissIssue", "ReopenIssue"}


def alloc_rows(world, where="1=1"):
    return [dict(r) for r in world.conn.execute(f"SELECT * FROM elf_allocations WHERE {where} ORDER BY allocation_id")]


def vacate(world, issue_id):
    """Position of a seeded issue (vacant: its sick elf has an open issue)."""
    return world.issue(issue_id)["slot"]["id"]


# ---------------------------------------------------------------- registry
def test_action_types_are_listed(world):
    r = world.c.get("/api/actions").json()
    assert {a["name"] for a in r} == EXPECTED
    assert all(a["summary"] and a["edits"] is not None for a in r)
    assert {a["name"] for a in r if a["uses_ai"]} == {"GenerateRecommendations"}
    assert world.act("Nope").status_code == 404
    assert world.act("PlaceElf", elf_id=1).status_code == 400            # missing parameter


# ---------------------------------------------------------------- ReplaceElf
def test_replace_is_one_edit(world):
    pos = vacate(world, 1)                                               # Toy Assembly Day Dec 17, Bramble sick
    old = alloc_rows(world, f"position_id={pos}")[0]
    cand = world.c.get("/api/issues/1/eligible").json()["eligible"][0]["elf_id"]
    r = world.act("ReplaceElf", position_id=pos, new_elf_id=cand)
    assert r.status_code == 200, r.text
    assert alloc_rows(world, f"allocation_id={old['allocation_id']}")[0]["position_id"] is None      # sick elf -> unscheduled
    now_in = alloc_rows(world, f"position_id={pos}")
    assert len(now_in) == 1 and now_in[0]["elf_id"] == cand
    assert (now_in[0]["start_time"], now_in[0]["end_time"]) == (old["start_time"], old["end_time"])
    assert world.issue(1)["status"] == "resolved"


def test_replace_is_atomic(world, monkeypatch):
    pos = vacate(world, 1)
    cand = world.c.get("/api/issues/1/eligible").json()["eligible"][0]["elf_id"]
    before = world.state()

    def boom(*a, **k):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(actions, "_place", boom)                         # fail AFTER the sick elf was unassigned
    with pytest.raises(RuntimeError):
        actions.replace_elf(world.conn, pos, cand)
    assert world.state() == before


def test_replace_refuses_an_ineligible_elf_and_changes_nothing(world):
    pos = vacate(world, 1)
    ivy = world.elf_id("Ivy Lindqvist")                                  # Evening/Day elf with no Toy Assembly skill
    before = world.state()
    r = world.act("ReplaceElf", position_id=pos, new_elf_id=ivy)
    assert r.status_code == 422 and "hard rule" in r.json()["error"]
    assert world.state() == before


def test_replace_refuses_an_occupied_position(world):
    working = alloc_rows(world, "allocation_id=1")[0]                    # Bramble works it: not vacant
    r = world.act("ReplaceElf", position_id=working["position_id"], new_elf_id=world.elf_id("Pepper"))
    assert r.status_code == 409 and "only a vacant position" in r.json()["error"]


# ---------------------------------------------------------------- PlaceElf / UnassignElf
def test_unassign_then_place_snaps_to_shift_times(world):
    row = alloc_rows(world, "allocation_id=105")[0]                      # Shimmer, Gift Wrapping Night Sat Dec 19
    assert (row["start_time"], row["end_time"]) == ("22:00", "06:00")
    assert world.act("UnassignElf", allocation_id=105).status_code == 200
    gone = alloc_rows(world, "allocation_id=105")[0]
    assert gone["position_id"] is None and gone["start_time"] is None and gone["end_time"] is None
    assert "Unscheduled" in gone["allocation_label"] and gone["baseline_position"] == row["position_id"]
    assert world.act("UnassignElf", allocation_id=105).status_code == 400      # already unscheduled
    gumdrop = world.elf_id("Sprig Calloway")
    pos = row["position_id"]
    r = world.act("PlaceElf", elf_id=gumdrop, position_id=pos)
    assert r.status_code == 200 and (r.json()["start_time"], r.json()["end_time"]) == ("22:00", "06:00")


def test_place_never_overwrites_an_occupied_position(world):
    before = world.state()
    r = world.act("PlaceElf", elf_id=world.elf_id("Pepper"), position_id=1)    # Bramble's position
    assert r.status_code == 409 and "occupied" in r.json()["error"]
    assert world.state() == before


def test_place_reuses_the_elfs_unscheduled_row(world):
    world.act("UnassignElf", allocation_id=105)                          # Shimmer now has an unscheduled row for Dec 19
    n = world.conn.execute("SELECT COUNT(*) c FROM elf_allocations").fetchone()["c"]
    world.act("PlaceElf", elf_id=world.elf_id("Shimmer"), position_id=alloc_rows(world, "allocation_id=105")[0]["baseline_position"])
    assert world.conn.execute("SELECT COUNT(*) c FROM elf_allocations").fetchone()["c"] == n     # no extra row
    assert alloc_rows(world, "allocation_id=105")[0]["position_id"] is not None


def test_place_for_a_reserve_adds_a_row_without_baseline(world):
    world.act("UnassignElf", allocation_id=105)
    pos = alloc_rows(world, "allocation_id=105")[0]["baseline_position"]
    n = world.conn.execute("SELECT COUNT(*) c FROM elf_allocations").fetchone()["c"]
    world.act("PlaceElf", elf_id=world.elf_id("Ivy Lindqvist"), position_id=pos)
    assert world.conn.execute("SELECT COUNT(*) c FROM elf_allocations").fetchone()["c"] == n + 1
    assert alloc_rows(world, f"position_id={pos}")[0]["baseline_position"] is None


def test_unique_index_also_blocks_it_at_the_database_level(world):
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        world.conn.execute("UPDATE elf_allocations SET position_id=1 WHERE allocation_id=2")


# ---------------------------------------------------------------- ResetDemo
def test_reset_restores_baseline_and_clears_everything(world):
    baseline = alloc_rows(world)
    ids = []
    for name in ("Tinsel", "Ivy Lindqvist"):
        ids += world.act("MarkElfSick", elf_id=world.elf_id(name), start_date="2026-12-19").json()["issue_ids"]
    world.gen(ids[0])
    top = world.issue(ids[0])["run"]["suggestions"][0]
    assert world.c.post(f"/api/recommendations/{top['id']}/approve").status_code == 200
    world.act("UnassignElf", allocation_id=105)
    assert alloc_rows(world) != baseline
    r = world.act("ResetDemo")
    assert r.status_code == 200 and r.json()["allocations_restored"] == 126
    after = alloc_rows(world)
    assert after[:126] == baseline                                       # every original row exactly as seeded
    assert all(x["position_id"] is None and x["start_time"] is None for x in after[126:])     # reserves -> unscheduled
    assert world.conn.execute("SELECT COUNT(*) c FROM absences WHERE status='active'").fetchone()["c"] == 0
    assert world.conn.execute("SELECT COUNT(*) c FROM staffing_issues WHERE status IN ('open','no_eligible','left_uncovered')").fetchone()["c"] == 0
    assert world.conn.execute("SELECT COUNT(*) c FROM scheduling_recommendations WHERE status IN ('pending','stale')").fetchone()["c"] == 0
    assert world.conn.execute("SELECT COUNT(*) c FROM recommendation_runs WHERE status IN ('current','stale','declined')").fetchone()["c"] == 0
    assert all(x["elf_id"] is not None for x in after)


def test_reset_is_idempotent(world):
    world.act("ResetDemo")
    first = world.state()["elf_allocations"]
    world.act("ResetDemo")
    assert world.state()["elf_allocations"] == first


# ---------------------------------------------------------------- strict AI contract
def good(cands, n=2):
    return {"summary": "s", "ranking": [{"rank": i, "elf_id": c, "reason": "ok"} for i, c in enumerate(cands[:n], 1)]}


def eligible_ids(world, issue_id):
    return [x["elf_id"] for x in world.c.get(f"/api/issues/{issue_id}/eligible").json()["eligible"]]


BAD = {
    "not json": lambda e, w: "not json at all",
    "empty ranking": lambda e, w: json.dumps({"ranking": []}),
    "invented elf": lambda e, w: json.dumps(good([99999] + e)),
    "real elf but not eligible": lambda e, w: json.dumps(good([w.elf_id("Bramble")] + e)),
    "duplicate": lambda e, w: json.dumps({"ranking": [{"rank": 1, "elf_id": e[0], "reason": "a"}, {"rank": 2, "elf_id": e[0], "reason": "b"}]}),
    "ranks not 1..n": lambda e, w: json.dumps({"ranking": [{"rank": 2, "elf_id": e[0], "reason": "a"}, {"rank": 3, "elf_id": e[1], "reason": "b"}]}),
    "ranks repeat": lambda e, w: json.dumps({"ranking": [{"rank": 1, "elf_id": e[0], "reason": "a"}, {"rank": 1, "elf_id": e[1], "reason": "b"}]}),
    "missing rank": lambda e, w: json.dumps({"ranking": [{"elf_id": e[0], "reason": "a"}]}),
    "empty reason": lambda e, w: json.dumps({"ranking": [{"rank": 1, "elf_id": e[0], "reason": "  "}]}),
    "too many": lambda e, w: json.dumps({"ranking": [{"rank": i, "elf_id": x, "reason": "r"} for i, x in enumerate(e[:3] + [e[0]], 1)]}),
}


@pytest.mark.parametrize("why", BAD)
def test_failed_validation_changes_nothing(make_world, why):
    class Bad:
        model = "bad"

        def __init__(self):
            self.world = None

        def __call__(self, system, user):
            p = json.loads(user)
            return BAD[why]([c["elf_id"] for c in p["eligible_candidates"]], self.world)
    llm = Bad()
    w = make_world(llm=llm)
    llm.world = w
    assert len(eligible_ids(w, 3)) >= 2
    before = w.state()
    r = w.act("GenerateRecommendations", issue_id=3)
    assert r.status_code == 502 and "Nothing was changed" in r.json()["error"]
    assert w.state() == before                                           # no run, no rows, no audit, issue untouched
    assert w.issue(3)["run"] is None and w.issue(3)["status"] == "open"


def test_model_exception_changes_nothing(make_world):
    class Boom:
        model = "boom"

        def __call__(self, s, u):
            raise TimeoutError("slow")
    w = make_world(llm=Boom())
    before = w.state()
    r = w.act("GenerateRecommendations", issue_id=3)
    assert r.status_code == 502 and w.state() == before


def test_no_model_configured_changes_nothing(make_world):
    w = make_world(llm=None)
    before = w.state()
    r = w.act("GenerateRecommendations", issue_id=3)
    assert r.status_code == 503 and "not configured" in r.json()["error"] and w.state() == before


def test_a_failed_regenerate_keeps_the_previous_good_run(world):
    world.gen(3)
    good_state = world.state()

    class Boom:
        model = "boom"

        def __call__(self, s, u):
            raise TimeoutError()
    world.ctx.llm = Boom()
    assert world.act("GenerateRecommendations", issue_id=3).status_code == 502
    assert world.state() == good_state


def test_validate_answer_accepts_a_good_answer_and_orders_by_rank():
    out, summary = validate_answer(json.dumps({"summary": "x", "ranking": [
        {"rank": 2, "elf_id": 5, "reason": "b"}, {"rank": 1, "elf_id": 4, "reason": "a"}]}), {4, 5, 6})
    assert [e for e, _ in out] == [4, 5] and summary == "x"
    with pytest.raises(ValueError):
        validate_answer(json.dumps({"ranking": [{"rank": True, "elf_id": 4, "reason": "a"}]}), {4})
    with pytest.raises(ValueError):
        validate_answer(json.dumps({"ranking": [{"rank": 1, "elf_id": True, "reason": "a"}]}), {1})


def test_manual_llm_adapter_needs_an_answer_file(tmp_path):
    from app.ranking import ManualLLM
    m = ManualLLM(str(tmp_path), "manual")
    with pytest.raises(FileNotFoundError):
        m("sys", json.dumps({"issue_id": 7}))
    assert (tmp_path / "issue_7.prompt.json").exists()
    (tmp_path / "issue_7.response.json").write_text('{"ranking": []}')
    assert m("sys", json.dumps({"issue_id": 7})) == '{"ranking": []}'


# ---------------------------------------------------------------- branches
def test_branch_actions_do_not_touch_main_until_promoted(world):
    main_before = world.state()
    assert world.c.post("/api/branches", json={"name": "try1"}).status_code == 200
    H = {"X-Branch": "try1"}
    assert world.c.post("/api/actions/ResetDemo", json={}, headers=H).status_code == 200
    ids = world.c.post("/api/actions/MarkElfSick", json={"elf_id": world.elf_id("Tinsel"), "start_date": "2026-12-19"}, headers=H).json()["issue_ids"]
    assert world.state() == main_before                                   # main untouched
    d = world.c.get("/api/branches/try1/diff").json()
    assert d["staffing_issues"]["added"] == len(ids) and d["absences"]["added"] >= 1
    assert world.c.post("/api/branches/try1/promote").status_code == 200
    assert world.conn.execute("SELECT COUNT(*) c FROM staffing_issues WHERE status='open'").fetchone()["c"] == len(ids)


def test_branch_discard_and_errors(world):
    assert world.c.post("/api/branches", json={"name": "tmp"}).status_code == 200
    assert world.c.post("/api/branches", json={"name": "tmp"}).status_code == 400          # exists
    assert world.c.post("/api/branches", json={"name": "Bad Name!"}).status_code == 400
    assert world.c.get("/api/branches").json() == ["tmp"]
    assert world.c.delete("/api/branches/tmp").status_code == 200
    assert world.c.get("/api/snapshot", headers={"X-Branch": "tmp"}).status_code == 404
    assert world.c.get("/api/branches/nope/diff").status_code == 404


def test_branches_survive_a_restart(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from conftest import make_settings
    st = make_settings(tmp_path)
    with TestClient(create_app(st)) as c:
        c.post("/api/branches", json={"name": "keep"})
        c.post("/api/actions/ResetDemo", json={}, headers={"X-Branch": "keep"})
    with TestClient(create_app(st)) as c:
        assert c.get("/api/branches").json() == ["keep"]
        assert c.get("/api/datasets/staffing_issues", headers={"X-Branch": "keep"}).json()[0]["status"] == "cancelled"
        assert c.get("/api/datasets/staffing_issues").json()[0]["status"] == "open"
