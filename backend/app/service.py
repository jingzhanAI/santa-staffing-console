"""Workflow around the action types: issues -> AI recommendations -> human decision -> schedule change.

Invariants
  * The schedule only changes inside ReplaceElf / PlaceElf / UnassignElf / ResetDemo (app/actions.py).
  * Approve re-checks staleness AND re-runs the hard rules at the moment of approval.
  * If nobody is eligible the model is never called. If the model's answer fails validation, nothing is saved.
  * Anything that could change an answer marks affected recommendation runs stale (refresh_staleness).
"""
import hashlib
import json
from datetime import date, timedelta

from . import actions, ranking, rules
from .actions import action, audit, elf_name
from .util import AIUnavailable, AppError, NotFound, RuleViolation, Stale, dumps, now

ACTIVE = rules.ACTIVE_STATES
UNCOVERED = rules.UNCOVERED_STATES
_q = lambda states: ",".join(f"'{s}'" for s in states)


# ------------------------------------------------------------------ fingerprints
def fingerprint_parts(conn, position_id: int) -> dict:
    """Hash of every input that can change a hard-rule outcome for this position.

    Deliberately NOT included: weekly-load drift elsewhere in the week. That only nudges the ranking prose, and
    approval re-verifies every hard rule against live data anyway.
    """
    pos = rules.position_row(conn, position_id)
    d = date.fromisoformat(pos["date"])
    lo, hi = (d - timedelta(days=1)).isoformat(), (d + timedelta(days=1)).isoformat()   # overlap looks one day either side
    q = lambda sql, *a: [tuple(r) for r in conn.execute(sql, a)]
    parts = {
        "position": [pos["position_id"], pos["work_center_id"], pos["date"], pos["shift"], pos["allocation_id"],
                     pos["allocated_elf_id"], pos["elf_id"], pos["required_skill"], pos["min_level"]],
        "roster": q("SELECT elf_id, is_active, home_work_center_id, skills, primary_shift, alternate_shift, "
                    "days_off, max_shifts_per_day FROM elves ORDER BY elf_id"),
        "absences": q("SELECT absence_id, elf_id, start_date, end_date, shifts, status FROM absences "
                      "WHERE status='active' AND start_date<=? AND end_date>=? ORDER BY absence_id", pos["date"], pos["date"]),
        "day": q("""SELECT a.allocation_id, a.elf_id, a.position_id FROM effective_allocations a
                    JOIN required_positions p ON p.position_id=a.position_id
                    WHERE p.shift_date BETWEEN ? AND ? ORDER BY a.allocation_id""", lo, hi),
        "limits": [rules.default_max_shifts(conn)],
    }
    return {k: hashlib.sha256(dumps(v).encode()).hexdigest()[:16] for k, v in parts.items()}


STALE_TEXT = {
    "position": "the position itself changed",
    "roster": "an elf's skills, availability or shift limit changed",
    "absences": "a call-out or leave record for that day changed",
    "day": "other assignments around that day changed",
    "limits": "the workshop's shift limit changed",
}


def _fp(parts: dict) -> str:
    return hashlib.sha256(dumps(parts).encode()).hexdigest()[:20]


def _set_run_status(conn, run_id, status, stale_reason=None):
    conn.execute("UPDATE recommendation_runs SET status=?, stale_reason=? WHERE run_id=?", (status, stale_reason, run_id))


def _run_recs_to(conn, run_id, new_status, only_if="pending"):
    conn.execute("""UPDATE scheduling_recommendations SET status=? WHERE status=? AND recommendation_id IN
                    (SELECT recommendation_id FROM recommendation_details WHERE run_id=?)""", (new_status, only_if, run_id))


def _close_runs(conn, issue_id, statuses=("current", "stale", "declined"), status="closed"):
    for r in conn.execute(f"SELECT run_id FROM recommendation_runs WHERE issue_id=? AND status IN ({_q(statuses)})", (issue_id,)).fetchall():
        _set_run_status(conn, r["run_id"], status)
        _run_recs_to(conn, r["run_id"], "superseded", "pending")
        _run_recs_to(conn, r["run_id"], "superseded", "stale")


def refresh_staleness(conn) -> int:
    """Mark every current run whose inputs changed as stale. Returns how many."""
    n = 0
    rows = conn.execute(
        f"""SELECT r.run_id, r.parts, r.issue_id, i.position_id, i.status AS issue_status
            FROM recommendation_runs r JOIN staffing_issues i ON i.issue_id=r.issue_id WHERE r.status='current'""").fetchall()
    for r in rows:
        if r["issue_status"] not in ACTIVE:
            _set_run_status(conn, r["run_id"], "closed")
            continue
        old, new = json.loads(r["parts"]), fingerprint_parts(conn, r["position_id"])
        changed = [k for k in new if new[k] != old.get(k)]
        if changed:
            why = "Out of date: " + "; ".join(STALE_TEXT[k] for k in changed) + " since these options were generated."
            _set_run_status(conn, r["run_id"], "stale", why)
            _run_recs_to(conn, r["run_id"], "stale")
            audit(conn, "system", "recommendations_marked_stale",
                  {"issue_id": r["issue_id"], "run_id": r["run_id"], "changed": changed})
            n += 1
    return n


# ------------------------------------------------------------------ generate (eligibility first, then AI)
def _join(checks, rule):
    return "; ".join(c["detail"] for c in checks if c["rule"] == rule)


def _other_open_gaps(conn, issue_id):
    out = []
    for i in conn.execute(f"SELECT issue_id, position_id FROM staffing_issues WHERE status IN ({_q(ACTIVE)}) AND issue_id<>? ORDER BY issue_id", (issue_id,)):
        p = rules.position_row(conn, i["position_id"])
        out.append({"issue_id": i["issue_id"], "work_center": p["work_center"], "date": p["date"], "shift": p["shift"],
                    "required_skill": p["required_skill"], "min_level": p["min_level"]})
    return out


@action("GenerateRecommendations",
        "Eligibility first. Nobody eligible -> issue becomes no_eligible and the model is skipped. Otherwise only the eligible "
        "candidates plus the other open gaps go to the model; up to 3 ranked alternatives, strictly validated. A failed "
        "validation changes nothing.",
        {"issue_id": "int"},
        ["staffing_issues (status / recommendation_outcome)", "recommendation_runs", "scheduling_recommendations",
         "recommendation_details", "audit_log"], needs_llm=True)
def generate_recommendations(conn, issue_id: int, llm=None, actor="santa"):
    issue = conn.execute("SELECT * FROM staffing_issues WHERE issue_id=?", (issue_id,)).fetchone()
    if not issue:
        raise NotFound(f"issue {issue_id} not found")
    if issue["status"] not in ACTIVE:
        raise AppError("This issue is not waiting for a decision.")
    pos = rules.position_row(conn, issue["position_id"])
    if pos["elf_id"] is not None:
        raise AppError("This position is no longer vacant.")

    found = rules.find_eligible(conn, pos["position_id"])
    rejected = {r["elf_id"] for r in conn.execute(
        "SELECT elf_id FROM scheduling_recommendations WHERE issue_id=? AND status='rejected'", (issue_id,))}
    excluded = []
    for x in found["ineligible"]:
        excluded.append({"elf_id": x["elf_id"], "name": x["name"], "reason": "rules",
                         "skill_gap": max(0, x["min_level"] - x["skill_level"]), "failed": x["failed"]})
    cands = []
    for e in found["eligible"]:
        if e["elf_id"] in rejected:
            excluded.append({"elf_id": e["elf_id"], "name": e["name"], "reason": "rejected", "skill_gap": 0,
                             "failed": [{"rule": "rejected", "check": "rejected",
                                         "detail": "Qualified, but Santa already said no to this elf for this gap"}]})
            continue
        f = ranking.gather_features(conn, e["elf_id"], pos)
        sc, factors = ranking.score(f)
        cands.append({"elf_id": e["elf_id"], "name": e["name"], "features": f, "score": sc, "factors": factors, "checks": e["checks"]})
    excluded.sort(key=lambda x: (0 if x["reason"] == "rejected" else 1, x["skill_gap"] > 0, len(x["failed"]), x["name"]))
    absent = elf_name(conn, issue["reported_elf_id"]) or "the scheduled elf"
    where = f"{pos['work_center']} {pos['shift']} on {rules.day_label(pos['date'])}"

    if cands:
        # 1. ask + validate BEFORE any write: a failure here leaves the database exactly as it was
        if llm is None:
            raise AIUnavailable("AI ranking is not configured (set ANTHROPIC_API_KEY). Nothing was changed.")
        payload = ranking.build_payload(issue_id, pos, absent, cands, _other_open_gaps(conn, issue_id))
        ordered_ids, summary, raw = ranking.ask_model(llm, payload, {c["elf_id"] for c in cands})
        by_id = {c["elf_id"]: c for c in cands}
        ordered = [(by_id[e], why) for e, why in ordered_ids]
        outcome, ranker, model, ai_raw = "options", "ai", getattr(llm, "model", "ai"), raw
        new_status = "open"
    else:
        declined = [x for x in excluded if x["reason"] == "rejected"]
        near = [x for x in excluded if x["reason"] == "rules" and x["elf_id"] != issue["reported_elf_id"]
                and x["skill_gap"] <= 1 and len(x["failed"]) <= 2][:3]
        if declined:
            summary = (f"Every remaining qualified elf has been declined ({', '.join(x['name'] for x in declined)}). "
                       f"No one else can legally cover {where}.")
        else:
            summary = (f"No eligible replacement. {len(excluded)} elves were checked against skill, availability, "
                       f"the daily shift limit, shift-time overlap and vacancy, and none can cover {where}.")
        if near:
            summary += " Closest misses: " + "; ".join(f"{x['name']} ({x['failed'][0]['detail']})" for x in near) + "."
        ordered, outcome, ranker, model, ai_raw, new_status = [], "none_qualified", "rules", None, None, "no_eligible"

    # 2. now write, all in this one transaction
    _close_runs(conn, issue_id, ("current", "stale", "declined"), "superseded")
    ts, parts = now(), fingerprint_parts(conn, pos["position_id"])
    fp = _fp(parts)
    run_id = conn.execute(
        """INSERT INTO recommendation_runs(issue_id,status,outcome,ranker,model,summary,note,fingerprint,parts,stale_reason,excluded,created_at,ai_response)
           VALUES (?,?,?,?,?,?,NULL,?,?,NULL,?,?,?)""",
        (issue_id, "current", outcome, ranker, model, summary, fp, dumps(parts), json.dumps(excluded), ts, ai_raw)).lastrowid
    for i, (c, why) in enumerate(ordered, 1):
        rid = conn.execute(
            """INSERT INTO scheduling_recommendations(issue_id,rank,elf_id,score,rationale,skill_check,skill_detail,
                 availability_check,availability_detail,shift_limit_check,shift_limit_detail,ranker,status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending')""",
            (issue_id, i, c["elf_id"], c["score"], why, "pass", _join(c["checks"], "skill"), "pass",
             _join(c["checks"], "availability"), "pass", _join(c["checks"], "shift_limit"), ranker)).lastrowid
        conn.execute("""INSERT INTO recommendation_details(recommendation_id,run_id,features,factors,checks,model,created_at,fingerprint)
                        VALUES (?,?,?,?,?,?,?,?)""",
                     (rid, run_id, json.dumps(c["features"]), json.dumps(c["factors"]), json.dumps(c["checks"]), model, ts, fp))
    conn.execute("UPDATE staffing_issues SET status=?, recommendation_outcome=? WHERE issue_id=?", (new_status, outcome, issue_id))
    audit(conn, actor, "recommendations_generated",
          {"issue_id": issue_id, "run_id": run_id, "outcome": outcome, "ranker": ranker, "model": model,
           "eligible": len(cands), "options": [c["name"] for c, _ in ordered]})
    return {"issue_id": issue_id, "run_id": run_id, "outcome": outcome, "status": new_status,
            "recommendations": [{"rank": i, "elf_id": c["elf_id"], "name": c["name"]} for i, (c, _) in enumerate(ordered, 1)]}


def regenerate(conn, issue_id, llm=None, actor="santa"):
    return generate_recommendations(conn, issue_id, llm=llm, actor=actor)["run_id"]


# ------------------------------------------------------------------ call-outs
def record_absence(conn, elf_id, reason, start_date, end_date=None, shifts=None, note="", actor="santa"):
    """Records the call-out and opens the issues. Does NOT rank anything: ranking is a separate, explicit action."""
    return actions.mark_elf_sick(conn, elf_id, start_date, end_date, shifts, reason, note, actor)


def cancel_absence(conn, absence_id, actor="santa"):
    a = conn.execute("SELECT * FROM absences WHERE absence_id=?", (absence_id,)).fetchone()
    if not a:
        raise NotFound("absence not found")
    if a["status"] != "active":
        raise AppError("This absence is already cancelled.")
    conn.execute("UPDATE absences SET status='cancelled' WHERE absence_id=?", (absence_id,))
    restored = kept = 0
    for i in conn.execute("SELECT i.* FROM staffing_issues i JOIN issue_absence ia ON ia.issue_id=i.issue_id "
                          "WHERE ia.absence_id=?", (absence_id,)).fetchall():
        if i["status"] in UNCOVERED:
            # the allocation still names the original elf, so closing the issue is what restores them
            conn.execute("UPDATE staffing_issues SET status='cancelled' WHERE issue_id=?", (i["issue_id"],))
            conn.execute("INSERT OR REPLACE INTO issue_meta(issue_id,resolution,closed_at) VALUES (?,?,?)",
                         (i["issue_id"], "Call-out cancelled; original elf restored to the position.", now()))
            _close_runs(conn, i["issue_id"])
            restored += 1
        elif i["status"] == "resolved":
            kept += 1
    audit(conn, actor, "absence_cancelled", {"absence_id": absence_id, "restored": restored, "left_as_approved": kept})
    refresh_staleness(conn)
    conn.commit()
    return {"restored": restored, "left_as_approved": kept}


# ------------------------------------------------------------------ decisions
@action("ApproveRecommendation",
        "Reject if stale, re-check eligibility, run ReplaceElf, resolve the issue, mark other affected recommendations stale.",
        {"recommendation_id": "int"},
        ["elf_allocations (via ReplaceElf)", "staffing_issues -> resolved", "scheduling_recommendations", "recommendation_runs", "audit_log"])
def approve_recommendation(conn, recommendation_id, actor="santa"):
    s = conn.execute("SELECT * FROM scheduling_recommendations WHERE recommendation_id=?", (recommendation_id,)).fetchone()
    if not s:
        raise NotFound("recommendation not found")
    det = conn.execute("SELECT * FROM recommendation_details WHERE recommendation_id=?", (recommendation_id,)).fetchone()
    issue = conn.execute("SELECT * FROM staffing_issues WHERE issue_id=?", (s["issue_id"],)).fetchone()

    # 1. stale? (marked eagerly, but never trust the flag alone)
    refresh_staleness(conn)
    run = conn.execute("SELECT * FROM recommendation_runs WHERE run_id=?", (det["run_id"],)).fetchone()
    s = conn.execute("SELECT * FROM scheduling_recommendations WHERE recommendation_id=?", (recommendation_id,)).fetchone()
    if run["status"] == "stale":
        conn.commit()                       # keep the stale marking even though the approval is refused
        raise Stale(run["stale_reason"] or "These options are out of date. Refresh them first.")
    if run["status"] != "current" or issue["status"] != "open" or s["status"] != "pending":
        raise AppError("This recommendation is no longer actionable.")

    # 2 + 3. re-check eligibility on live data and move the elves: ReplaceElf does both, in this same transaction
    pos = rules.position_row(conn, issue["position_id"])
    if pos["elf_id"] is not None:
        raise Stale("Someone else already fills this position.")
    result = actions.replace_elf.raw(conn, pos["position_id"], s["elf_id"], actor)

    name, replaced = elf_name(conn, s["elf_id"]), elf_name(conn, issue["reported_elf_id"])
    conn.execute("UPDATE scheduling_recommendations SET status='approved' WHERE recommendation_id=?", (recommendation_id,))
    conn.execute("UPDATE recommendation_details SET decided_at=? WHERE recommendation_id=?", (now(), recommendation_id))
    conn.execute("""UPDATE scheduling_recommendations SET status='not_chosen' WHERE status='pending'
                    AND recommendation_id<>? AND recommendation_id IN
                    (SELECT recommendation_id FROM recommendation_details WHERE run_id=?)""", (recommendation_id, run["run_id"]))
    conn.execute("INSERT OR REPLACE INTO issue_meta(issue_id,resolution,closed_at) VALUES (?,?,?)",
                 (issue["issue_id"], f"{name} approved to cover {pos['work_center']} ({pos['shift']}, {pos['date']}).", now()))
    _set_run_status(conn, run["run_id"], "closed")
    audit(conn, actor, "recommendation_approved",
          {"issue_id": issue["issue_id"], "recommendation_id": recommendation_id, "elf": name,
           "position": f"{pos['work_center']} {pos['shift']} {pos['date']}", "replaced": replaced, "rank": s["rank"],
           "checks": json.loads(det["checks"])})
    refresh_staleness(conn)                 # other issues around that day that relied on this elf are now stale
    return {"issue_id": issue["issue_id"], "elf": name, "replace": result}


approve_suggestion = approve_recommendation


@action("RejectRecommendation", "Santa says no to one option. That elf is never offered again for this gap.",
        {"recommendation_id": "int", "reason": "text (optional)"}, ["scheduling_recommendations", "recommendation_details", "audit_log"])
def reject_recommendation(conn, recommendation_id, reason="", actor="santa"):
    s = conn.execute("SELECT * FROM scheduling_recommendations WHERE recommendation_id=?", (recommendation_id,)).fetchone()
    if not s:
        raise NotFound("recommendation not found")
    if s["status"] not in ("pending", "stale"):
        raise AppError("This recommendation was already decided.")
    det = conn.execute("SELECT run_id FROM recommendation_details WHERE recommendation_id=?", (recommendation_id,)).fetchone()
    conn.execute("UPDATE scheduling_recommendations SET status='rejected' WHERE recommendation_id=?", (recommendation_id,))
    conn.execute("UPDATE recommendation_details SET decided_at=?, decision_note=? WHERE recommendation_id=?",
                 (now(), reason or "", recommendation_id))
    left = conn.execute("""SELECT COUNT(*) c FROM scheduling_recommendations r JOIN recommendation_details d
                           ON d.recommendation_id=r.recommendation_id WHERE d.run_id=? AND r.status='pending'""",
                        (det["run_id"],)).fetchone()["c"]
    if left == 0:
        conn.execute("UPDATE recommendation_runs SET status='declined' WHERE run_id=? AND status='current'", (det["run_id"],))
    audit(conn, actor, "recommendation_rejected",
          {"recommendation_id": recommendation_id, "elf": elf_name(conn, s["elf_id"]), "reason": reason})
    return {"recommendation_id": recommendation_id}


reject_suggestion = reject_recommendation


@action("DismissIssue", "Santa leaves the position uncovered. Closes the options; the issue can be reopened later.",
        {"issue_id": "int", "reason": "text (optional)"}, ["staffing_issues -> left_uncovered", "issue_meta", "recommendation_runs", "audit_log"])
def dismiss_issue(conn, issue_id, reason="", actor="santa"):
    i = conn.execute("SELECT * FROM staffing_issues WHERE issue_id=?", (issue_id,)).fetchone()
    if not i:
        raise NotFound("issue not found")
    if i["status"] not in ACTIVE:
        raise AppError("This issue is not waiting for a decision.")
    conn.execute("UPDATE staffing_issues SET status='left_uncovered' WHERE issue_id=?", (issue_id,))
    conn.execute("INSERT OR REPLACE INTO issue_meta(issue_id,resolution,closed_at) VALUES (?,?,?)",
                 (issue_id, "Left uncovered by decision." + (f" {reason}" if reason else ""), now()))
    _close_runs(conn, issue_id)
    audit(conn, actor, "issue_left_uncovered", {"issue_id": issue_id, "reason": reason})
    refresh_staleness(conn)
    return {"issue_id": issue_id}


@action("ReopenIssue", "Put a dismissed issue back to open (no recommendations until GenerateRecommendations runs).",
        {"issue_id": "int"}, ["staffing_issues -> open", "issue_meta", "audit_log"])
def reopen_issue(conn, issue_id, actor="santa"):
    i = conn.execute("SELECT * FROM staffing_issues WHERE issue_id=?", (issue_id,)).fetchone()
    if not i:
        raise NotFound("issue not found")
    if i["status"] != "left_uncovered":
        raise AppError("Only issues left uncovered can be reopened.")
    conn.execute("UPDATE staffing_issues SET status='open', recommendation_outcome='pending' WHERE issue_id=?", (issue_id,))
    conn.execute("DELETE FROM issue_meta WHERE issue_id=?", (issue_id,))
    audit(conn, actor, "issue_reopened", {"issue_id": issue_id})
    return {"issue_id": issue_id}


def update_elf(conn, elf_id, fields: dict, actor="santa"):
    elf = conn.execute("SELECT * FROM elves WHERE elf_id=?", (elf_id,)).fetchone()
    if not elf:
        raise NotFound("elf not found")
    changes = {}
    if "max_shifts_per_day" in fields:
        v = fields["max_shifts_per_day"]
        if v is not None and not (1 <= int(v) <= 3):
            raise AppError("max shifts per day must be 1-3 (or blank for the default)")
        conn.execute("UPDATE elves SET max_shifts_per_day=? WHERE elf_id=?", (int(v) if v is not None else None, elf_id))
        changes["max_shifts_per_day"] = v
    if "days_off" in fields:
        days = fields["days_off"] or []
        if isinstance(days, str):
            days = [d for d in days.split(";") if d]
        if not set(days) <= set(rules.DAYS):
            raise AppError("days_off must be weekday abbreviations: " + ", ".join(rules.DAYS))
        ordered = [d for d in rules.DAYS if d in days]
        conn.execute("UPDATE elves SET days_off=? WHERE elf_id=?", (";".join(ordered) or None, elf_id))
        changes["days_off"] = ordered
    if not changes:
        raise AppError("nothing to update")
    audit(conn, actor, "elf_updated", {"elf": elf["elf_name"], **changes})
    refresh_staleness(conn)
    conn.commit()
