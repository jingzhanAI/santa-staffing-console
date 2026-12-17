"""Hard rules, checked against an independent oracle built straight from the raw CSVs."""
import csv
from collections import defaultdict
from datetime import date

from app import rules
from conftest import RAW

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def load(fn):
    with open(RAW / fn, newline="") as f:
        return list(csv.DictReader(f))


def oracle(elf, pos, others_that_day, absent_ids_by_date, default_max=2):
    """Re-implementation from the written rules, sharing no code with app.rules."""
    skills = {k: int(v) for k, v in (p.rsplit(":", 1) for p in elf["skills"].split(";"))}
    if skills.get(pos["required_skill"], 0) < int(pos["min_skill_level"]):
        return False
    wd = DAYS[date.fromisoformat(pos["shift_date"]).weekday()]
    if wd in elf["days_off"].split(";") or pos["shift_name"] not in (elf["primary_shift"], elf["alternate_shift"]):
        return False
    if elf["elf_id"] in absent_ids_by_date.get(pos["shift_date"], set()):
        return False
    if any(o["shift_name"] == pos["shift_name"] for o in others_that_day):
        return False
    cap = int(elf["max_shifts_per_day"] or default_max)
    return len(others_that_day) + 1 <= cap and elf["is_active"] == "1"


def test_every_elf_for_every_position_matches_oracle(make_world):
    world = make_world(scenario_file=None)             # exactly the raw CSVs, no demo overlay
    elves, positions = load("raw_elves.csv"), load("raw_required_positions.csv")
    issues = load("raw_staffing_issues.csv")
    pos_by_id = {p["position_id"]: p for p in positions}
    uncovered_alloc = {i["allocation_id"] for i in issues}
    alloc = [a for a in load("raw_elf_allocations.csv") if a["allocation_id"] not in uncovered_alloc]
    by_elf_day = defaultdict(list)
    for a in alloc:
        by_elf_day[(a["elf_id"], a["production_date"])].append(pos_by_id[a["position_id"]])
    absent = defaultdict(set)                     # the seeded sick calls cover whole days
    for i in issues:
        d = date.fromisoformat(i["absence_start"])
        while d <= date.fromisoformat(i["absence_end"]):
            absent[d.isoformat()].add(i["reported_elf_id"])
            d = date.fromordinal(d.toordinal() + 1)
    mismatches, eligible_total = [], 0
    for e in elves:
        for p in positions:
            others = [o for o in by_elf_day[(e["elf_id"], p["shift_date"])] if o["position_id"] != p["position_id"]]
            want = oracle(e, p, others, absent)
            got = rules.evaluate(world.conn, int(e["elf_id"]), int(p["position_id"]), require_vacant=False)["eligible"]
            eligible_total += got
            if want != got:
                mismatches.append((e["elf_name"], p["position_id"], want, got))
    assert not mismatches, mismatches[:5]
    assert eligible_total > 0                     # the oracle isn't vacuously agreeing on "nobody"


def test_all_checks_reported_even_when_one_fails(world):
    # Bramble (Toy Assembly 5, off Sat/Sun) vs. a Saturday Night Flight Ops position: several failures at once
    row = world.conn.execute("""SELECT p.position_id FROM required_positions p JOIN work_centers w USING(work_center_id)
                                WHERE w.work_center_name='Flight Ops' AND p.shift_date='2026-12-19' AND p.shift_name='Night'
                                LIMIT 1""").fetchone()
    ev = rules.evaluate(world.conn, world.elf_id("Bramble"), row["position_id"])
    assert not ev["eligible"]
    assert {c["check"] for c in ev["checks"]} >= {"skill_level", "weekly_pattern", "not_absent", "not_double_booked", "daily_limit"}
    failed = {c["check"] for c in ev["failed"]}
    assert "skill_level" in failed and "weekly_pattern" in failed
    assert all(c["detail"] for c in ev["checks"])


def test_vacancy_is_a_hard_rule(world):
    busy = world.conn.execute("SELECT position_id, elf_id FROM elf_allocations WHERE position_id=1").fetchone()
    other = world.conn.execute("SELECT elf_id FROM elves WHERE elf_id<>? LIMIT 1", (busy["elf_id"],)).fetchone()["elf_id"]
    ev = rules.evaluate(world.conn, other, 1)
    assert any(c["check"] == "position_vacant" and not c["passed"] for c in ev["checks"])
    assert rules.find_eligible(world.conn, 1)["eligible"] == []      # a staffed position has no eligible replacement
    assert rules.evaluate(world.conn, other, 1, require_vacant=False)["checks"][0]["check"] != "position_vacant"


def test_time_overlap_is_checked_on_real_clock_times(world):
    c = world.conn
    assert rules.shift_interval(c, "2026-12-14", "Night")[1] == rules.shift_interval(c, "2026-12-15", "Day")[0]   # touching, not overlapping
    d, e = rules.shift_interval(c, "2026-12-14", "Day"), rules.shift_interval(c, "2026-12-14", "Evening")
    assert d[1] == e[0]                                              # back-to-back
    pos = rules.position_row(c, 1)                                   # Mon Dec 14 Day
    holder = c.execute("SELECT elf_id FROM elf_allocations WHERE position_id=1").fetchone()["elf_id"]
    assert rules.overlapping_allocations(c, holder, pos) == []       # the elf's own row is excluded
    twin = c.execute("SELECT position_id FROM required_positions WHERE shift_date=? AND shift_name='Day' AND position_id<>1 LIMIT 1",
                     (pos["date"],)).fetchone()["position_id"]
    assert rules.overlapping_allocations(c, holder, rules.position_row(c, twin))      # same shift twice overlaps


def test_daily_limit_blocks_a_second_shift_for_a_one_shift_elf(world):
    pip = world.elf_id("Pip")
    assert world.conn.execute("SELECT max_shifts_per_day m FROM elves WHERE elf_id=?", (pip,)).fetchone()["m"] == 1
    a = world.conn.execute("""SELECT a.production_date d, p.shift_name s FROM elf_allocations a
                              JOIN required_positions p USING(position_id) WHERE a.elf_id=? LIMIT 1""", (pip,)).fetchone()
    other = world.conn.execute(
        """SELECT p.position_id FROM required_positions p WHERE p.shift_date=? AND p.shift_name<>? LIMIT 1""",
        (a["d"], a["s"])).fetchone()
    ev = rules.evaluate(world.conn, pip, other["position_id"])
    assert any(c["check"] == "daily_limit" and not c["passed"] for c in ev["checks"])


def test_default_max_applies_when_blank(world):
    e = world.conn.execute("SELECT * FROM elves WHERE max_shifts_per_day IS NULL LIMIT 1").fetchone()
    assert rules.effective_max(world.conn, e) == 2


def test_parse_skills():
    assert rules.parse_skills('["Toy Assembly:5","QC Inspection:3"]') == {"Toy Assembly": 5, "QC Inspection": 3}
    assert rules.parse_skills(None) == {}
