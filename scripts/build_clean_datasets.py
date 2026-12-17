#!/usr/bin/env python3
"""Build the clean datasets from data/raw/*.csv  ->  data/clean/*.parquet + data/clean/_schema.json

Rules (from the brief):
  * one clean dataset per raw one, `raw_` prefix dropped (seed_manifests keeps its name)
  * existing column types are kept: a column whose values are all integers is int64, everything else
    stays string (dates and HH:MM times are NOT converted), score is double
  * the one deliberate change: elves.skills becomes array<string>
  * staffing_issues and scheduling_recommendations keep their columns (recommendations has 0 rows on purpose)
  * blank cells become nulls

Run from the repo root:  cd backend && uv run python ../scripts/build_clean_datasets.py
"""
import csv
import hashlib
import json
import os
import sys

import pyarrow as pa
import pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW, CLEAN = os.path.join(ROOT, "data", "raw"), os.path.join(ROOT, "data", "clean")

# raw file -> clean dataset name -> primary key
DATASETS = {
    "raw_elves.csv": ("elves", "elf_id"),
    "raw_work_centers.csv": ("work_centers", "work_center_id"),
    "raw_shifts.csv": ("shifts", "shift_name"),
    "raw_required_positions.csv": ("required_positions", "position_id"),
    "raw_elf_allocations.csv": ("elf_allocations", "allocation_id"),
    "raw_staffing_issues.csv": ("staffing_issues", "issue_id"),
    "raw_scheduling_recommendations.csv": ("scheduling_recommendations", "recommendation_id"),
    "seed_manifests.csv": ("seed_manifests", "file_name"),
}
# A file with no rows carries no values to infer from. These are the types the columns had when the
# file was generated (ids/rank ints, score a float, everything else text).
EMPTY_FILE_TYPES = {"score": pa.float64(), "recommendation_id": pa.int64(), "issue_id": pa.int64(),
                    "rank": pa.int64(), "elf_id": pa.int64()}
SKILLS = "skills"


def is_int(v: str) -> bool:
    try:
        int(v)
        return True
    except ValueError:
        return False


def parse_skills(text: str) -> list:
    """'Toy Assembly:5;QC Inspection:3' -> ['Toy Assembly:5', 'QC Inspection:3'].
    Also accepts a JSON list stored as text ('["Toy Assembly:5"]'), which is how the brief described it."""
    text = (text or "").strip()
    if not text:
        return []
    if text.startswith("["):
        out = json.loads(text)
        assert isinstance(out, list) and all(isinstance(x, str) for x in out), "skills JSON must be a list of strings"
        return out
    return [p.strip() for p in text.split(";") if p.strip()]


def build(raw_name: str):
    name, pk = DATASETS[raw_name]
    with open(os.path.join(RAW, raw_name), newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
        f.seek(0)
        header = next(csv.reader(f))
    cols, arrays, fields = {}, [], []
    for col in header:
        vals = [(r[col] if r[col] != "" else None) for r in rows]
        present = [v for v in vals if v is not None]
        if col == SKILLS and name == "elves":
            parsed = [parse_skills(v) for v in vals]
            for p in parsed:                      # every entry must be 'Skill:level' with level 1-5
                for s in p:
                    skill, _, lvl = s.rpartition(":")
                    assert skill and lvl.isdigit() and 1 <= int(lvl) <= 5, f"bad skill entry {s!r}"
            typ, data = pa.list_(pa.string()), parsed
        elif present and all(is_int(v) for v in present):
            typ, data = pa.int64(), [int(v) if v is not None else None for v in vals]
        elif present and all(_is_float(v) for v in present):
            typ, data = pa.float64(), [float(v) if v is not None else None for v in vals]
        elif not rows:
            typ, data = EMPTY_FILE_TYPES.get(col, pa.string()), []
        else:
            typ, data = pa.string(), vals
        fields.append(pa.field(col, typ, nullable=any(v is None for v in vals) or not rows))
        arrays.append(pa.array(data, type=typ))
    schema = pa.schema(fields)
    table = pa.Table.from_arrays(arrays, schema=schema)
    return name, pk, table, len(rows)


def _is_float(v: str) -> bool:
    try:
        float(v)
        return True
    except ValueError:
        return False


def main():
    os.makedirs(CLEAN, exist_ok=True)
    tables, info = {}, {}
    for raw in DATASETS:
        name, pk, table, n = build(raw)
        assert table.num_rows == n
        pk_vals = table.column(pk).to_pylist()
        assert len(set(pk_vals)) == len(pk_vals) and None not in pk_vals, f"{name}.{pk} not unique/non-null"
        tables[name] = table
        info[name] = {"source": raw, "primary_key": pk, "rows": n}

    # referential integrity, so a bad raw file fails here and not later in the app
    ids = lambda ds, c: set(tables[ds].column(c).to_pylist())
    fk = [("elves", "home_work_center_id", "work_centers", "work_center_id"),
          ("required_positions", "work_center_id", "work_centers", "work_center_id"),
          ("required_positions", "shift_name", "shifts", "shift_name"),
          ("elf_allocations", "elf_id", "elves", "elf_id"),
          ("elf_allocations", "position_id", "required_positions", "position_id"),
          ("staffing_issues", "position_id", "required_positions", "position_id"),
          ("staffing_issues", "allocation_id", "elf_allocations", "allocation_id"),
          ("staffing_issues", "reported_elf_id", "elves", "elf_id"),
          ("scheduling_recommendations", "issue_id", "staffing_issues", "issue_id"),
          ("scheduling_recommendations", "elf_id", "elves", "elf_id")]
    for child, c, parent, p in fk:
        missing = ids(child, c) - ids(parent, p) - {None}
        assert not missing, f"{child}.{c} has values missing from {parent}.{p}: {sorted(missing)[:5]}"

    schema = {}
    for name, table in tables.items():
        path = os.path.join(CLEAN, f"{name}.parquet")
        pq.write_table(table, path, compression="zstd")
        info[name]["sha256_prefix"] = hashlib.sha256(open(path, "rb").read()).hexdigest()[:16]
        schema[name] = {**info[name], "columns": [
            {"name": f.name, "type": "array<string>" if pa.types.is_list(f.type) else str(f.type),
             "nullable": table.column(f.name).null_count > 0 or table.num_rows == 0}
            for f in table.schema]}
    with open(os.path.join(CLEAN, "_schema.json"), "w") as f:
        json.dump(schema, f, indent=2)
        f.write("\n")
    for name, s in schema.items():
        print(f"{name:28s} {s['rows']:>4d} rows  " + ", ".join(f"{c['name']}:{c['type']}" for c in s["columns"][:4]) + " ...")
    print("OK")


if __name__ == "__main__":
    sys.exit(main())
