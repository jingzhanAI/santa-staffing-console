"""Hard rules. Pure SQL reads: no AI, no side effects.

An elf may fill a position only if ALL of these hold:
  1. skill        - has the work center's required skill at or above its minimum level
  2. availability - (a) the weekly pattern covers this weekday + shift
                        (works primary_shift and alternate_shift on every weekday not in days_off)
                    (b) no active sick/leave record covers this date + shift
                    (c) not already working another position on that same shift
  3. shift_limit  - the assignment would not push them past their max shifts for that day

Every check is evaluated (no short-circuit) so the UI can show a complete proof, and so a
"nobody qualified" answer can say exactly what blocked each elf.
"""
import json
from datetime import date, datetime, timedelta

from .util import NotFound

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
ACTIVE_STATES = ("open", "no_eligible")                        # still waiting for a decision
UNCOVERED_STATES = ("open", "no_eligible", "left_uncovered")   # the allocation's elf is NOT working the position


def get_setting(conn, key, default=None):
    r = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def default_max_shifts(conn) -> int:
    return int(get_setting(conn, "default_max_shifts_per_day", "2"))


def effective_max(conn, elf) -> int:
    return elf["max_shifts_per_day"] or default_max_shifts(conn)


def parse_skills(skills_json: str) -> dict:
    """['Toy Assembly:5', 'QC Inspection:3'] (JSON text) -> {'Toy Assembly': 5, 'QC Inspection': 3}"""
    out = {}
    for s in json.loads(skills_json or "[]"):
        name, _, lvl = s.rpartition(":")
        out[name] = int(lvl)
    return out


def days_off(elf) -> set:
    return {d.strip() for d in (elf["days_off"] or "").split(";") if d.strip()}


def works(elf, weekday: int, shift: str) -> bool:
    """Weekly pattern: usual or alternate shift on a weekday that is not a day off."""
    return DAYS[weekday] not in days_off(elf) and shift in (elf["primary_shift"], elf["alternate_shift"])


def day_label(d: str) -> str:
    return date.fromisoformat(d).strftime("%a %b %-d")


def position_row(conn, position_id) -> dict:
    """A position plus its allocation and who *effectively* holds it (None if uncovered)."""
    r = conn.execute(
        """SELECT p.position_id, p.work_center_id, p.shift_date AS date, p.shift_name AS shift, p.position_no,
                  p.required_skill, p.min_skill_level AS min_level, wc.work_center_name AS work_center,
                  a.allocation_id, a.elf_id AS allocated_elf_id,
                  (SELECT 1 FROM staffing_issues i WHERE i.allocation_id=a.allocation_id
                     AND i.status IN ('open','no_eligible','left_uncovered') LIMIT 1) AS uncovered
           FROM required_positions p JOIN work_centers wc ON wc.work_center_id=p.work_center_id
           LEFT JOIN elf_allocations a ON a.position_id=p.position_id
           WHERE p.position_id=?""", (position_id,)).fetchone()
    if not r:
        raise NotFound(f"position {position_id} not found")
    d = dict(r)
    d["elf_id"] = None if (d["allocation_id"] is None or d["uncovered"]) else d["allocated_elf_id"]   # who is really working it
    return d


def same_day_allocations(conn, elf_id, date_, exclude_position=None):
    return [dict(r) for r in conn.execute(
        """SELECT a.allocation_id, p.position_id, p.shift_name AS shift, wc.work_center_name AS work_center
           FROM effective_allocations a JOIN required_positions p ON p.position_id=a.position_id
           JOIN work_centers wc ON wc.work_center_id=p.work_center_id
           WHERE a.elf_id=? AND a.production_date=? AND p.position_id IS NOT ? ORDER BY p.shift_name""",
        (elf_id, date_, exclude_position))]


def shift_interval(conn, date_: str, shift: str):
    """(start, end) datetimes for a shift on a date; a shift whose end is not after its start (Night) ends next day."""
    r = conn.execute("SELECT start_time, end_time FROM shifts WHERE shift_name=?", (shift,)).fetchone()
    start = datetime.fromisoformat(f"{date_}T{r['start_time']}")
    end = datetime.fromisoformat(f"{date_}T{r['end_time']}")
    return start, end + timedelta(days=1) if end <= start else end


def overlapping_allocations(conn, elf_id, pos) -> list:
    """Other effective assignments of this elf whose real clock times overlap the position's shift.
    Looks one day either side so a Night shift that runs past midnight is compared with the next morning."""
    a0, a1 = shift_interval(conn, pos["date"], pos["shift"])
    lo = (date.fromisoformat(pos["date"]) - timedelta(days=1)).isoformat()
    hi = (date.fromisoformat(pos["date"]) + timedelta(days=1)).isoformat()
    out = []
    for o in conn.execute(
            """SELECT p.position_id, p.shift_date, p.shift_name, wc.work_center_name AS work_center
               FROM effective_allocations a JOIN required_positions p ON p.position_id=a.position_id
               JOIN work_centers wc ON wc.work_center_id=p.work_center_id
               WHERE a.elf_id=? AND p.shift_date BETWEEN ? AND ? AND p.position_id<>?""", (elf_id, lo, hi, pos["position_id"])):
        b0, b1 = shift_interval(conn, o["shift_date"], o["shift_name"])
        if a0 < b1 and b0 < a1:
            out.append(dict(o))
    return out


def _name(conn, elf_id):
    r = conn.execute("SELECT elf_name FROM elves WHERE elf_id=?", (elf_id,)).fetchone()
    return r["elf_name"] if r else f"elf {elf_id}"


def find_eligible(conn, position_id: int) -> dict:
    """Every active elf checked against every hard rule for one position.

    Eligible = right skill, not sick, available that shift (primary_shift is only a preference: the primary OR the
    alternate shift qualifies), under their daily shift limit, no overlapping shift times, position vacant.
    """
    pos = position_row(conn, position_id)
    eligible, ineligible = [], []
    for e in conn.execute("SELECT elf_id, elf_name FROM elves WHERE is_active=1 ORDER BY elf_id"):
        ev = evaluate(conn, e["elf_id"], position_id)
        row = {"elf_id": e["elf_id"], "name": e["elf_name"], "checks": ev["checks"], "skill_level": ev["skill_level"],
               "min_level": ev["min_level"]}
        if ev["eligible"]:
            eligible.append(row)
        else:
            ineligible.append({**row, "failed": [{"rule": c["rule"], "check": c["check"], "detail": c["detail"]} for c in ev["failed"]]})
    return {"position": pos, "eligible": eligible, "ineligible": ineligible}


def evaluate(conn, elf_id: int, position_id: int, require_vacant: bool = True) -> dict:
    """Return {'eligible', 'checks', 'failed', 'skill_level', 'min_level'} for putting elf_id in position_id."""
    pos = position_row(conn, position_id)
    elf = conn.execute("SELECT * FROM elves WHERE elf_id=?", (elf_id,)).fetchone()
    if not elf:
        raise NotFound(f"elf {elf_id} not found")
    wd = date.fromisoformat(pos["date"]).weekday()
    when = f"{day_label(pos['date'])} {pos['shift']}"
    checks = []

    def add(rule, check, passed, detail):
        checks.append({"rule": rule, "check": check, "passed": bool(passed), "detail": detail})

    # 0a. the position must be vacant (nobody is really working it). Overwriting a working elf is never allowed.
    if require_vacant:
        if pos["elf_id"] is None:
            add("availability", "position_vacant", True, "Position is vacant")
        else:
            add("availability", "position_vacant", False, f"Position is already worked by {_name(conn, pos['elf_id'])}")

    # 0. only active elves (reported only when it fails, so proofs stay short)
    if not elf["is_active"]:
        add("availability", "active", False, f"{elf['elf_name']} is not an active elf")

    # 1. skill ---------------------------------------------------------------
    skills = parse_skills(elf["skills"])
    lvl = skills.get(pos["required_skill"], 0)
    if pos["required_skill"] not in skills:
        add("skill", "skill_level", False,
            f"No {pos['required_skill']} skill on file (needs level {pos['min_level']}+)")
    else:
        add("skill", "skill_level", lvl >= pos["min_level"],
            f"{pos['required_skill']} level {lvl} (needs {pos['min_level']}+)")

    # 2a. weekly pattern -------------------------------------------------------
    if works(elf, wd, pos["shift"]):
        add("availability", "weekly_pattern", True, f"Available for {DAYS[wd]} {pos['shift']} shifts")
    elif DAYS[wd] in days_off(elf):
        add("availability", "weekly_pattern", False,
            f"Not available for {DAYS[wd]} {pos['shift']} shifts (off on {DAYS[wd]}s)")
    else:
        usual = [s for s in (elf["primary_shift"], elf["alternate_shift"]) if s]
        add("availability", "weekly_pattern", False,
            f"Not available for {DAYS[wd]} {pos['shift']} shifts (only {', '.join(sorted(usual))})")

    # 2b. sick / leave ---------------------------------------------------------
    blocking = None
    for a in conn.execute("SELECT * FROM absences WHERE elf_id=? AND status='active' AND start_date<=? AND end_date>=?",
                          (elf_id, pos["date"], pos["date"])):
        shifts = json.loads(a["shifts"]) if a["shifts"] else None
        if shifts is None or pos["shift"] in shifts:
            blocking = a
            break
    if blocking:
        what = "Out sick" if blocking["reason"] == "sick" else "On leave"
        add("availability", "not_absent", False, f"{what} for the {pos['shift']} shift on {day_label(pos['date'])}")
    else:
        add("availability", "not_absent", True, "Not sick or on leave for this shift")

    # 2c. no overlapping shift times (back-to-back is fine: Day 06-14 then Evening 14-22) ---------
    clash = overlapping_allocations(conn, elf_id, pos)
    if clash:
        c = clash[0]
        add("availability", "not_double_booked", False,
            f"Shift times overlap: already working {c['work_center']} {c['shift_name']} on {day_label(c['shift_date'])}")
    else:
        add("availability", "not_double_booked", True, "No overlapping shift times")

    others = same_day_allocations(conn, elf_id, pos["date"], position_id)
    # 3. daily shift limit ---------------------------------------------------
    cap, after = effective_max(conn, elf), len(others) + 1
    if after > cap:
        add("shift_limit", "daily_limit", False,
            f"Already works {len(others)} shift(s) on {day_label(pos['date'])}; this would be {after}, max is {cap}")
    else:
        add("shift_limit", "daily_limit", True,
            f"Would work {after} of max {cap} shift(s) on {day_label(pos['date'])}")

    failed = [c for c in checks if not c["passed"]]
    return {"elf_id": elf_id, "eligible": not failed, "checks": checks, "failed": failed,
            "skill_level": lvl, "min_level": pos["min_level"]}
