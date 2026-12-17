"""SQLite storage.

Two groups of tables:
  * DATASET tables: exactly the eight clean datasets (same names, same columns). `elves.skills` is a JSON
    array of strings in SQLite (array<string> in the Parquet datasets).
  * APP tables: runtime state the datasets have no columns for (absences, recommendation runs with their
    staleness fingerprints, resolution notes, audit log, settings). They are never part of the datasets.
"""
import json
import os
import sqlite3
from collections import OrderedDict

import pyarrow.parquet as pq

from .util import now

DATASET_DDL = """
CREATE TABLE IF NOT EXISTS shifts(
  shift_name TEXT PRIMARY KEY, start_time TEXT, end_time TEXT, sort_order INTEGER);

CREATE TABLE IF NOT EXISTS work_centers(
  work_center_id INTEGER PRIMARY KEY, work_center_name TEXT, required_skill TEXT, min_skill_level INTEGER);

CREATE TABLE IF NOT EXISTS elves(
  elf_id INTEGER PRIMARY KEY, elf_name TEXT, home_work_center_id INTEGER, home_work_center_name TEXT,
  skills TEXT NOT NULL DEFAULT '[]',           -- JSON array of "Skill:level" strings
  primary_shift TEXT, alternate_shift TEXT, days_off TEXT, max_shifts_per_day INTEGER, is_active INTEGER);

CREATE TABLE IF NOT EXISTS required_positions(
  position_id INTEGER PRIMARY KEY, work_center_id INTEGER, shift_date TEXT, shift_name TEXT,
  position_no INTEGER, required_skill TEXT, min_skill_level INTEGER);
CREATE INDEX IF NOT EXISTS positions_by_date ON required_positions(shift_date);

CREATE TABLE IF NOT EXISTS elf_allocations(
  allocation_id INTEGER PRIMARY KEY, allocation_label TEXT, elf_id INTEGER, production_date TEXT,
  position_id INTEGER, start_time TEXT, end_time TEXT, baseline_position INTEGER);
CREATE INDEX IF NOT EXISTS alloc_by_elf_date ON elf_allocations(elf_id, production_date);
CREATE INDEX IF NOT EXISTS alloc_by_position ON elf_allocations(position_id);
-- one elf per position; position_id NULL = the elf is unscheduled for that row (no times either)
CREATE UNIQUE INDEX IF NOT EXISTS alloc_one_per_position ON elf_allocations(position_id) WHERE position_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS staffing_issues(
  issue_id INTEGER PRIMARY KEY, position_id INTEGER, allocation_id INTEGER, reported_elf_id INTEGER,
  reason TEXT, absence_start TEXT, absence_end TEXT,
  status TEXT,                                 -- open | no_eligible | resolved | left_uncovered | cancelled
  opened_on TEXT, recommendation_outcome TEXT  -- pending | options | none_qualified
);

CREATE TABLE IF NOT EXISTS scheduling_recommendations(
  recommendation_id INTEGER PRIMARY KEY, issue_id INTEGER, rank INTEGER, elf_id INTEGER, score REAL,
  rationale TEXT, skill_check TEXT, skill_detail TEXT, availability_check TEXT, availability_detail TEXT,
  shift_limit_check TEXT, shift_limit_detail TEXT, ranker TEXT,
  status TEXT                                  -- pending | approved | rejected | not_chosen | stale | superseded
);
CREATE INDEX IF NOT EXISTS recs_by_issue ON scheduling_recommendations(issue_id);

CREATE TABLE IF NOT EXISTS seed_manifests(
  file_name TEXT PRIMARY KEY, row_count INTEGER, primary_key TEXT, sha256_prefix TEXT, seed_date TEXT,
  description TEXT);
"""

APP_DDL = """
CREATE TABLE IF NOT EXISTS app_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS absences(
  absence_id INTEGER PRIMARY KEY, elf_id INTEGER NOT NULL, reason TEXT NOT NULL,
  start_date TEXT NOT NULL, end_date TEXT NOT NULL, shifts TEXT,   -- JSON list; NULL = every shift
  note TEXT, status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS issue_absence(issue_id INTEGER PRIMARY KEY, absence_id INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS issue_meta(issue_id INTEGER PRIMARY KEY, resolution TEXT, closed_at TEXT);

CREATE TABLE IF NOT EXISTS recommendation_runs(
  run_id INTEGER PRIMARY KEY, issue_id INTEGER NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('current','stale','superseded','declined','closed')),
  outcome TEXT NOT NULL CHECK(outcome IN ('options','none_qualified')),
  ranker TEXT NOT NULL, model TEXT, summary TEXT, note TEXT,
  fingerprint TEXT NOT NULL, parts TEXT NOT NULL, stale_reason TEXT, excluded TEXT NOT NULL, created_at TEXT NOT NULL,
  ai_response TEXT);

CREATE TABLE IF NOT EXISTS recommendation_details(
  recommendation_id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL,
  features TEXT NOT NULL, factors TEXT NOT NULL, checks TEXT NOT NULL, decision_note TEXT, decided_at TEXT,
  model TEXT, created_at TEXT, fingerprint TEXT);   -- evidence = checks; model/created_at/fingerprint stored per recommendation

CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL);

-- An allocation is "effective" (someone really works it) when it has a position and no open / no_eligible /
-- left_uncovered issue says the elf can't work it.
CREATE VIEW IF NOT EXISTS effective_allocations AS
  SELECT a.* FROM elf_allocations a
  WHERE a.position_id IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM staffing_issues i
                    WHERE i.allocation_id = a.allocation_id AND i.status IN ('open','no_eligible','left_uncovered'));
"""

# load order respects foreign keys; also the order tables are cleared in reverse
DATASET_ORDER = ["shifts", "work_centers", "elves", "required_positions", "elf_allocations",
                 "staffing_issues", "scheduling_recommendations", "seed_manifests"]
APP_TABLES = ["recommendation_details", "recommendation_runs", "issue_meta", "issue_absence", "absences",
              "audit_log", "app_settings"]


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(DATASET_DDL + APP_DDL)
    return conn


def is_empty(conn) -> bool:
    return conn.execute("SELECT 1 FROM elves LIMIT 1").fetchone() is None


def apply_overlay(conn, path: str):
    """Demo scenario on top of the clean datasets: extra elves, and allocations handed to them."""
    ov = json.loads(open(path).read())
    for e in ov.get("elves", []):
        e = dict(e, skills=json.dumps(e["skills"]))
        conn.execute(f"INSERT INTO elves({','.join(e)}) VALUES ({','.join('?' * len(e))})", tuple(e.values()))
    for ch in ov.get("allocation_elf_changes", []):
        r = conn.execute("""SELECT a.allocation_id, e.elf_name, wc.work_center_name wc, p.position_no, p.shift_name, p.shift_date
                            FROM elf_allocations a JOIN required_positions p USING(position_id)
                            JOIN work_centers wc USING(work_center_id), elves e
                            WHERE a.allocation_id=? AND e.elf_id=?""", (ch["allocation_id"], ch["elf_id"])).fetchone()
        if not r:
            raise ValueError(f"overlay refers to unknown allocation/elf: {ch}")
        conn.execute("UPDATE elf_allocations SET elf_id=?, allocation_label=? WHERE allocation_id=?",
                     (ch["elf_id"], f"{r['elf_name']} - {r['wc']} #{r['position_no']} - {r['shift_name']} - {r['shift_date']}",
                      ch["allocation_id"]))


def load_clean_datasets(conn, clean_dir: str, reference_date: str | None, default_max: int, reset: bool = False,
                        scenario_file: str | None = None):
    """Load data/clean/*.parquet into the dataset tables and derive the app's starting state."""
    if reset:
        for t in APP_TABLES + DATASET_ORDER[::-1]:
            conn.execute(f"DELETE FROM {t}")
    elif not is_empty(conn):
        return False
    counts = OrderedDict()
    for name in DATASET_ORDER:
        table = pq.read_table(os.path.join(clean_dir, f"{name}.parquet"))
        cols = table.column_names
        rows = table.to_pylist()
        if name == "elves":
            for r in rows:                               # array<string> -> JSON text
                r["skills"] = json.dumps(r["skills"] or [])
        conn.executemany(
            f"INSERT INTO {name}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            [tuple(r[c] for c in cols) for r in rows])
        counts[name] = len(rows)

    if scenario_file:
        apply_overlay(conn, scenario_file)

    seed_date = conn.execute("SELECT MAX(seed_date) d FROM seed_manifests").fetchone()["d"]
    conn.executemany("INSERT INTO app_settings(key,value) VALUES (?,?)", [
        ("today", reference_date or seed_date), ("default_max_shifts_per_day", str(default_max))])

    # The datasets carry sick calls only as issues. Derive one absence per distinct (elf, reason, range) so the
    # availability rule also covers days with no scheduled shift (e.g. Tinsel's Fri-Sat call-out).
    groups = {}
    for i in conn.execute("SELECT issue_id, reported_elf_id, reason, absence_start, absence_end FROM staffing_issues "
                          "WHERE status IN ('open','left_uncovered','resolved') ORDER BY issue_id"):
        groups.setdefault((i["reported_elf_id"], i["reason"], i["absence_start"], i["absence_end"]), []).append(i["issue_id"])
    for (elf, reason, a, b), issue_ids in groups.items():
        aid = conn.execute("INSERT INTO absences(elf_id,reason,start_date,end_date,note,created_at) VALUES (?,?,?,?,?,?)",
                           (elf, reason, a, b, "from staffing_issues seed", now())).lastrowid
        conn.executemany("INSERT INTO issue_absence(issue_id, absence_id) VALUES (?,?)", [(i, aid) for i in issue_ids])
    conn.commit()
    return counts
