"""The clean datasets are a contract: same columns as raw, raw_ prefix dropped, skills -> array<string>."""
import csv
import json

import pyarrow.parquet as pq
import pytest

from conftest import CLEAN, RAW

NAMES = {"raw_elves.csv": "elves", "raw_work_centers.csv": "work_centers", "raw_shifts.csv": "shifts",
         "raw_required_positions.csv": "required_positions", "raw_elf_allocations.csv": "elf_allocations",
         "raw_staffing_issues.csv": "staffing_issues",
         "raw_scheduling_recommendations.csv": "scheduling_recommendations", "seed_manifests.csv": "seed_manifests"}


def raw_rows(fn):
    with open(RAW / fn, newline="") as f:
        r = csv.DictReader(f)
        return r.fieldnames, list(r)


@pytest.mark.parametrize("fn,clean", NAMES.items())
def test_columns_and_row_counts_match_raw(fn, clean):
    cols, rows = raw_rows(fn)
    t = pq.read_table(CLEAN / f"{clean}.parquet")
    assert t.column_names == cols                      # same columns, same order
    assert t.num_rows == len(rows)


def test_skills_is_array_of_string_and_round_trips():
    t = pq.read_table(CLEAN / "elves.parquet")
    assert str(t.schema.field("skills").type) == "list<element: string>"
    _, rows = raw_rows("raw_elves.csv")
    for raw, got in zip(rows, t.column("skills").to_pylist()):
        assert ";".join(got) == raw["skills"]
        assert all(s.rpartition(":")[2].isdigit() for s in got)


def test_other_column_types_unchanged():
    t = pq.read_table(CLEAN / "elves.parquet")
    assert str(t.schema.field("max_shifts_per_day").type) == "int64"
    assert str(t.schema.field("primary_shift").type) == "string"
    pos = pq.read_table(CLEAN / "required_positions.parquet")
    assert str(pos.schema.field("shift_date").type) == "string"    # dates stay as text, as in raw
    rec = pq.read_table(CLEAN / "scheduling_recommendations.parquet")
    assert str(rec.schema.field("score").type) == "double"


def test_empty_by_design_keep_columns():
    rec = pq.read_table(CLEAN / "scheduling_recommendations.parquet")
    assert rec.num_rows == 0 and len(rec.column_names) == 14
    iss = pq.read_table(CLEAN / "staffing_issues.parquet")
    assert iss.num_rows == 3                                        # the seeded open issues are data, not empty


def test_blank_cells_become_null():
    t = pq.read_table(CLEAN / "elves.parquet")
    assert t.column("alternate_shift").null_count == 13


def test_schema_file_lists_every_dataset():
    sch = json.loads((CLEAN / "_schema.json").read_text())
    assert set(NAMES.values()) <= set(sch.get("datasets", sch))


def test_api_serves_datasets(world):
    assert world.c.get("/api/datasets").json()["elves"] == 31          # 29 clean + 2 from the demo overlay
    elves = world.c.get("/api/datasets/elves").json()
    assert isinstance(elves[0]["skills"], list) and elves[0]["skills"][0] == "Toy Assembly:5"
    assert world.c.get("/api/datasets/nope").status_code == 404
    assert world.c.get("/api/datasets/scheduling_recommendations").json() == []
