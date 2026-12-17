"""Action types: the only code paths that edit the schedule or issue state.

Each action runs in ONE transaction (commit on success, rollback on any error) and writes the audit log.
`@action` registers it so `GET /api/actions` can list them and `POST /api/actions/{name}` can run them.
`fn.raw` is the same code without its own commit, for composing actions (ApproveRecommendation -> ReplaceElf)
inside a single transaction.
"""
import functools
import json
from dataclasses import dataclass, field
from datetime import date

from . import rules
from .util import AppError, NotFound, Occupied, RuleViolation, now


@dataclass
class ActionType:
    name: str
    fn: object
    summary: str
    params: dict
    edits: list
    needs_llm: bool = False


REGISTRY: dict[str, ActionType] = {}


def action(name, summary, params, edits, needs_llm=False):
    def deco(fn):
        @functools.wraps(fn)
        def run(conn, *a, **kw):
            try:
                out = fn(conn, *a, **kw)
                conn.commit()
                return out
            except BaseException:
                conn.rollback()
                raise
        run.raw = fn
        REGISTRY[name] = ActionType(name, run, summary, params, edits, needs_llm)
        return run
    return deco


# ------------------------------------------------------------------ helpers
def audit(conn, actor, action_name, detail):
    conn.execute("INSERT INTO audit_log(ts, actor, action, detail) VALUES (?,?,?,?)",
                 (now(), actor, action_name, json.dumps(detail)))


def elf_name(conn, elf_id):
    r = conn.execute("SELECT elf_name FROM elves WHERE elf_id=?", (elf_id,)).fetchone()
    return r["elf_name"] if r else None


def shift_times(conn, shift):
    r = conn.execute("SELECT start_time, end_time FROM shifts WHERE shift_name=?", (shift,)).fetchone()
    return r["start_time"], r["end_time"]


def position_label(conn, elf_id, position_id) -> str:
    """Same pattern as the seeded labels: 'Bramble - Toy Assembly #1 - Day - 2026-12-14'."""
    p = rules.position_row(conn, position_id)
    return f"{elf_name(conn, elf_id)} - {p['work_center']} #{p['position_no']} - {p['shift']} - {p['date']}"


def unscheduled_label(conn, elf_id, day) -> str:
    return f"{elf_name(conn, elf_id)} - Unscheduled - {day}"


def _alloc(conn, allocation_id):
    a = conn.execute("SELECT * FROM elf_allocations WHERE allocation_id=?", (allocation_id,)).fetchone()
    if not a:
        raise NotFound(f"allocation {allocation_id} not found")
    return a


# ------------------------------------------------------------------ 5. unassign / place (snap to shift times)
def _unassign(conn, allocation_id, actor="santa"):
    a = _alloc(conn, allocation_id)
    if a["position_id"] is None:
        raise AppError("This elf is already unscheduled for that row.")
    pos = rules.position_row(conn, a["position_id"])
    conn.execute("UPDATE elf_allocations SET position_id=NULL, start_time=NULL, end_time=NULL, allocation_label=? WHERE allocation_id=?",
                 (unscheduled_label(conn, a["elf_id"], a["production_date"]), allocation_id))
    audit(conn, actor, "elf_unassigned", {"allocation_id": allocation_id, "elf": elf_name(conn, a["elf_id"]),
                                          "was": f"{pos['work_center']} {pos['shift']} {pos['date']}"})
    return {"allocation_id": allocation_id, "elf_id": a["elf_id"], "position_id": None}


def _place(conn, elf_id, position_id, actor="santa"):
    if not conn.execute("SELECT 1 FROM elves WHERE elf_id=?", (elf_id,)).fetchone():
        raise NotFound(f"elf {elf_id} not found")
    pos = rules.position_row(conn, position_id)                       # NotFound if unknown
    held = conn.execute("SELECT allocation_id, elf_id FROM elf_allocations WHERE position_id=?", (position_id,)).fetchone()
    if held:                                                          # never overwrite an occupied position
        raise Occupied(f"Position {position_id} is occupied by {elf_name(conn, held['elf_id'])} (allocation {held['allocation_id']}).")
    start, end = shift_times(conn, pos["shift"])                      # snap to the position's shift times
    row = conn.execute("""SELECT allocation_id FROM elf_allocations WHERE elf_id=? AND production_date=? AND position_id IS NULL
                          ORDER BY allocation_id LIMIT 1""", (elf_id, pos["date"])).fetchone()
    label = position_label(conn, elf_id, position_id)
    if row:                                                           # reuse the elf's unscheduled row for that day
        aid = row["allocation_id"]
        conn.execute("UPDATE elf_allocations SET position_id=?, start_time=?, end_time=?, allocation_label=? WHERE allocation_id=?",
                     (position_id, start, end, label, aid))
    else:                                                             # a reserve / extra row: no baseline_position
        aid = conn.execute("""INSERT INTO elf_allocations(allocation_label, elf_id, production_date, position_id, start_time,
                              end_time, baseline_position) VALUES (?,?,?,?,?,?,NULL)""",
                           (label, elf_id, pos["date"], position_id, start, end)).lastrowid
    audit(conn, actor, "elf_placed", {"allocation_id": aid, "elf": elf_name(conn, elf_id),
                                      "position": f"{pos['work_center']} {pos['shift']} {pos['date']}", "start": start, "end": end})
    return {"allocation_id": aid, "elf_id": elf_id, "position_id": position_id, "start_time": start, "end_time": end}


@action("UnassignElf", "Take an elf off a position: clears position and times, the elf becomes unscheduled for that row.",
        {"allocation_id": "int"}, ["elf_allocations (position_id, start_time, end_time, allocation_label)", "audit_log"])
def unassign_elf(conn, allocation_id, actor="santa"):
    return _unassign(conn, allocation_id, actor)


@action("PlaceElf", "Put an elf into a position and snap to its shift times. Never overwrites an occupied position.",
        {"elf_id": "int", "position_id": "int"}, ["elf_allocations (reuses the elf's unscheduled row or adds a reserve row)", "audit_log"])
def place_elf(conn, elf_id, position_id, actor="santa"):
    return _place(conn, elf_id, position_id, actor)


# ------------------------------------------------------------------ 4. replace (one edit)
@action("ReplaceElf", "One edit: the outgoing (sick) elf goes to unscheduled and the new elf is placed in the position. "
        "Requires the position to be vacant and the new elf to pass every hard rule.",
        {"position_id": "int", "new_elf_id": "int"},
        ["elf_allocations (2 rows)", "staffing_issues (open issue on the position -> resolved)", "issue_meta", "audit_log"])
def replace_elf(conn, position_id, new_elf_id, actor="santa"):
    pos = rules.position_row(conn, position_id)
    if pos["allocation_id"] is None:
        raise AppError("Nobody is assigned to this position, so there is no one to replace. Use PlaceElf.")
    if pos["elf_id"] is not None:
        raise Occupied(f"Position {position_id} is worked by {elf_name(conn, pos['elf_id'])}; only a vacant position can be filled.")
    out_elf = pos["allocated_elf_id"]
    if new_elf_id == out_elf:
        raise AppError("The replacement is the elf being replaced.")
    ev = rules.evaluate(conn, new_elf_id, position_id)
    if not ev["eligible"]:
        raise RuleViolation("Blocked by hard rule: " + "; ".join(c["detail"] for c in ev["failed"]))
    gone = _unassign(conn, pos["allocation_id"], actor)
    came = _place(conn, new_elf_id, position_id, actor)
    issue = conn.execute("SELECT issue_id FROM staffing_issues WHERE allocation_id=? AND status IN ('open','no_eligible','left_uncovered')",
                         (pos["allocation_id"],)).fetchone()
    if issue:
        conn.execute("UPDATE staffing_issues SET status='resolved' WHERE issue_id=?", (issue["issue_id"],))
        conn.execute("INSERT OR REPLACE INTO issue_meta(issue_id,resolution,closed_at) VALUES (?,?,?)",
                     (issue["issue_id"], f"{elf_name(conn, new_elf_id)} placed in {pos['work_center']} ({pos['shift']}, {pos['date']}); "
                      f"{elf_name(conn, out_elf)} unscheduled.", now()))
    audit(conn, actor, "elf_replaced", {"position_id": position_id, "out": elf_name(conn, out_elf), "in": elf_name(conn, new_elf_id),
                                        "issue_id": issue["issue_id"] if issue else None})
    return {"position_id": position_id, "out_elf_id": out_elf, "in_elf_id": new_elf_id, "unassigned": gone, "placed": came,
            "issue_id": issue["issue_id"] if issue else None}


# ------------------------------------------------------------------ 2. sick call (no replacements picked)
@action("MarkElfSick", "Record a sick call (or leave) and open one staffing issue per affected position. Picks NO replacements.",
        {"elf_id": "int", "start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD (optional)", "shifts": "[shift names] (optional, default all)",
         "reason": "'sick' | 'leave' (default sick)", "note": "text (optional)"},
        ["absences", "staffing_issues (one per position)", "issue_absence", "audit_log"])
def mark_elf_sick(conn, elf_id, start_date, end_date=None, shifts=None, reason="sick", note="", actor="santa"):
    elf = conn.execute("SELECT * FROM elves WHERE elf_id=?", (elf_id,)).fetchone()
    if not elf:
        raise NotFound(f"elf {elf_id} not found")
    if reason not in ("sick", "leave"):
        raise AppError("reason must be 'sick' or 'leave'")
    end_date = end_date or start_date
    try:
        sd, ed = date.fromisoformat(start_date), date.fromisoformat(end_date)
    except (TypeError, ValueError):
        raise AppError("dates must be YYYY-MM-DD")
    if ed < sd:
        raise AppError("end date is before start date")
    today = rules.get_setting(conn, "today")
    if today and start_date < today:
        raise AppError(f"Can't record absences before today ({today}).")
    if shifts:
        known = {r["shift_name"] for r in conn.execute("SELECT shift_name FROM shifts")}
        if not set(shifts) <= known:
            raise AppError("unknown shift name")
    shifts = list(shifts) if shifts else None
    absence_id = conn.execute(
        "INSERT INTO absences(elf_id,reason,start_date,end_date,shifts,note,created_at) VALUES (?,?,?,?,?,?,?)",
        (elf_id, reason, start_date, end_date, json.dumps(shifts) if shifts else None, note or "", now())).lastrowid
    gaps = [r for r in conn.execute(
        """SELECT a.allocation_id, a.position_id, p.shift_name FROM effective_allocations a
           JOIN required_positions p ON p.position_id=a.position_id
           WHERE a.elf_id=? AND a.production_date BETWEEN ? AND ? ORDER BY a.production_date, a.allocation_id""",
        (elf_id, start_date, end_date)) if shifts is None or r["shift_name"] in shifts]
    issue_ids = []
    for g in gaps:
        iid = conn.execute(
            """INSERT INTO staffing_issues(position_id,allocation_id,reported_elf_id,reason,absence_start,absence_end,
                 status,opened_on,recommendation_outcome) VALUES (?,?,?,?,?,?,'open',?,'pending')""",
            (g["position_id"], g["allocation_id"], elf_id, reason, start_date, end_date, today)).lastrowid
        conn.execute("INSERT INTO issue_absence(issue_id, absence_id) VALUES (?,?)", (iid, absence_id))
        issue_ids.append(iid)
    audit(conn, actor, f"{reason}_call_recorded",
          {"absence_id": absence_id, "elf": elf["elf_name"], "start": start_date, "end": end_date,
           "shifts": shifts, "gaps_opened": len(issue_ids)})
    from . import service
    service.refresh_staleness(conn)          # recommendations made before this call-out may now be wrong
    return {"absence_id": absence_id, "elf": elf["elf_name"], "issue_ids": issue_ids}


# ------------------------------------------------------------------ 1. reset
@action("ResetDemo", "Every allocation back on its baseline_position with that position's shift times; reserve rows back to "
        "unscheduled; sick flags cleared; open issues closed; pending recommendations superseded.",
        {}, ["elf_allocations", "absences", "staffing_issues", "recommendation_runs", "scheduling_recommendations", "issue_meta", "audit_log"])
def reset_demo(conn, actor="santa"):
    # phase 1: free every row that is off its baseline (or has none), so phase 2 can't collide on the unique position index
    conn.execute("""UPDATE elf_allocations SET position_id=NULL, start_time=NULL, end_time=NULL
                    WHERE baseline_position IS NULL OR position_id IS NOT baseline_position""")
    restored = reserve = 0
    for a in conn.execute("SELECT * FROM elf_allocations ORDER BY allocation_id").fetchall():
        if a["baseline_position"] is None:                               # reserve row -> unscheduled
            conn.execute("UPDATE elf_allocations SET position_id=NULL,start_time=NULL,end_time=NULL,allocation_label=? WHERE allocation_id=?",
                         (unscheduled_label(conn, a["elf_id"], a["production_date"]), a["allocation_id"]))
            reserve += 1
            continue
        pos = rules.position_row(conn, a["baseline_position"])
        start, end = shift_times(conn, pos["shift"])
        conn.execute("UPDATE elf_allocations SET position_id=?,start_time=?,end_time=?,allocation_label=? WHERE allocation_id=?",
                     (a["baseline_position"], start, end, position_label(conn, a["elf_id"], a["baseline_position"]), a["allocation_id"]))
        restored += 1
    cleared = conn.execute("UPDATE absences SET status='cancelled' WHERE status='active'").rowcount
    closed = 0
    for i in conn.execute("SELECT issue_id FROM staffing_issues WHERE status IN ('open','no_eligible','left_uncovered')").fetchall():
        conn.execute("UPDATE staffing_issues SET status='cancelled' WHERE issue_id=?", (i["issue_id"],))
        conn.execute("INSERT OR REPLACE INTO issue_meta(issue_id,resolution,closed_at) VALUES (?,?,?)",
                     (i["issue_id"], "Closed by demo reset.", now()))
        closed += 1
    runs = conn.execute("UPDATE recommendation_runs SET status='closed' WHERE status IN ('current','stale','declined')").rowcount
    recs = conn.execute("UPDATE scheduling_recommendations SET status='superseded' WHERE status IN ('pending','stale')").rowcount
    out = {"allocations_restored": restored, "reserves_unscheduled": reserve, "sick_flags_cleared": cleared,
           "issues_closed": closed, "runs_closed": runs, "recommendations_superseded": recs}
    audit(conn, actor, "demo_reset", out)
    return out
