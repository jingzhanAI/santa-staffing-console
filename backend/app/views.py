"""Read model: one JSON snapshot the UI renders from, plus raw dataset exports."""
import json

from . import rules, service
from .db import DATASET_ORDER


def _rows(conn, sql, *a):
    return [dict(r) for r in conn.execute(sql, a)]


def issue_views(conn):
    names = {r["elf_id"]: r["elf_name"] for r in conn.execute("SELECT elf_id, elf_name FROM elves")}
    out = []
    for i in conn.execute("SELECT * FROM staffing_issues ORDER BY issue_id").fetchall():
        pos = rules.position_row(conn, i["position_id"])
        ab = conn.execute("""SELECT a.absence_id, a.reason, a.start_date, a.end_date, a.shifts, a.note, a.status
                             FROM absences a JOIN issue_absence ia ON ia.absence_id=a.absence_id WHERE ia.issue_id=?""",
                          (i["issue_id"],)).fetchone()
        meta = conn.execute("SELECT resolution, closed_at FROM issue_meta WHERE issue_id=?", (i["issue_id"],)).fetchone()
        run = conn.execute("SELECT * FROM recommendation_runs WHERE issue_id=? AND status<>'superseded' "
                           "ORDER BY run_id DESC LIMIT 1", (i["issue_id"],)).fetchone()
        runv = None
        if run:
            sugg = []
            for s in conn.execute(
                    """SELECT r.*, d.features, d.factors, d.checks, d.model, d.created_at, d.fingerprint FROM scheduling_recommendations r
                       JOIN recommendation_details d ON d.recommendation_id=r.recommendation_id
                       WHERE d.run_id=? ORDER BY r.rank""", (run["run_id"],)):
                sugg.append({"id": s["recommendation_id"], "rank": s["rank"], "elf_id": s["elf_id"],
                             "name": names[s["elf_id"]], "score": s["score"], "rationale": s["rationale"],
                             "status": s["status"], "ranker": s["ranker"], "model": s["model"],
                             "created_at": s["created_at"], "fingerprint": s["fingerprint"],
                             "features": json.loads(s["features"]), "factors": json.loads(s["factors"]),
                             "checks": json.loads(s["checks"])})
            runv = {"id": run["run_id"], "status": run["status"], "outcome": run["outcome"], "ranker": run["ranker"],
                    "model": run["model"], "summary": run["summary"], "note": run["note"],
                    "stale_reason": run["stale_reason"], "created_at": run["created_at"],
                    "excluded": json.loads(run["excluded"]), "suggestions": sugg}
        slot = {"id": pos["position_id"], "work_center_id": pos["work_center_id"], "work_center": pos["work_center"],
                "date": pos["date"], "shift": pos["shift"], "position_no": pos["position_no"],
                "required_skill": pos["required_skill"], "min_level": pos["min_level"], "elf_id": pos["elf_id"]}
        out.append({"id": i["issue_id"], "status": i["status"], "outcome": i["recommendation_outcome"],
                    "resolution": meta["resolution"] if meta else None,
                    "opened_on": i["opened_on"], "closed_at": meta["closed_at"] if meta else None,
                    "slot": slot, "allocation_id": i["allocation_id"],
                    "original_elf": {"id": i["reported_elf_id"], "name": names.get(i["reported_elf_id"])},
                    "absence": dict(ab) if ab else None, "run": runv})
    return out


def availability_cells(elf):
    """Weekly pattern implied by the elf row: every weekday not in days_off, for primary + alternate shift."""
    off = rules.days_off(elf)
    cells = []
    for wd, d in enumerate(rules.DAYS):
        if d in off:
            continue
        for sh, primary in ((elf["primary_shift"], 1), (elf["alternate_shift"], 0)):
            if sh:
                cells.append({"weekday": wd, "shift": sh, "is_primary": primary})
    return cells


def snapshot(conn, llm=None, reset_enabled=False):
    service.refresh_staleness(conn)
    conn.commit()
    wcs = _rows(conn, """SELECT work_center_id AS id, work_center_name AS name, required_skill, min_skill_level AS min_level
                         FROM work_centers ORDER BY work_center_id""")
    wc_name = {w["id"]: w["name"] for w in wcs}
    elves = []
    for e in conn.execute("SELECT * FROM elves WHERE is_active=1 ORDER BY elf_name").fetchall():
        ab = _rows(conn, "SELECT absence_id AS id, reason AS kind, start_date, end_date, shifts, note FROM absences "
                         "WHERE elf_id=? AND status='active' ORDER BY start_date", e["elf_id"])
        elves.append({"id": e["elf_id"], "name": e["elf_name"], "home_work_center_id": e["home_work_center_id"],
                      "home": wc_name.get(e["home_work_center_id"]), "max_shifts_per_day": e["max_shifts_per_day"],
                      "effective_max": rules.effective_max(conn, e), "skills": rules.parse_skills(e["skills"]),
                      "primary_shift": e["primary_shift"], "alternate_shift": e["alternate_shift"],
                      "days_off": sorted(rules.days_off(e), key=rules.DAYS.index),
                      "availability": availability_cells(e), "absences": ab})
    slots = _rows(conn, """SELECT p.position_id AS id, p.work_center_id, p.shift_date AS date, p.shift_name AS shift,
                                  p.position_no, p.required_skill, p.min_skill_level AS min_level,
                                  CASE WHEN i.issue_id IS NULL THEN a.elf_id END AS elf_id, a.allocation_id,
                                  i.issue_id AS open_issue_id
                           FROM required_positions p LEFT JOIN elf_allocations a ON a.position_id=p.position_id
                           LEFT JOIN staffing_issues i ON i.allocation_id=a.allocation_id AND i.status IN ('open','no_eligible','left_uncovered')
                           ORDER BY p.shift_date, p.position_id""")
    return {
        "meta": {"today": rules.get_setting(conn, "today"), "default_max": rules.default_max_shifts(conn),
                 "ai": {"enabled": llm is not None, "model": getattr(llm, "model", None)},
                 "reset_enabled": reset_enabled},
        "shifts": _rows(conn, "SELECT shift_name AS name, start_time AS start, end_time AS end, sort_order AS sort "
                              "FROM shifts ORDER BY sort_order"),
        "dates": [r["d"] for r in conn.execute("SELECT DISTINCT shift_date d FROM required_positions ORDER BY d")],
        "work_centers": wcs, "elves": elves, "slots": slots,
        "issues": issue_views(conn),
        "audit": [{**r, "detail": json.loads(r["detail"])} for r in _rows(
            conn, "SELECT id, ts, actor, action, detail FROM audit_log ORDER BY id DESC LIMIT 80")],
    }


def dataset(conn, name, limit=None):
    if name not in DATASET_ORDER:
        return None
    rows = _rows(conn, f"SELECT * FROM {name}" + (f" LIMIT {int(limit)}" if limit else ""))
    if name == "elves":
        for r in rows:
            r["skills"] = json.loads(r["skills"])
    return rows


def dataset_counts(conn):
    return {n: conn.execute(f"SELECT COUNT(*) c FROM {n}").fetchone()["c"] for n in DATASET_ORDER}
