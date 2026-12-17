"""AI ranking of rule-qualified candidates.

Contract:
  * Only elves that already passed every hard rule are ever sent to the model (plus a summary of the OTHER open gaps,
    as context only).
  * Each ranked elf is an ALTERNATIVE for this one position, not a team.
  * The answer is validated strictly: ids must be in the eligible list, no duplicates, ranks exactly 1..n, n <= 3,
    every reason non-empty. If anything fails, AIRankingError is raised and the caller changes NOTHING
    (no fallback ranking, no partial save).
  * A deterministic score is computed for every candidate and sent as a hint / stored as audit evidence.
"""
import json
import re
import urllib.request
from datetime import date, timedelta
from pathlib import Path

from . import rules
from .util import AIRankingError

MAX_LEVEL = 5
WEIGHTS = {
    "skill_per_level": 12,         # deeper proficiency at the required skill
    "home_center": 15,             # already knows this work center
    "primary_shift": 8,            # this is their usual shift
    "per_other_shift_today": -10,  # prefer not stacking a second shift on one day
    "per_week_shift": -2,          # spread load across the week
}
TOP_N = 3


def week_bounds(d: str):
    dt = date.fromisoformat(d)
    mon = dt - timedelta(days=dt.weekday())
    return mon.isoformat(), (mon + timedelta(days=6)).isoformat()


def gather_features(conn, elf_id: int, pos: dict) -> dict:
    elf = conn.execute("SELECT * FROM elves WHERE elf_id=?", (elf_id,)).fetchone()
    lvl = rules.parse_skills(elf["skills"]).get(pos["required_skill"], 0)
    same_day = rules.same_day_allocations(conn, elf_id, pos["date"], pos["position_id"])
    lo, hi = week_bounds(pos["date"])
    week = conn.execute(
        "SELECT COUNT(*) c FROM effective_allocations WHERE elf_id=? AND production_date BETWEEN ? AND ? "
        "AND position_id<>?", (elf_id, lo, hi, pos["position_id"])).fetchone()["c"]
    return {
        "skill": pos["required_skill"], "skill_level": lvl, "min_level": pos["min_level"],
        "home_center": elf["home_work_center_name"], "home_match": elf["home_work_center_id"] == pos["work_center_id"],
        "primary_shift": elf["primary_shift"] == pos["shift"],
        "same_day": [{"shift": s["shift"], "work_center": s["work_center"]} for s in same_day],
        "shifts_today": len(same_day), "week_load": week,
    }


def score(f: dict):
    factors = [
        {"name": "Skill level", "detail": f"{f['skill']} L{f['skill_level']} of {MAX_LEVEL} (min {f['min_level']})",
         "points": WEIGHTS["skill_per_level"] * f["skill_level"]},
        {"name": "Home work center",
         "detail": "works here regularly" if f["home_match"] else f"cross-trained from {f['home_center'] or 'no home center'}",
         "points": WEIGHTS["home_center"] if f["home_match"] else 0},
        {"name": "Usual shift",
         "detail": "this is a usual shift" if f["primary_shift"] else "can cover it, but not a usual shift",
         "points": WEIGHTS["primary_shift"] if f["primary_shift"] else 0},
        {"name": "Same-day load",
         "detail": "no other shift that day" if not f["shifts_today"] else f"already working {f['shifts_today']} other shift(s) that day",
         "points": WEIGHTS["per_other_shift_today"] * f["shifts_today"]},
        {"name": "Weekly load", "detail": f"{f['week_load']} other shift(s) this week",
         "points": WEIGHTS["per_week_shift"] * f["week_load"]},
    ]
    return float(sum(x["points"] for x in factors)), factors


# ---------------------------------------------------------------- AI clients
class AnthropicLLM:
    """Minimal Messages API client (stdlib only). Callable: (system, user) -> text."""

    def __init__(self, api_key: str, model: str, timeout: int = 25):
        self.api_key, self.model, self.timeout = api_key, model, timeout

    def __call__(self, system: str, user: str) -> str:
        body = json.dumps({"model": self.model, "max_tokens": 1500, "system": system,
                           "messages": [{"role": "user", "content": user}]}).encode()
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages", data=body, method="POST",
            headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            data = json.load(r)
        return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


class ManualLLM:
    """A person (or a coding-assistant session) plays the model through files; no API key needed.

    On each call the prompt is written to <dir>/issue_<id>.prompt.json. The answer is read from
    <dir>/issue_<id>.response.json. If that file does not exist yet the call fails, so nothing is saved.
    """

    def __init__(self, directory: str, model: str = "manual"):
        self.dir, self.model = Path(directory), model

    def __call__(self, system: str, user: str) -> str:
        key = f"issue_{json.loads(user)['issue_id']}"
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / f"{key}.prompt.json").write_text(json.dumps({"system": system, "user": json.loads(user)}, indent=2))
        resp = self.dir / f"{key}.response.json"
        if not resp.exists():
            raise FileNotFoundError(f"no model answer yet: {resp}")
        return resp.read_text()


SYSTEM_PROMPT = """You are the ranking assistant inside Santa's workforce scheduler.
One position has no one to work it. Every candidate below has ALREADY been verified against the hard rules
(skill, availability, daily shift limit, no overlapping shift times, position vacant) by code. Do not re-judge
eligibility and do not mention anyone who is not listed.

Give up to %d ranked ALTERNATIVES for THIS ONE position. They are alternatives, not a team: Santa will pick exactly one
and the others will not be used. Rank 1 is your best choice. Use only the facts provided: skill depth for the required
skill, familiarity with the work center, preference for a usual shift (only a preference), fairness (avoid stacking extra
shifts on one elf, weekly load). "other_open_gaps" lists the other positions that still need cover; use it only to flag a
real conflict (for example, the same elf is also your best option elsewhere). Do not invent facts.
Each reason must be one or two plain sentences Santa can read quickly, citing concrete facts.

Reply with JSON only, no markdown fences:
{"summary": "<one sentence>", "ranking": [{"rank": 1, "elf_id": <int>, "reason": "<why>"}]}"""


def _extract_json(text: str):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("no JSON object in the answer")
    return json.loads(text[start:end + 1])


def build_payload(issue_id, pos: dict, absent_name: str, cands: list, other_gaps: list) -> dict:
    return {
        "issue_id": issue_id,
        "position": {"work_center": pos["work_center"], "date": pos["date"], "shift": pos["shift"],
                     "required_skill": pos["required_skill"], "min_level": pos["min_level"],
                     "uncovered_because": f"{absent_name} is out"},
        "eligible_candidates": [{"elf_id": c["elf_id"], "name": c["name"], "deterministic_score": c["score"],
                                 "facts": c["features"]} for c in cands],
        "other_open_gaps": other_gaps,
    }


def validate_answer(text: str, eligible_ids: set, top_n: int = TOP_N):
    """Return ([(elf_id, reason), ...] in rank order, summary). Raise ValueError on ANY problem."""
    obj = _extract_json(text)
    items = obj.get("ranking")
    if not isinstance(items, list) or not items:
        raise ValueError("ranking is missing or empty")
    if len(items) > top_n:
        raise ValueError(f"more than {top_n} alternatives returned")
    ids, ranks, out = set(), [], []
    for it in items:
        eid, rank, why = it.get("elf_id"), it.get("rank"), (it.get("reason") or "").strip()
        if isinstance(eid, bool) or not isinstance(eid, int) or eid not in eligible_ids:
            raise ValueError(f"elf_id {eid!r} is not in the eligible list")
        if eid in ids:
            raise ValueError(f"elf_id {eid} appears twice")
        if isinstance(rank, bool) or not isinstance(rank, int):
            raise ValueError("every entry needs an integer rank")
        if not why:
            raise ValueError("empty reason")
        ids.add(eid)
        ranks.append(rank)
        out.append((rank, eid, why[:600]))
    if sorted(ranks) != list(range(1, len(out) + 1)):
        raise ValueError(f"ranks must be exactly 1..{len(out)}, got {sorted(ranks)}")
    out.sort()
    return [(e, w) for _, e, w in out], (obj.get("summary") or "").strip()[:400]


def ask_model(llm, payload: dict, eligible_ids: set, top_n: int = TOP_N):
    """Call the model once and validate. Raises AIRankingError (nothing saved by the caller) on any failure."""
    try:
        raw = llm(SYSTEM_PROMPT % top_n, json.dumps(payload))
    except Exception as e:
        raise AIRankingError(f"The model call failed ({type(e).__name__}: {e}). Nothing was changed.")
    try:
        ranking, summary = validate_answer(raw, eligible_ids, top_n)
    except (ValueError, TypeError, AttributeError) as e:
        raise AIRankingError(f"The model's answer was rejected: {e}. Nothing was changed.")
    return ranking, summary, raw
